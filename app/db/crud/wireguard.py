from __future__ import annotations

import heapq
import json
from collections.abc import Iterable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_interface, ip_network

from sqlalchemy import and_, delete, false, insert, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core.xray import xray_wireguard_allocatable_addresses
from app.db.models import (
    CoreConfig,
    CoreType,
    Group,
    ProxyInbound,
    User,
    WireGuardSubnet,
    inbounds_groups_association,
    users_groups_association,
)
from app.subscription.config_cache import clear_sub_config_cache
from app.utils.crypto import generate_wireguard_keypair, get_wireguard_public_key
from app.utils.logger import get_logger

logger = get_logger("wireguard-subnets")

FREE_IPS_LIMIT = 10000
# ponytail: free-list capped to bound JSON size; holes above the kept set stay
# reclaimable on reconcile (upgrade: sparse bitmap / run-length encoding).
FREE_OFFSETS_CAP = FREE_IPS_LIMIT
# Bound memory when reconcile loads / updates many users.
RECONCILE_USER_CHUNK = 5000

IpNetwork = IPv4Network | IPv6Network
IpAddress = IPv4Address | IPv6Address

# --- pure helpers -----------------------------------------------------------


def core_config_dict(core: CoreConfig) -> dict:
    cfg = core.config or {}
    if isinstance(cfg, str):
        cfg = json.loads(cfg)
    return cfg


def wg_core_interfaces(core: CoreConfig) -> list[dict]:
    """Allocation interfaces for kernel WG or managed Xray WG inbounds.

    Xray outbounds and excluded inbounds never participate in user allocation.
    Only this view uses interface_name; the Xray config sent to nodes is unchanged.
    """
    config = core_config_dict(core)
    if core.type == CoreType.wg:
        return [config]
    if core.type not in (None, CoreType.xray):
        return []
    excluded = set(core.exclude_inbound_tags or []) | set(core.fallbacks_inbound_tags or [])
    interfaces = []
    for inbound in config.get("inbounds", []):
        if inbound.get("protocol") != "wireguard" or inbound.get("tag") in excluded:
            continue
        settings = inbound.get("settings") or {}
        if not isinstance(settings, dict):
            continue
        # Same rule as the core parser: only client subnets make an inbound managed.
        try:
            addresses = xray_wireguard_allocatable_addresses(inbound.get("tag"), settings.get("address"))
        except ValueError:
            # The core parser rejects this inbound, so it is never served.
            continue
        if addresses:
            interfaces.append(
                {
                    "interface_name": inbound.get("tag"),
                    "address": addresses,
                    # Xray binds every entry, host addresses included, as a server
                    # address of the inbound; none of them may go to a client.
                    "server_addresses": [str(ip_interface(address)) for address in settings["address"]],
                }
            )
    return interfaces


def wg_core_subnets(config: dict) -> list[IpNetwork]:
    """Unique client subnets of a WG core (IPv4 and/or IPv6), from interface addresses."""
    seen: dict[str, IpNetwork] = {}
    for cidr in (config or {}).get("address") or []:
        try:
            net = ip_interface(str(cidr).strip()).network
        except ValueError:
            continue
        seen.setdefault(str(net), net)
    return list(seen.values())


def render_peer_ip(subnet: IpNetwork, offset: int) -> str:
    host = type(subnet.network_address)(int(subnet.network_address) + offset)
    return f"{host}/{'32' if subnet.version == 4 else '128'}"


def peer_host(entry: str) -> tuple[int, int] | None:
    """(version, host_int) of a stored peer_ips entry; None if invalid."""
    try:
        net = ip_network(str(entry).strip(), strict=False)
    except ValueError:
        return None
    return net.version, int(net.network_address)


def _host_address(version: int, host_int: int) -> IpAddress:
    return IPv4Address(host_int) if version == 4 else IPv6Address(host_int)


@dataclass(frozen=True)
class WgNamespace:
    """One allocation namespace: an exact client subnet shared by every WG core that uses it."""

    key: str  # canonical str(subnet), e.g. "10.0.0.0/24" or "fd00::/64"
    subnet: IpNetwork
    tags: frozenset[str]
    reserved: frozenset[int]  # network, last, and server interface offsets


def wg_namespaces(cores: Iterable[CoreConfig]) -> dict[str, WgNamespace]:
    by_key: dict[str, list[tuple[dict, IpNetwork]]] = {}
    for core in cores:
        for cfg in wg_core_interfaces(core):
            for subnet in wg_core_subnets(cfg):
                by_key.setdefault(str(subnet), []).append((cfg, subnet))

    namespaces: dict[str, WgNamespace] = {}
    for key, entries in by_key.items():
        subnet = entries[0][1]
        base = int(subnet.network_address)
        reserved = {0, subnet.num_addresses - 1}
        tags: set[str] = set()
        for cfg, _ in entries:
            tag = str(cfg.get("interface_name") or "").strip()
            if tag:
                tags.add(tag)
            # Kernel WireGuard configs have no server_addresses and reserve their interface addresses.
            for cidr in cfg.get("server_addresses") or cfg.get("address") or []:
                try:
                    iface = ip_interface(str(cidr).strip())
                except ValueError:
                    continue
                if iface.version == subnet.version and iface.ip in subnet:
                    reserved.add(int(iface.ip) - base)
        namespaces[key] = WgNamespace(key=key, subnet=subnet, tags=frozenset(tags), reserved=frozenset(reserved))
    return _collapse_overlapping_namespaces(namespaces)


def _collapse_overlapping_namespaces(namespaces: dict[str, WgNamespace]) -> dict[str, WgNamespace]:
    """Keep the largest subnet when CIDRs overlap; merge tags/reserved from smaller ones into it."""
    if len(namespaces) < 2:
        return namespaces

    # largest first (smaller prefixlen), then stable by key
    ordered = sorted(namespaces.values(), key=lambda ns: (ns.subnet.prefixlen, ns.key))
    kept: dict[str, WgNamespace] = {}
    for ns in ordered:
        keeper = None
        for other in kept.values():
            if other.subnet.version != ns.subnet.version:
                continue
            if other.subnet.overlaps(ns.subnet):
                keeper = other
                break
        if keeper is None:
            kept[ns.key] = ns
            continue

        logger.warning(
            "WireGuard subnet %s overlaps %s; skipping smaller/overlapping pool, merging into %s",
            ns.key,
            keeper.key,
            keeper.key,
        )
        base = int(keeper.subnet.network_address)
        reserved = set(keeper.reserved)
        for offset in ns.reserved:
            host = _host_address(ns.subnet.version, int(ns.subnet.network_address) + offset)
            if host in keeper.subnet:
                reserved.add(int(host) - base)
        kept[keeper.key] = WgNamespace(
            key=keeper.key,
            subnet=keeper.subnet,
            tags=frozenset(keeper.tags | ns.tags),
            reserved=frozenset(reserved),
        )
    return kept


def wg_core_tags(cores: Iterable[CoreConfig]) -> set[str]:
    """Interface names (= inbound tags) of all WG cores, subnet or not."""
    tags: set[str] = set()
    for core in cores:
        for cfg in wg_core_interfaces(core):
            tag = str(cfg.get("interface_name") or "").strip()
            if tag:
                tags.add(tag)
    return tags


def offset_valid(ns: WgNamespace, offset: int) -> bool:
    return 0 < offset < ns.subnet.num_addresses - 1 and offset not in ns.reserved


def match_namespace(namespaces: dict[str, WgNamespace], version: int, host_int: int) -> WgNamespace | None:
    addr = _host_address(version, host_int)
    for ns in namespaces.values():
        if ns.subnet.version == version and addr in ns.subnet:
            return ns
    return None


def pick_peer_ip_for_inbound(inbound_addresses: Iterable[str], peer_ips: Iterable[str]) -> list[str]:
    """The user's peer IPs that belong to this inbound's subnet(s)."""
    subnets = wg_core_subnets({"address": list(inbound_addresses or [])})
    if not subnets:
        return []
    picked = []
    for entry in peer_ips or []:
        host = peer_host(entry)
        if host is None:
            continue
        addr = _host_address(*host)
        if any(addr in subnet for subnet in subnets):
            picked.append(str(entry))
    return picked


def _usable_capacity(ns: WgNamespace) -> int:
    last_host = ns.subnet.num_addresses - 1
    in_range_reserved = sum(1 for offset in ns.reserved if 0 < offset < last_host)
    return max(0, last_host - 1 - in_range_reserved)


def _take_offset(
    ns: WgNamespace,
    row: WireGuardSubnet,
    valid_heaps: dict[str, tuple[list, list[int]]] | None = None,
) -> int:
    """Pop the lowest valid free offset, or advance the high-water mark. Mutates the row.

    A batch passes one valid_heaps dict for all its takes: it keeps a min-heap of the valid free
    offsets, so each take does not rescan the whole free-list. The heap belongs to the exact
    free_offsets list object it was built from; any other write replaces that list (they all
    assign a new one), and the heap is then rebuilt.
    """
    free = row.free_offsets or []
    cached = valid_heaps.get(ns.key) if valid_heaps is not None else None
    if cached is not None and cached[0] is free:
        heap = cached[1]
    else:
        heap = [offset for offset in free if offset_valid(ns, offset)]
        heapq.heapify(heap)
    if heap:
        offset = heapq.heappop(heap)
        free = list(free)
        free.remove(offset)
        row.free_offsets = free
        if valid_heaps is not None:
            valid_heaps[ns.key] = (free, heap)
        return offset
    offset = row.next_offset
    while offset in ns.reserved:
        offset += 1
    if offset >= ns.subnet.num_addresses - 1:
        raise ValueError(f"WireGuard subnet {ns.subnet} has no free addresses")
    row.next_offset = offset + 1
    return offset


def _trim_free(offsets: list[int]) -> list[int]:
    if len(offsets) <= FREE_OFFSETS_CAP:
        return offsets
    return sorted(offsets)[:FREE_OFFSETS_CAP]


def _give_back(row: WireGuardSubnet, offsets: Iterable[int]) -> None:
    current = set(row.free_offsets or [])
    add = [offset for offset in offsets if offset > 0 and offset < row.next_offset and offset not in current]
    if add:
        row.free_offsets = _trim_free(list(row.free_offsets or []) + add)


async def tags_from_groups(groups: Iterable) -> set[str]:
    """Inbound tags of enabled groups (for freshly-created users whose association rows aren't queryable yet)."""
    tags: set[str] = set()
    for group in groups or []:
        if getattr(group, "is_disabled", False):
            continue
        inbounds = group.__dict__.get("inbounds")
        if inbounds is None:
            inbounds = await group.awaitable_attrs.inbounds
        tags.update(inbound.tag for inbound in inbounds)
    return tags


def _wireguard_candidate_public_key(settings: dict | None) -> str | None:
    wg = (settings or {}).get("wireguard") or {}
    private_key = wg.get("private_key")
    public_key = wg.get("public_key")
    if private_key:
        return public_key or get_wireguard_public_key(private_key)
    return public_key or None


def _ensure_wireguard_keys(
    db_user: User,
    *,
    shared_keys: set[str] | frozenset[str] = frozenset(),
    occupied_keys: set[str] | None = None,
) -> bool:
    """Fill WG keys and repair keys known to collide with another peer.

    ``shared_keys`` contains public keys already held by another user in the
    current allocation operation or by an existing database user. Only the
    user currently being reconciled is rotated; existing outside users keep
    their stable key and will be considered when they are next reconciled.
    """
    proxy_settings = dict(db_user.proxy_settings or {})
    wg = dict(proxy_settings.get("wireguard") or {})
    private_key = wg.get("private_key")
    public_key = _wireguard_candidate_public_key(proxy_settings)
    if private_key and wg.get("public_key") and public_key not in shared_keys:
        return False

    if private_key and not wg.get("public_key") and public_key not in shared_keys:
        wg["public_key"] = public_key
    else:
        occupied = occupied_keys if occupied_keys is not None else set()
        while True:
            new_private, new_public = generate_wireguard_keypair()
            if new_public not in occupied:
                break
        wg["private_key"], wg["public_key"] = new_private, new_public
        occupied.add(new_public)
    proxy_settings["wireguard"] = wg
    db_user.proxy_settings = proxy_settings
    return True


def _user_peer_ips(db_user_settings: dict | None) -> list[str]:
    return list(((db_user_settings or {}).get("wireguard") or {}).get("peer_ips") or [])


def _set_user_peer_ips(db_user: User, peer_ips: list[str]) -> None:
    proxy_settings = dict(db_user.proxy_settings or {})
    wg = dict(proxy_settings.get("wireguard") or {})
    wg["peer_ips"] = peer_ips
    proxy_settings["wireguard"] = wg
    db_user.proxy_settings = proxy_settings


def _peer_sort_key(entry: str) -> tuple[int, int]:
    host = peer_host(entry)
    return host if host is not None else (99, 0)


# --- queries ----------------------------------------------------------------


async def get_wg_cores(db: AsyncSession) -> list[CoreConfig]:
    """Cores with managed WireGuard interfaces, across both backend types."""
    result = await db.execute(select(CoreConfig))
    return [core for core in result.scalars().all() if wg_core_interfaces(core)]


def _accessible_tags_stmt(*, tags: Iterable[str] | None = None, user_ids: Iterable[int] | None = None):
    """Join users ↔ enabled groups ↔ inbound tags, optionally filtered by tag and/or user id."""
    stmt = (
        select(users_groups_association.c.user_id, ProxyInbound.tag)
        .join(
            Group,
            and_(Group.id == users_groups_association.c.groups_id, Group.is_disabled.is_(False)),
        )
        .join(inbounds_groups_association, inbounds_groups_association.c.group_id == Group.id)
        .join(ProxyInbound, ProxyInbound.id == inbounds_groups_association.c.inbound_id)
    )
    if tags is not None:
        tag_list = list(tags)
        if not tag_list:
            return stmt.where(false())
        stmt = stmt.where(ProxyInbound.tag.in_(tag_list))
    if user_ids is not None:
        id_list = list(user_ids)
        if not id_list:
            return stmt.where(false())
        stmt = stmt.where(users_groups_association.c.user_id.in_(id_list))
    return stmt


async def get_users_accessible_tags(db: AsyncSession, user_ids: list[int]) -> dict[int, set[str]]:
    """user_id -> inbound tags reachable through enabled groups. One joined SELECT per 10k ids."""
    if not user_ids:
        return {}
    tags_by_user: dict[int, set[str]] = {}
    # asyncpg caps a statement at 32767 bind parameters, so a big group can't go into one IN (...).
    for start in range(0, len(user_ids), 10_000):
        stmt = _accessible_tags_stmt(user_ids=user_ids[start : start + 10_000])
        for user_id, tag in (await db.execute(stmt)).all():
            tags_by_user.setdefault(user_id, set()).add(tag)
    return tags_by_user


async def get_users_accessible_tags_by_inbound_tags(db: AsyncSession, tags: Iterable[str]) -> dict[int, set[str]]:
    """Like get_users_accessible_tags but for all users that can reach any of `tags` (no giant IN)."""
    tag_list = list(tags)
    if not tag_list:
        return {}
    tags_by_user: dict[int, set[str]] = {}
    for user_id, tag in (await db.execute(_accessible_tags_stmt(tags=tag_list))).all():
        tags_by_user.setdefault(user_id, set()).add(tag)
    return tags_by_user


async def _stored_wireguard_keys_in_use(
    db: AsyncSession,
    public_keys: Iterable[str],
    excluded_user_ids: Iterable[int],
) -> set[str]:
    """Find stored public keys held by users outside the current allocation batch."""
    keys = sorted({key for key in public_keys if key})
    excluded = set(excluded_user_ids)
    if not keys:
        return set()

    public_key = User.proxy_settings["wireguard"]["public_key"].as_string()
    found: set[str] = set()
    for start in range(0, len(keys), 500):
        stmt = select(User.id, public_key).where(public_key.in_(keys[start : start + 500]))
        for user_id, stored_key in (await db.execute(stmt)).all():
            if user_id not in excluded and stored_key:
                found.add(stored_key)
    return found


def _peer_ips_present_clause():
    """Users with a non-empty wireguard.peer_ips array (dialect-portable JSON path)."""
    peer_ips = User.proxy_settings["wireguard"]["peer_ips"]
    return and_(peer_ips.is_not(None), peer_ips.as_string() != "[]")


async def _user_ids_with_peer_ips(db: AsyncSession) -> list[int]:
    """Return user ids that have a non-empty wireguard.peer_ips array."""
    rows = (await db.execute(select(User.id).where(_peer_ips_present_clause()).order_by(User.id))).scalars().all()
    return list(rows)


async def _load_user_proxy_settings(db: AsyncSession, user_ids: list[int]) -> list[tuple[int, dict | None]]:
    """Load (id, proxy_settings) for the given ids in stable chunks."""
    if not user_ids:
        return []
    rows: list[tuple[int, dict | None]] = []
    by_id: dict[int, dict | None] = {}
    for i in range(0, len(user_ids), RECONCILE_USER_CHUNK):
        chunk = user_ids[i : i + RECONCILE_USER_CHUNK]
        for user_id, proxy_settings in (
            await db.execute(select(User.id, User.proxy_settings).where(User.id.in_(chunk)))
        ).all():
            by_id[user_id] = proxy_settings
    for user_id in user_ids:
        if user_id in by_id:
            rows.append((user_id, by_id[user_id]))
    return rows


async def ensure_wireguard_subnet_pools(db: AsyncSession) -> None:
    """Upsert pool rows for current WG namespaces. O(subnets), not O(users).

    Used on core create so we do not run a full user reconcile; allocations happen when
    groups gain the inbound via sync_users_allocations.
    The rows stay locked until commit: a transaction that locks user rows before it allocates
    calls this first, to keep the pool -> users lock order of every other writer.
    """
    namespaces = wg_namespaces(await get_wg_cores(db))
    if not namespaces:
        return
    await _lock_subnet_rows(db, namespaces)
    await db.flush()


async def _lock_subnet_rows(db: AsyncSession, keys: Iterable[str]) -> dict[str, WireGuardSubnet]:
    """Get-or-create the pool rows and lock them for this transaction (sorted for deadlock safety)."""
    keys = sorted(set(keys))
    if not keys:
        return {}
    dialect = db.bind.dialect.name
    values = [{"network": key, "next_offset": 1, "free_offsets": []} for key in keys]
    if dialect == "postgresql":
        stmt = pg_insert(WireGuardSubnet).on_conflict_do_nothing(index_elements=["network"])
    elif dialect == "mysql":
        stmt = mysql_insert(WireGuardSubnet).on_duplicate_key_update(network=WireGuardSubnet.network)
    else:  # SQLite
        stmt = insert(WireGuardSubnet).prefix_with("OR IGNORE")
    await db.execute(stmt, values)

    stmt = (
        select(WireGuardSubnet)
        .where(WireGuardSubnet.network.in_(keys))
        .order_by(WireGuardSubnet.network)
        .execution_options(populate_existing=True)
    )
    if dialect != "sqlite":  # SQLite serializes writes; FOR UPDATE is a no-op there anyway
        stmt = stmt.with_for_update()
    rows = (await db.execute(stmt)).scalars().all()
    return {row.network: row for row in rows}


# --- sync (the single trigger) ----------------------------------------------


async def begin_users_allocation(db: AsyncSession) -> None:
    """
    End the current transaction and lock every subnet row in a new one.

    Call this before the groups are changed and their members are loaded. Every writer locks the subnet rows first, and
    no address can be allocated or released until the commit. The new transaction matters on MySQL and MariaDB, where
    plain reads keep showing the rows as they were at the first one.
    Pending changes are committed.
    """
    await db.commit()
    await lock_all_subnets(db)
    # SQLite has no row locks: this insert is what keeps the other writers out there
    await ensure_wireguard_subnet_pools(db)


async def lock_group_subnets(db: AsyncSession, groups: Iterable[Group]) -> set[str]:
    """
    Lock every subnet row and return the inbound tags the groups give access to now.

    The groups were loaded earlier and may have been changed since. Call this before users are added to them: on MySQL
    the new rows also lock the groups, and every writer locks those after the subnet rows.
    """
    group_ids = [group.id for group in groups or []]
    if not group_ids:
        return set()
    await lock_all_subnets(db)
    stmt = (
        select(ProxyInbound.tag)
        .join(inbounds_groups_association, inbounds_groups_association.c.inbound_id == ProxyInbound.id)
        .join(Group, Group.id == inbounds_groups_association.c.group_id)
        .where(Group.id.in_(group_ids), Group.is_disabled.is_(False))
    )
    if db.get_bind().dialect.name == "mysql":
        # A plain read shows the groups as they were when the transaction began
        stmt = stmt.with_for_update(read=True)
    return set((await db.execute(stmt)).scalars())


async def _lock_stored_proxy_settings(db: AsyncSession, users: list[User]) -> None:
    """Lock the users in id order and replace their loaded proxy settings with the stored ones."""
    users_by_id = {user.id: user for user in users}
    user_ids = sorted(users_by_id)
    for start in range(0, len(user_ids), RECONCILE_USER_CHUNK):
        stmt = (
            select(User.id, User.proxy_settings)
            .where(User.id.in_(user_ids[start : start + RECONCILE_USER_CHUNK]))
            .order_by(User.id)
            .with_for_update(key_share=True)
            # MySQL reads the whole table when the ids are most of it, and that locks every user
            .with_hint(User, "FORCE INDEX (PRIMARY)", "mysql")
        )
        for user_id, proxy_settings in (await db.execute(stmt)).all():
            set_committed_value(users_by_id[user_id], "proxy_settings", proxy_settings)


async def sync_users_allocations(
    db: AsyncSession,
    users: list[User],
    *,
    tags_by_user: dict[int, set[str]] | None = None,
    reload_settings: bool = False,
) -> list[User]:
    """Reconcile each user's wireguard peer_ips and keys with their current group access.

    Allocates from the subnet pool rows for newly-accessible subnets, releases entries for
    subnets the user can no longer reach, and fills missing WG keys. All pool updates and
    user updates happen in the caller's transaction. Flushes; the caller commits.
    Returns the users that changed.

    `reload_settings` is for users that others can change after they were loaded, for example by a revoke: the ones that
    may be written are locked and their stored proxy settings are used. The caller must hold the subnet rows
    (`begin_users_allocation`) and have no pending change to the proxy settings.
    """
    if not users:
        return []
    namespaces = wg_namespaces(await get_wg_cores(db))
    if tags_by_user is None:
        tags_by_user = await get_users_accessible_tags(db, [user.id for user in users])

    targets_by_user = {
        user.id: {ns.key for ns in namespaces.values() if ns.tags & tags_by_user.get(user.id, set())} for user in users
    }
    if reload_settings:
        await _lock_stored_proxy_settings(
            db, [user for user in users if targets_by_user[user.id] or _user_peer_ips(user.proxy_settings)]
        )

    candidate_keys = {
        candidate
        for user in users
        if targets_by_user[user.id] and (candidate := _wireguard_candidate_public_key(user.proxy_settings)) is not None
    }
    outside_keys = await _stored_wireguard_keys_in_use(db, candidate_keys, [user.id for user in users])
    by_candidate: dict[str, list[int]] = {}
    for user in users:
        if not targets_by_user[user.id]:
            continue
        candidate = _wireguard_candidate_public_key(user.proxy_settings)
        if candidate:
            by_candidate.setdefault(candidate, []).append(user.id)
    shared_keys = outside_keys | {key for key, ids in by_candidate.items() if len(ids) > 1}
    occupied_keys = candidate_keys | outside_keys

    touched_keys: set[str] = set()
    for user in users:
        tags = tags_by_user.get(user.id, set())
        touched_keys.update(ns.key for ns in namespaces.values() if ns.tags & tags)
        for entry in _user_peer_ips(user.proxy_settings):
            host = peer_host(entry)
            if host is not None and (ns := match_namespace(namespaces, *host)):
                touched_keys.add(ns.key)
    rows = await _lock_subnet_rows(db, touched_keys)

    changed: list[User] = []
    valid_heaps: dict[str, tuple[list, list[int]]] = {}
    for user in users:
        targets = targets_by_user[user.id]
        old_ips = _user_peer_ips(user.proxy_settings)

        kept: dict[str, int] = {}
        for entry in old_ips:
            host = peer_host(entry)
            if host is None:
                continue
            ns = match_namespace(namespaces, *host)
            if ns is None:
                continue  # foreign/legacy entry: drop, nothing to give back
            offset = host[1] - int(ns.subnet.network_address)
            if ns.key in targets and ns.key not in kept and offset_valid(ns, offset):
                kept[ns.key] = offset
            else:
                _give_back(rows[ns.key], [offset])

        for key in sorted(targets - set(kept)):
            kept[key] = _take_offset(namespaces[key], rows[key], valid_heaps)

        new_ips = sorted(
            (render_peer_ip(namespaces[key].subnet, offset) for key, offset in kept.items()),
            key=_peer_sort_key,
        )
        user_changed = False
        if new_ips != old_ips:
            _set_user_peer_ips(user, new_ips)
            user_changed = True
        if targets and _ensure_wireguard_keys(user, shared_keys=shared_keys, occupied_keys=occupied_keys):
            user_changed = True
        if user_changed:
            changed.append(user)

    if changed or rows:
        await db.flush()
    if changed:
        clear_sub_config_cache()
    return changed


async def sync_user_allocations(
    db: AsyncSession,
    db_user: User,
    *,
    accessible_tags: set[str] | None = None,
) -> bool:
    tags_by_user = {db_user.id: accessible_tags} if accessible_tags is not None else None
    return bool(await sync_users_allocations(db, [db_user], tags_by_user=tags_by_user))


async def _release_proxy_settings(db: AsyncSession, settings_list: Iterable[dict | None]) -> None:
    namespaces = wg_namespaces(await get_wg_cores(db))
    releases: dict[str, list[int]] = {}
    for proxy_settings in settings_list:
        for entry in _user_peer_ips(proxy_settings):
            host = peer_host(entry)
            if host is not None and (ns := match_namespace(namespaces, *host)):
                releases.setdefault(ns.key, []).append(host[1] - int(ns.subnet.network_address))
    if not releases:
        return
    rows = await _lock_subnet_rows(db, releases)
    for key, offsets in releases.items():
        _give_back(rows[key], offsets)
    await db.flush()


async def lock_users_subnets(db: AsyncSession, settings_list: Iterable[dict | None]) -> None:
    """Lock the subnet rows these users' peer IPs belong to. Callers that lock user rows take this first, in the
    same order as the allocation paths (subnet rows, then users), so the two cannot deadlock."""
    namespaces = wg_namespaces(await get_wg_cores(db))
    keys = set()
    for proxy_settings in settings_list:
        for entry in _user_peer_ips(proxy_settings):
            host = peer_host(entry)
            if host is not None and (ns := match_namespace(namespaces, *host)):
                keys.add(ns.key)
    if keys:
        await _lock_subnet_rows(db, keys)


async def release_users_allocations(db: AsyncSession, users: list[User]) -> None:
    """Give the users' peer IPs back to the pool (called right before user deletion)."""
    if not users:
        return
    await _release_proxy_settings(db, [user.proxy_settings for user in users])


async def lock_all_subnets(db: AsyncSession) -> None:
    """Lock every subnet row, for callers that find out which users they delete only by locking them. As with
    ``lock_users_subnets``, take this before any user row."""
    await db.execute(select(WireGuardSubnet.network).order_by(WireGuardSubnet.network).with_for_update())


async def release_allocations(db: AsyncSession, settings_list: Iterable[dict | None]) -> None:
    """Same as release_users_allocations for delete paths that only hold the users' proxy settings."""
    await _release_proxy_settings(db, list(settings_list))


# --- full rebuild (core lifecycle & repair) ---------------------------------


async def reconcile_wireguard_subnets(db: AsyncSession) -> list[int]:
    """Rebuild pool rows and fix user peer_ips from ground truth after a WG core change.

    Handles subnet resize/move, server-IP moves, interface renames, duplicate IPs and
    orphaned namespaces. Flushes; the caller commits. Returns changed user ids.

    Only loads users with WG group access or existing peer_ips.
    """
    namespaces = wg_namespaces(await get_wg_cores(db))

    # Lock live namespaces up front so sync cannot race the in-memory alloc pass.
    # Also lock any orphan pool rows we are about to drop.
    if namespaces:
        orphan_stmt = select(WireGuardSubnet.network).where(WireGuardSubnet.network.not_in(list(namespaces)))
    else:
        orphan_stmt = select(WireGuardSubnet.network)
    orphan_keys = (await db.execute(orphan_stmt)).scalars().all()
    await _lock_subnet_rows(db, list(namespaces) + list(orphan_keys))

    all_tags = {tag for ns in namespaces.values() for tag in ns.tags}
    eligible_tags = await get_users_accessible_tags_by_inbound_tags(db, all_tags) if all_tags else {}

    peer_ip_ids = await _user_ids_with_peer_ips(db)
    relevant_ids = sorted(set(eligible_tags) | set(peer_ip_ids))
    user_rows = await _load_user_proxy_settings(db, relevant_ids)

    used: dict[str, set[int]] = {key: set() for key in namespaces}
    desired: dict[int, list[str]] = {}
    need_alloc: dict[str, list[int]] = {}  # key -> user_ids (in scan order)
    for user_id, proxy_settings in user_rows:
        tags = eligible_tags.get(user_id, set())
        targets = {ns.key for ns in namespaces.values() if ns.tags & tags}
        old_ips = _user_peer_ips(proxy_settings)
        kept: dict[str, int] = {}
        for entry in old_ips:
            host = peer_host(entry)
            if host is None:
                continue
            ns = match_namespace(namespaces, *host)
            if ns is None:
                continue
            offset = host[1] - int(ns.subnet.network_address)
            # first holder keeps a duplicated IP; later holders get reallocated
            if ns.key in targets and ns.key not in kept and offset_valid(ns, offset) and offset not in used[ns.key]:
                kept[ns.key] = offset
                used[ns.key].add(offset)
        for key in sorted(targets - set(kept)):
            need_alloc.setdefault(key, []).append(user_id)
        desired[user_id] = [render_peer_ip(namespaces[key].subnet, offset) for key, offset in sorted(kept.items())]

    # in-memory allocation under the row locks taken above
    granted: dict[int, dict[str, int]] = {}  # user_id -> {key: offset}
    for key, user_ids in need_alloc.items():
        ns = namespaces[key]
        cursor = 1
        for user_id in user_ids:
            while cursor in ns.reserved or cursor in used[key]:
                cursor += 1
            if cursor >= ns.subnet.num_addresses - 1:
                logger.warning(f"WireGuard subnet {ns.subnet} exhausted; user {user_id} left without an IP")
                continue
            used[key].add(cursor)
            granted.setdefault(user_id, {})[key] = cursor
            cursor += 1

    changed_ids: list[int] = []
    settings_by_id = {row[0]: row[1] for row in user_rows}
    for user_id, ips in desired.items():
        for key, offset in sorted(granted.get(user_id, {}).items()):
            ips.append(render_peer_ip(namespaces[key].subnet, offset))
        ips.sort(key=_peer_sort_key)
        if ips != _user_peer_ips(settings_by_id[user_id]):
            changed_ids.append(user_id)

    if changed_ids:
        for i in range(0, len(changed_ids), RECONCILE_USER_CHUNK):
            chunk = changed_ids[i : i + RECONCILE_USER_CHUNK]
            users = (await db.execute(select(User).where(User.id.in_(chunk)))).scalars().all()
            for user in users:
                _set_user_peer_ips(user, desired[user.id])
                if desired[user.id]:
                    _ensure_wireguard_keys(user)

    # rebuild pool rows from the used sets; drop rows for dead namespaces
    if used:
        await db.execute(delete(WireGuardSubnet).where(WireGuardSubnet.network.not_in(list(used))))
        rows = await _lock_subnet_rows(db, used)
        for key, offsets in used.items():
            ns = namespaces[key]
            row = rows[key]
            row.next_offset = max(offsets) + 1 if offsets else 1
            row.free_offsets = _trim_free(
                [offset for offset in range(1, row.next_offset) if offset not in offsets and offset_valid(ns, offset)]
            )
    else:
        await db.execute(delete(WireGuardSubnet))
    await db.flush()
    return changed_ids


# --- visibility -------------------------------------------------------------


async def get_subnet_usage(db: AsyncSession, *, free_limit: int = FREE_IPS_LIMIT) -> list[dict]:
    """Per-subnet address usage: capacity, used/free counts, and the first free IPs."""
    namespaces = wg_namespaces(await get_wg_cores(db))
    pool_rows = (await db.execute(select(WireGuardSubnet))).scalars().all()
    rows_by_key = {row.network: row for row in pool_rows}

    usage: list[dict] = []
    for key in sorted(namespaces):
        ns = namespaces[key]
        row = rows_by_key.get(key)
        next_offset = row.next_offset if row else 1
        free_list = sorted(offset for offset in (row.free_offsets if row else []) or [] if offset_valid(ns, offset))
        reserved_below = sum(1 for offset in ns.reserved if 0 < offset < next_offset)
        used = max(0, (next_offset - 1) - reserved_below - len(free_list))
        capacity = _usable_capacity(ns)

        free_ips = [
            str(_host_address(ns.subnet.version, int(ns.subnet.network_address) + offset))
            for offset in free_list[:free_limit]
        ]
        offset = next_offset
        last_host = ns.subnet.num_addresses - 1
        while len(free_ips) < free_limit and offset < last_host:
            if offset not in ns.reserved:
                free_ips.append(str(_host_address(ns.subnet.version, int(ns.subnet.network_address) + offset)))
            offset += 1

        usage.append(
            {
                "subnet": key,
                "interface_tags": sorted(ns.tags),
                "capacity": capacity,
                "used": used,
                "free": max(0, capacity - used),
                "free_ips": free_ips,
            }
        )
    return usage
