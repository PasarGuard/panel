import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from PasarGuardNodeBridge import create_proxy, create_user
from PasarGuardNodeBridge.common.service_pb2 import User as ProtoUser
from sqlalchemy import JSON, Row, String, and_, cast, func, literal_column, null, or_, select, type_coerce

from app.db import AsyncSession
from app.db.models import (
    Admin,
    AdminRole,
    AdminStatus,
    Group,
    ProxyInbound,
    User,
    UserStatus,
    inbounds_groups_association,
    users_groups_association,
)
from app.models.protocol import ProxyProtocol

_ALL_PROXY_PROTOCOLS = frozenset(ProxyProtocol)
_MTPROTO_HEX32_RE = re.compile(r"[0-9a-fA-F]{32}")
_UINT32_MAX = 4294967295


def _mtproto_hex32(value: object) -> str | None:
    if isinstance(value, str) and _MTPROTO_HEX32_RE.fullmatch(value):
        return value.lower()
    return None


def _mtproto_limit(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _UINT32_MAX:
        return value
    return 0


def _mtproto_proxy_kwargs(settings: object) -> dict[str, object]:
    """Bridge kwargs for a user's stored MTProto settings, or ``{}`` without a valid secret.

    The node skips (and logs) an MTProto user without a valid secret, so such a
    user is sent without ``proxies.mtproto``. Invalid policy fields fall back to
    their "unset" values instead of failing the whole user.
    """
    if not isinstance(settings, dict):
        return {}
    secret = _mtproto_hex32(settings.get("secret"))
    if secret is None:
        return {}
    return {
        "mtproto_secret": secret,
        "mtproto_user_ad_tag": _mtproto_hex32(settings.get("user_ad_tag")),
        "mtproto_max_tcp_conns": _mtproto_limit(settings.get("max_tcp_conns")),
        "mtproto_max_unique_ips": _mtproto_limit(settings.get("max_unique_ips")),
    }


def _inbounds_from_loaded_groups(user: User) -> list[str] | None:
    loaded_groups = user.__dict__.get("groups")
    if loaded_groups is None:
        return None

    tags: set[str] = set()
    for group in loaded_groups:
        if group.is_disabled:
            continue

        loaded_inbounds = group.__dict__.get("inbounds")
        if loaded_inbounds is None:
            return None

        for inbound in loaded_inbounds:
            tags.add(inbound.tag)

    return list(tags)


async def serialize_user(user: User, allowed_protocols: frozenset[ProxyProtocol] | None = None) -> ProtoUser:
    user_settings = user.proxy_settings
    inbounds = None
    status = user.__dict__.get("status")
    if status is None:
        status = await user.awaitable_attrs.status

    if status in (UserStatus.active, UserStatus.on_hold):
        inbounds = _inbounds_from_loaded_groups(user)
        if inbounds is None:
            inbounds = await user.inbounds()

    return _serialize_user_for_node(user.id, user_settings, inbounds, allowed_protocols)


async def node_payload_signature(user: User) -> tuple[str, bytes, tuple[str, ...]]:
    """What a node would receive for this user, in a form that can be compared before and after a change.

    Uses the same serialization as delivery (credentials, inbounds derived from
    enabled groups, and status), so equal signatures mean no node needs an update.
    """
    proto = await serialize_user(user)
    return proto.email, proto.proxies.SerializeToString(deterministic=True), tuple(sorted(proto.inbounds))


def _serialize_user_for_node(
    id: int,
    user_settings: dict,
    inbounds: list[str] | None = None,
    allowed_protocols: frozenset[ProxyProtocol] | None = None,
) -> ProtoUser:
    """Build a node user with the numeric ID as its email and supplied inbounds.

    Include credentials only for ``allowed_protocols``; both ``None`` and an
    empty set select all protocols. MASQUE uses the stored ``password`` as its
    node credential. Bridge serialization errors propagate to the caller.
    """
    allowed_protocols = allowed_protocols or _ALL_PROXY_PROTOCOLS

    proxy_kwargs = {}
    if ProxyProtocol.vmess in allowed_protocols:
        proxy_kwargs["vmess_id"] = user_settings.get("vmess", {}).get("id")
    if ProxyProtocol.vless in allowed_protocols:
        proxy_kwargs["vless_id"] = user_settings.get("vless", {}).get("id")
    if ProxyProtocol.trojan in allowed_protocols:
        proxy_kwargs["trojan_password"] = user_settings.get("trojan", {}).get("password")
    if ProxyProtocol.shadowsocks in allowed_protocols:
        proxy_kwargs["shadowsocks_password"] = user_settings.get("shadowsocks", {}).get("password")
    if ProxyProtocol.wireguard in allowed_protocols:
        wireguard_settings = user_settings.get("wireguard", {})
        proxy_kwargs["wireguard_public_key"] = wireguard_settings.get("public_key")
        proxy_kwargs["wireguard_peer_ips"] = wireguard_settings.get("peer_ips") or []
    if ProxyProtocol.hysteria in allowed_protocols:
        proxy_kwargs["hysteria_auth"] = user_settings.get("hysteria", {}).get("auth")
    if ProxyProtocol.masque in allowed_protocols:
        proxy_kwargs["masque_pass"] = user_settings.get("masque", {}).get("password")
    if ProxyProtocol.mtproto in allowed_protocols:
        proxy_kwargs.update(_mtproto_proxy_kwargs(user_settings.get("mtproto")))

    return create_user(
        str(id),
        create_proxy(**proxy_kwargs),
        inbounds,
    )


def _eligible_node_users(stmt):
    return (
        stmt
        # Exclude users whose admin role blocks user sync for the admin's current status.
        .outerjoin(Admin, Admin.id == User.admin_id)
        .outerjoin(AdminRole, AdminRole.id == Admin.role_id)
        .where(User.status.in_([UserStatus.active, UserStatus.on_hold]))
        .where(
            or_(
                Admin.id.is_(None),
                Admin.status.not_in([AdminStatus.limited, AdminStatus.disabled]),
                and_(Admin.status == AdminStatus.limited, AdminRole.disconnect_users_when_limited.is_not(True)),
                and_(Admin.status == AdminStatus.disabled, AdminRole.disconnect_users_when_disabled.is_not(True)),
            )
        )
    )


async def _refresh_core_users(db, user_ids, allowed_protocols):
    """Fetch memberships and shared group tags in one consistent statement."""
    members = users_groups_association.c
    links = inbounds_groups_association.c
    aggregate = func.json_agg if db.bind.dialect.name == "postgresql" else func.json_arrayagg

    # A join through both associations would expand every group's tags once
    # for every member. Keep the two sets separate until serialization.
    users = _eligible_node_users(
        select(
            literal_column("1").label("is_user"),
            User.id,
            User.proxy_settings,
            type_coerce(aggregate(members.groups_id), JSON).label("entries"),
        )
        .join(users_groups_association, members.user_id == User.id)
        .where(User.id.in_(user_ids))
        .group_by(User.id)
    )
    group_ids = select(members.groups_id).where(members.user_id.in_(user_ids)).distinct()
    groups = (
        select(literal_column("0"), Group.id, null(), aggregate(ProxyInbound.tag))
        .join(inbounds_groups_association, links.group_id == Group.id)
        .join(ProxyInbound, ProxyInbound.id == links.inbound_id)
        .where(Group.is_disabled.is_(False), Group.id.in_(group_ids))
        .group_by(Group.id)
    )
    rows = (await db.execute(users.union_all(groups))).all()
    # User and group ids can coincide, so the first column marks which arm produced a row.
    by_group = {row.id: row.entries for row in rows if not row.is_user}
    result = []
    for row in rows:
        if not row.is_user:
            continue
        tags = {tag for group_id in row.entries for tag in by_group.get(group_id, ())}
        if tags:
            result.append(_serialize_user_for_node(row.id, row.proxy_settings, sorted(tags), allowed_protocols))
    return result


@dataclass(frozen=True, slots=True)
class NodeUserRows:
    """The users nodes may carry, read once for every core: their group ids, and the tags of the enabled groups."""

    group_tags: dict[int, frozenset[str]]
    users: list[Row]


async def read_node_users(db: AsyncSession) -> NodeUserRows:
    """Read every eligible user with the ids of its groups.

    Joining users to groups and inbounds would repeat each user once for every inbound of every group. The two
    sides are read apart instead and joined in ``core_users_from_rows``.
    """
    links = inbounds_groups_association.c
    group_tags: dict[int, set[str]] = defaultdict(set)
    for group_id, tag in await db.execute(
        select(links.group_id, ProxyInbound.tag)
        .join(ProxyInbound, ProxyInbound.id == links.inbound_id)
        .join(Group, Group.id == links.group_id)
        .where(Group.is_disabled.is_(False))
    ):
        group_tags[group_id].add(tag)

    members = users_groups_association.c
    group_id = cast(members.groups_id, String)
    joined = func.string_agg(group_id, ",") if db.bind.dialect.name == "postgresql" else func.group_concat(group_id)
    memberships = select(members.user_id, joined.label("group_ids")).group_by(members.user_id).subquery()
    users = await db.execute(
        _eligible_node_users(
            select(User.id, User.proxy_settings, memberships.c.group_ids).join(
                memberships, memberships.c.user_id == User.id
            )
        )
    )
    return NodeUserRows({group_id: frozenset(tags) for group_id, tags in group_tags.items()}, list(users.all()))


def core_users_from_rows(
    rows: NodeUserRows,
    inbound_tags: Iterable[str] | None = None,
    allowed_protocols: frozenset[ProxyProtocol] | None = None,
) -> list[ProtoUser]:
    """Serialize the users of one core: those with an enabled inbound in ``inbound_tags`` (empty: any inbound)."""
    wanted = frozenset(inbound_tags or ())
    # Users share few distinct group sets, so the tags are worked out once per set.
    tags_by_group_ids: dict[str, list[str]] = {}
    result = []
    for row in rows.users:
        tags = tags_by_group_ids.get(row.group_ids)
        if tags is None:
            groups = (rows.group_tags.get(int(group_id), frozenset()) for group_id in row.group_ids.split(","))
            found = frozenset().union(*groups)
            tags = tags_by_group_ids[row.group_ids] = sorted(found & wanted if wanted else found)
        if tags:
            result.append(_serialize_user_for_node(row.id, row.proxy_settings, tags, allowed_protocols))
    return result


async def core_users(
    db: AsyncSession,
    inbound_tags: list[str] | set[str] | None = None,
    allowed_protocols: frozenset[ProxyProtocol] | None = None,
    user_ids: list[int] | set[int] | None = None,
):
    """Serialize users with enabled, matching inbounds, optionally restricted to ``user_ids``."""
    if user_ids is None:
        return core_users_from_rows(await read_node_users(db), inbound_tags, allowed_protocols)
    if not user_ids:
        return []
    dialect = db.bind.dialect.name
    inbound_tags = list(dict.fromkeys(inbound_tags or []))

    if (
        # Each arm binds the IDs. Stay below asyncpg's parameter limit.
        len(user_ids) <= 16_000
        and not inbound_tags
        and (
            dialect == "postgresql"
            or (
                dialect == "mysql"
                and not db.bind.dialect.is_mariadb
                and (db.bind.dialect.server_version_info or ()) >= (8, 0)
            )
        )
    ):
        return await _refresh_core_users(db, list(user_ids), allowed_protocols)

    # Use dialect-specific aggregation and grouping
    if dialect == "postgresql":
        inbound_agg = func.string_agg(ProxyInbound.tag.distinct(), ",").label("inbound_tags")
    else:
        # MySQL and SQLite use group_concat
        inbound_agg = func.group_concat(ProxyInbound.tag.distinct()).label("inbound_tags")

    stmt = (
        select(
            User.id,
            User.proxy_settings,
            inbound_agg,
        )
        # Users without a matching enabled inbound are omitted from the payload below.
        # Inner joins let the database prune unrelated memberships before aggregation.
        .join(users_groups_association, User.id == users_groups_association.c.user_id)
        .join(
            Group,
            and_(
                users_groups_association.c.groups_id == Group.id,
                Group.is_disabled.is_(False),
            ),
        )
        .join(inbounds_groups_association, Group.id == inbounds_groups_association.c.group_id)
        .join(
            ProxyInbound,
            and_(
                inbounds_groups_association.c.inbound_id == ProxyInbound.id,
                ProxyInbound.tag.in_(inbound_tags) if inbound_tags else True,
            ),
        )
        .where(User.id.in_(list(user_ids)))
        .group_by(User.id)
    )

    results = (await db.execute(_eligible_node_users(stmt))).all()
    bridge_users: list = []

    for row in results:
        inbound_tags = row.inbound_tags.split(",") if row.inbound_tags else []
        if inbound_tags:
            bridge_users.append(
                _serialize_user_for_node(
                    row.id,
                    row.proxy_settings,
                    inbound_tags,
                    allowed_protocols,
                )
            )
    return bridge_users


async def removal_users(db: AsyncSession, user_ids: list[int] | set[int]) -> list[ProtoUser]:
    """Removal payloads (no inbounds) with the stored credentials of the given users that still exist.

    Nodes may need the credentials to find what to remove: node v0.5.4's
    WireGuard backend ignores a removal without a public key and peer IPs.
    """
    if not user_ids:
        return []
    stmt = select(User.id, User.proxy_settings).where(User.id.in_(list(user_ids)))
    return [_serialize_user_for_node(row.id, row.proxy_settings or {}) for row in (await db.execute(stmt)).all()]


async def serialize_users_for_node(
    users: list[User],
    allowed_protocols: frozenset[ProxyProtocol] | None = None,
) -> list[ProtoUser]:
    """Serialize users for node dispatch."""
    bridge_users: list = []

    for user in users:
        inbounds_list = []
        if user.status in [UserStatus.active, UserStatus.on_hold]:
            loaded_inbounds = _inbounds_from_loaded_groups(user)
            if loaded_inbounds is None:
                inbounds_list = await user.inbounds()
            else:
                inbounds_list = loaded_inbounds

        bridge_users.append(_serialize_user_for_node(user.id, user.proxy_settings, inbounds_list, allowed_protocols))

    return bridge_users
