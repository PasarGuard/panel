import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from typing import ClassVar

import nats.errors
from fastapi import HTTPException
from PasarGuardNodeBridge import Health, NodeAPIError, PasarGuardNode
from PasarGuardNodeBridge.common import service_pb2 as service
from PasarGuardNodeBridge.storage import LifecycleStatus
from sqlalchemy.exc import IntegrityError

from app import notification
from app.core.manager import core_manager
from app.core.xray import XRayConfig
from app.db import AsyncSession, GetDB
from app.db.crud.node import (
    bulk_reset_node_usage,
    bulk_update_node_status,
    clear_usage_data,
    create_node,
    get_node_by_id,
    get_node_stats,
    get_nodes,
    get_nodes_outbound_usage,
    get_nodes_simple,
    get_nodes_usage,
    modify_node,
    remove_node,
    remove_nodes,
    reorder_nodes,
    reset_node_usage,
    update_node_status,
)
from app.db.crud.user import get_user_count_metric_stats
from app.db.models import Node, NodeStatus
from app.models.admin import AdminDetails
from app.models.core import CoreType
from app.models.node import (
    BulkNodesActionResponse,
    BulkNodeSelection,
    NodeClearUsageQuery,
    NodeCoreUpdate,
    NodeCreate,
    NodeGeoFilesUpdate,
    NodeListQuery,
    NodeModify,
    NodeNotification,
    NodeOutboundUsageQuery,
    NodeResponse,
    NodeSimple,
    NodeSimpleListQuery,
    NodesResponse,
    NodesSimpleResponse,
    NodeStatsPeriodQuery,
    NodeUsageQuery,
    RemoveNodesResponse,
    UsageTable,
    UserIPList,
    UserIPListAll,
)
from app.models.stats import (
    USAGE_RECORD_GRANULARITY,
    NodeOutboundsLatencyResponse,
    NodeOutboundTestRequest,
    NodeOutboundTestResponse,
    NodeOutboundUsageStatsList,
    NodeRealtimeStats,
    NodeStatsList,
    NodeUsageStatsList,
    UserCountMetric,
    UserCountMetricStatsList,
    validate_user_count_metric_scope,
)
from app.nats import needs_shared_bridge_memory
from app.nats.leader import needs_job_leader
from app.nats.node_rpc import NodeWorkerUnavailableError, node_nats_client, node_sync_subject
from app.node import UserSyncPreemptedError, node_manager
from app.node.bridge import (
    FullSyncConflictError,
    require_inbound_shadowsocks_support,
    supports_live_full_sync,
)
from app.node.heartbeat import heartbeat_interval, keep_alive_too_short, shortest_safe_keep_alive
from app.node.manager_sync import publish_node_sync
from app.node.nats_memory import clear_bridge_memory_for_node
from app.node.user import NodeUserRows, core_users_from_rows, read_node_users
from app.operation import BaseOperation, OperatorType
from app.operation.permissions import PermissionDenied, enforce_permission
from app.utils.logger import get_logger
from app.utils.pending_reads import PendingReads
from app.utils.performance import phase
from config import runtime_settings

MAX_MESSAGE_LENGTH = 128


def _can_view_node_secrets(admin: AdminDetails | None) -> bool:
    """The node api_key is a credential: only node managers may read it."""
    if admin is None:
        return False
    if admin.is_owner:
        return True
    for action in ("create", "update"):
        try:
            enforce_permission(admin, "nodes", action)
        except PermissionDenied:
            continue
        return True
    return False


def _hide_node_secrets(node: NodeResponse) -> NodeResponse:
    node.api_key = None
    return node


# Cap parallel start/attach so ~100 nodes don't stampede NATS lifecycle KV.
CONNECT_CONCURRENCY = 10
NODE_RESTART_FIELDS = frozenset({"core_config_id", "keep_alive"})
MAINTENANCE_WARNING = "Maintenance port unreachable or not trusted. Updates from the panel will fail."
WIREGUARD_BATCHED_START_THRESHOLD = 1000
WIREGUARD_START_BATCH_SIZE = 100
type CoreUsers = list | Callable[[], Awaitable[list]]

logger = get_logger("node-operation")


class SharedNodeUserReads:
    """One read of the users for all nodes and cores that start together."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._calls = 0
        self._read_at = 0
        self._rows: NodeUserRows | None = None
        self._by_core: dict[int, list] = {}

    def _changes(self) -> int:
        """Grows with every user change sent to nodes. Other processes' changes are not visible here, so when
        several share the nodes, every call counts as one."""
        if needs_shared_bridge_memory():
            self._calls += 1
            return self._calls
        return node_manager.user_changes

    async def core_users(self, core_id: int, core) -> list:
        """The users of ``core``. Call it inside the node's full-sync fence.

        Start replaces the node's users, so it would undo a change that is newer than the read and already reached
        the node. A read is therefore shared only while no change was sent after it began. Later changes wait for
        the fence and are applied after Start.
        """
        changes = self._changes()
        async with self._lock:
            if self._rows is None or self._read_at < changes:
                self._rows = None
                self._by_core.clear()
                read_at = self._changes()
                # A new session: on MySQL a transaction that is already open keeps showing the old users.
                async with GetDB() as db:
                    self._rows = await read_node_users(db)
                self._read_at = read_at
            if core_id not in self._by_core:
                self._by_core[core_id] = core_users_from_rows(self._rows, core.inbounds, core.protocols)
            return self._by_core[core_id]


# Maintenance RPCs (split roles) wait for the node worker, which waits for node-serviced's pg-node command
# (5 minute deadline; the bridge itself allows 330 s). The default node RPC timeout (30 s) is far too short.
_MAINTENANCE_RPC_TIMEOUT = 340.0

# The bridge gives a node 20 s on top of the test timeout, so the node worker answers within that.
_OUTBOUND_TEST_RPC_MARGIN = 25.0


# The node gives telemt up to 90 s to start and keeps starting after the panel's call times out.
MTPROTO_START_TIMEOUT = 100
# A Start with all users of a big panel, for a core that already runs.
RUNNING_CORE_START_TIMEOUT = 100
MTPROTO_UNSUPPORTED_NODE_MESSAGE = (
    'This node does not support MTProto cores (it answered "invalid backend type"). Update your node.'
)
MTPROTO_SYNC_PENDING_MESSAGE = "The node is still applying the users and finishes on its own. Check again in a minute."
_MTPROTO_RETRY_LATER_MARKERS = ("the users are still being applied", "context deadline exceeded")

_BACKEND_TYPES: dict[CoreType, int] = {
    CoreType.xray: service.BackendType.XRAY,
    CoreType.wg: service.BackendType.WIREGUARD,
    CoreType.mtproto: service.BackendType.MTPROTO,
}


def backend_type_for_core(core_type: CoreType | None) -> int | None:
    """The node backend that runs ``core_type``: ``None`` means Xray, and ``None`` is returned for unknown types."""
    return _BACKEND_TYPES.get(core_type or CoreType.xray)


def is_mtproto_retry_later_error(error: NodeAPIError) -> bool:
    """Whether an MTProto node error means "still applying, check later" rather than a node failure.

    A client-side timeout is code -1: "Request timed out" over gRPC, "Timeout error: ..." over REST.
    """
    detail = error.detail or ""
    if error.code == -1 and (detail == "Request timed out" or detail.startswith("Timeout error")):
        return True
    detail = detail.lower()
    return error.code in (503, 504) or any(marker in detail for marker in _MTPROTO_RETRY_LATER_MARKERS)


class NodeOperation(BaseOperation):
    # Local Start RPCs in progress on this process. Health checks must not fire a
    # second Start just because pg-node still returns "core is not started yet".
    _in_flight_connects: ClassVar[set[int]] = set()
    # Node id to consecutive MTProto Start timeouts. The first one is retried on the
    # next check instead of failing the node, since the node keeps starting telemt.
    _mtproto_start_timeouts: ClassVar[dict[int, int]] = {}

    def __init__(self, operator_type: OperatorType):
        """Select local or remote node-operation handlers for this process role."""
        super().__init__(operator_type)
        self._node_stats_reads = PendingReads[NodeRealtimeStats]()
        if runtime_settings.role.runs_node:
            sync = needs_shared_bridge_memory()
            self._update_node_impl = self._update_node_sync if sync else self._update_node_local
            self._remove_node_impl = self._remove_node_sync if sync else self._remove_node_local
            self._connect_single_impl = self._connect_single_node_sync if sync else self._connect_single_node_local
            self._connect_bulk_impl = self._connect_nodes_bulk_sync if sync else self._connect_nodes_bulk_local
            self._disconnect_single_impl = (
                self._disconnect_single_node_sync if sync else self._disconnect_single_node_local
            )

            self._sync_node_users_impl = self._sync_node_users_local
            self._get_node_stats_impl = self._get_node_system_stats_local
            self._get_nodes_stats_impl = self._get_nodes_system_stats_local
            self._get_outbounds_latency_impl = self._get_outbounds_latency_local
            self._test_outbounds_impl = self._test_outbounds_local
            self._get_user_online_stats_impl = self._get_user_online_stats_local
            self._get_user_ip_list_impl = self._get_user_ip_list_local
            self._get_user_ip_list_all_impl = self._get_user_ip_list_all_local
            self._hard_reset_node_impl = self._hard_reset_node_local
            self._update_node_api_impl = self._update_node_api_local
            self._update_core_impl = self._update_core_local
            self._update_geofiles_impl = self._update_geofiles_local
            self._get_logs_impl = self._get_logs_local
            self._restart_all_impl = self._restart_all_nodes_local
        else:
            self._update_node_impl = self._update_node_remote
            self._remove_node_impl = self._remove_node_remote
            self._connect_single_impl = self._connect_single_node_remote
            self._connect_bulk_impl = self._connect_nodes_bulk_remote
            self._disconnect_single_impl = self._disconnect_single_node_remote
            self._sync_node_users_impl = self._sync_node_users_remote
            self._get_node_stats_impl = self._get_node_system_stats_remote
            self._get_nodes_stats_impl = self._get_nodes_system_stats_remote
            self._get_outbounds_latency_impl = self._get_outbounds_latency_remote
            self._test_outbounds_impl = self._test_outbounds_remote
            self._get_user_online_stats_impl = self._get_user_online_stats_remote
            self._get_user_ip_list_impl = self._get_user_ip_list_remote
            self._get_user_ip_list_all_impl = self._get_user_ip_list_all_remote
            self._hard_reset_node_impl = self._hard_reset_node_remote
            self._update_node_api_impl = self._update_node_api_remote
            self._update_core_impl = self._update_core_remote
            self._update_geofiles_impl = self._update_geofiles_remote
            self._get_logs_impl = self._get_logs_remote
            self._restart_all_impl = self._restart_all_nodes_remote

    async def reorder_nodes(self, db: AsyncSession, ordered_ids: list[int], admin: AdminDetails) -> None:
        """Persist a node order requested by an administrator."""
        if not await reorder_nodes(db, ordered_ids):
            await self.raise_error(message="Node not found", code=404, db=db)
        logger.info('Nodes reordered by admin "%s"', admin.username)

    async def get_db_nodes(
        self,
        db: AsyncSession,
        query: NodeListQuery,
        admin: AdminDetails | None = None,
    ) -> NodesResponse:
        db_nodes, count = await get_nodes(
            db=db,
            query=query,
            load_usage_logs=False,
            load_lifetime_usage=True,
        )
        node_responses = [NodeResponse.model_validate(node) for node in db_nodes]
        if not _can_view_node_secrets(admin):
            for node in node_responses:
                _hide_node_secrets(node)
        return NodesResponse(nodes=node_responses, total=count)

    async def get_node_response(
        self, db: AsyncSession, node_id: int, admin: AdminDetails | None = None
    ) -> NodeResponse:
        """Single-node read response with the node credential hidden from read-only roles."""
        db_node = await self.get_validated_node(db=db, node_id=node_id)
        response = NodeResponse.model_validate(db_node)
        return response if _can_view_node_secrets(admin) else _hide_node_secrets(response)

    async def get_nodes_simple(
        self,
        db: AsyncSession,
        query: NodeSimpleListQuery,
    ) -> NodesSimpleResponse:
        """Get lightweight node list with only id and name"""
        rows, total = await get_nodes_simple(db=db, query=query)

        nodes = [NodeSimple(id=row[0], name=row[1], status=row[2], core_config_id=row[3]) for row in rows]

        return NodesSimpleResponse(nodes=nodes, total=total)

    @staticmethod
    async def _update_single_node_status(
        db: AsyncSession,
        node_id: int,
        status: NodeStatus,
        message: str = "",
        xray_version: str = "",
        node_version: str = "",
        send_notification: bool = True,
        expected_status: NodeStatus | None = None,
    ) -> bool:
        """
        Update single node status with optional notification.

        Args:
            db (AsyncSession): Database session to use.
            node_id (int): ID of the node to update.
            status (NodeStatus): New status.
            message (str): Status message (e.g., error details).
            xray_version (str): Xray version.
            node_version (str): Node version.
            send_notification (bool): Whether to send notification.
            expected_status: Ignore observations made before a concurrent status change.
        """
        db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if not db_node:
            return False
        if expected_status is not None and db_node.status != expected_status:
            return False

        if db_node.status in (NodeStatus.disabled, NodeStatus.limited) and status not in (
            NodeStatus.disabled,
            NodeStatus.limited,
        ):
            return False

        old_status = db_node.status

        if expected_status is not None and old_status == status and db_node.message == message:
            return True

        if status == NodeStatus.error:
            if expected_status is not None:
                xray_version, node_version = db_node.xray_version, db_node.node_version
            logger.error(f"Failed to connect node {db_node.name} with id {db_node.id}, Error: {message}")

        updated = await update_node_status(
            db=db,
            db_node=db_node,
            status=status,
            message=message,
            xray_version=xray_version,
            node_version=node_version,
            expected_status=expected_status,
        )

        if updated is None or db_node.status != status:
            return False
        if not send_notification:
            return True

        if status == NodeStatus.connected and old_status != NodeStatus.connected:
            node_notif = NodeNotification(
                id=db_node.id,
                name=db_node.name,
                xray_version=xray_version,
                node_version=node_version,
            )
            asyncio.create_task(notification.connect_node(node_notif))
        elif status == NodeStatus.error and old_status != NodeStatus.error:
            truncated_message = (
                message[: MAX_MESSAGE_LENGTH - 3] + "..." if len(message) > MAX_MESSAGE_LENGTH else message
            )
            node_notif = NodeNotification(
                id=db_node.id,
                name=db_node.name,
                message=truncated_message,
            )
            asyncio.create_task(notification.error_node(node_notif))

        return True

    @staticmethod
    async def _get_core_users_map(
        core_ids: set[int],
    ) -> tuple[dict[int, object | None], dict[int, CoreUsers]]:
        """Resolve each core and a loader for its users, which nodes call only when they need a Start or a full sync."""
        if not core_ids:
            return {}, {}

        # A core that cannot be loaded stays None: the default core has other inbounds, maybe another backend
        resolved_cores = await core_manager.get_cores(core_ids)
        cores_by_id = {core_id: resolved_cores.get(core_id) for core_id in core_ids}
        reads = SharedNodeUserReads()
        users_by_core: dict[int, CoreUsers] = {
            core_id: [] if core is None else partial(reads.core_users, core_id, core)
            for core_id, core in cores_by_id.items()
        }
        return cores_by_id, users_by_core

    @staticmethod
    async def _resume_shared_sync(pg_node: PasarGuardNode):
        if needs_shared_bridge_memory():
            pg_node._work_available.set()
            await pg_node._ensure_sync_worker_running()

    @staticmethod
    def _drop_mtproto_start_timeouts(node_id: object) -> None:
        """Forget a node's MTProto Start timeouts; bridge nodes carry the panel id as a string."""
        with contextlib.suppress(TypeError, ValueError):
            NodeOperation._mtproto_start_timeouts.pop(int(node_id), None)

    @staticmethod
    async def _attach_if_running(pg_node: PasarGuardNode, node_name: str):
        """Attach to an already-started remote core without calling Start RPC."""
        try:
            state = await pg_node.get_lifecycle_state()
            if (
                state is not None
                and state.observed not in (LifecycleStatus.HEALTHY, LifecycleStatus.STARTING)
                and state.desired is not LifecycleStatus.HEALTHY
            ):
                return None

            info = await pg_node.info()
            if info is None or not info.started or not info.node_version or not info.core_version:
                return None

            # The running flag can outlive a missing WireGuard interface. Confirm
            # a broken backend has recovered before marking the attachment healthy.
            if await pg_node.get_health() is Health.BROKEN or (
                state is not None and state.observed is LifecycleStatus.BROKEN
            ):
                await pg_node.get_backend_stats()

            await pg_node.connect(info.node_version, info.core_version)
            # Shared pending work survives a panel restart. Attaching must
            # wake the lazy bridge worker even without a fresh user update.
            await NodeOperation._resume_shared_sync(pg_node)
            if state is not None:
                await pg_node.update_observed_lifecycle(LifecycleStatus.HEALTHY, expected_epoch=state.epoch)
            # The health checker attaches a late-started core directly, so connect_node never sees it.
            NodeOperation._drop_mtproto_start_timeouts(getattr(pg_node, "node_id", None))
            logger.debug(
                f'Attached to already-running "{node_name}" node v{info.node_version}, core v{info.core_version}'
            )
            return info
        except Exception as exc:
            logger.debug(f'Attach skipped for "{node_name}": {exc}')
            return None

    @staticmethod
    async def _start_or_attach_node(
        pg_node: PasarGuardNode,
        db_node: Node,
        core,
        users: CoreUsers,
        backend_type,
        *,
        force_start: bool = False,
        stop_first: bool = True,
    ):
        if not force_start:
            state = await pg_node.get_lifecycle_state()
            if state is not None and (
                state.observed in (LifecycleStatus.HEALTHY, LifecycleStatus.STARTING)
                or state.desired is LifecycleStatus.HEALTHY
            ):
                attached = await NodeOperation._attach_if_running(pg_node, db_node.name)
                if attached is not None:
                    return attached
                if state.observed is LifecycleStatus.STARTING:
                    # Another worker is already starting this node right now - don't race
                    # it for the lease (that's a guaranteed 409 plus wasted KV round-trips).
                    # Skip; the next retry cycle will check again once it's done.
                    return

        if isinstance(core, XRayConfig) and core.has_classic_shadowsocks:
            info = await pg_node.info()
            require_inbound_shadowsocks_support(info.node_version if info else "")

        # Healthy attachments and in-flight starts do not need a user snapshot.
        # Resolve it only when the remote backend really needs to be started,
        # inside the node's full-sync fence: Start replaces the core's user set
        # with this snapshot, so deltas must not land between the read and it.
        fence = getattr(pg_node, "full_sync_fence", None)
        async with fence() if callable(fence) else contextlib.nullcontext() as held:
            if callable(users):
                users = await users()
            if held is not None:
                held.check()
            batch_wireguard_users = (
                backend_type == service.BackendType.WIREGUARD and len(users) >= WIREGUARD_BATCHED_START_THRESHOLD
            )
            start_kwargs = {
                "config": core.to_str(),
                "backend_type": backend_type,
                # Starting WireGuard with thousands of peers makes the lifecycle RPC
                # exceed its short timeout. Bring up the interface first, then apply
                # peers through the node's bounded delta-sync path below.
                "users": [] if batch_wireguard_users else users,
                "keep_alive": db_node.keep_alive,
            }
            if core.type == CoreType.xray:
                start_kwargs["exclude_inbounds"] = core.exclude_inbound_tags
            elif core.type == CoreType.mtproto:
                start_kwargs["timeout"] = max(getattr(db_node, "default_timeout", 0) or 0, MTPROTO_START_TIMEOUT)

            if force_start and stop_first:
                try:
                    await pg_node.stop()
                except Exception as exc:
                    logger.debug(f'Stop before force start of "{db_node.name}" skipped: {exc}')

            log = logger.info if force_start else logger.debug
            log(f'Starting "{db_node.name}" node')
            if batch_wireguard_users:
                try:
                    info = await pg_node.start(**start_kwargs)
                except asyncio.CancelledError:
                    await NodeOperation._cleanup_cancelled_batched_start(db_node.id, pg_node)
                    raise
            else:
                info = await pg_node.start(**start_kwargs)
            if batch_wireguard_users:
                try:
                    synced_node = await node_manager.sync_users_batched(
                        db_node.id, pg_node, users, batch_size=WIREGUARD_START_BATCH_SIZE
                    )
                    if synced_node is None:
                        raise RuntimeError("node connection changed during initial user sync")
                    if held is not None:
                        held.check()
                except asyncio.CancelledError:
                    await NodeOperation._cleanup_cancelled_batched_start(db_node.id, pg_node)
                    raise
                except UserSyncPreemptedError as exc:
                    # A connection change or removal of the node won. That operation decides
                    # whether the old backend is stopped and reconnects the node itself, so this
                    # start neither stops it nor reports an error (-4 makes connect_node skip).
                    raise NodeAPIError(-4, str(exc)) from exc
                except Exception as exc:
                    try:
                        await node_manager.stop_node_if_current(db_node.id, pg_node)
                    except Exception:
                        pass
                    raise NodeAPIError(500, f"Failed to sync users after starting WireGuard: {exc}") from exc
            return info

    @staticmethod
    async def refresh_running_core(db_node: Node, pg_node: PasarGuardNode, *, with_config: bool) -> bool:
        """Give a core that is already running what it may have missed, without a Stop.

        With ``with_config`` this is a Start: the node leaves the core alone when the config is the one it runs,
        applies a changed one (live when it can) and then takes over the users. Without it only the users are sent.
        Returns False when it has to be tried again.
        """
        if not supports_live_full_sync(await pg_node.node_version()):
            return True
        core_id = db_node.core_config_id or 1
        if (await pg_node.get_extra()).get("core_config_id") != core_id:
            # The node got another core since it was read.
            return False
        if core_id not in await core_manager.get_cores({core_id}):
            # The core cannot be loaded. What the node runs is better than the default core.
            return True
        cores_by_id, users_by_core = await NodeOperation._get_core_users_map({core_id})
        core, users = cores_by_id.get(core_id), users_by_core.get(core_id)
        backend_type = backend_type_for_core(core.type) if core is not None else None
        if backend_type is None or not callable(users):
            return True

        async def current_users() -> list:
            # Read inside the fence: another worker may have given the node another core and finished its Start
            async with GetDB() as db:
                current = await get_node_by_id(db, db_node.id, load_usage_logs=False)
            if current is None or (current.core_config_id or 1) != core_id:
                raise UserSyncPreemptedError("the node got another core")
            return await users()

        if not with_config:
            return await node_manager.sync_full(db_node.id, current_users, expected=pg_node) is not None

        async def start(snapshot: list) -> None:
            start_kwargs = {"exclude_inbounds": core.exclude_inbound_tags} if core.type == CoreType.xray else {}
            try:
                await pg_node.start(
                    config=core.to_str(),
                    backend_type=backend_type,
                    users=snapshot,
                    keep_alive=db_node.keep_alive,
                    timeout=max(db_node.default_timeout or 0, RUNNING_CORE_START_TIMEOUT),
                    **start_kwargs,
                )
            finally:
                # A worker that disables the node meanwhile cannot stop it: this Start holds the lifecycle lease.
                await NodeOperation._stop_if_inactive(db_node.id, pg_node)

        # The health check must not take a core that restarts for its new config as a failed one.
        if db_node.id in NodeOperation._in_flight_connects:
            return False
        NodeOperation._in_flight_connects.add(db_node.id)
        try:
            # Through the node manager, so that disabling or removing the node cancels it
            return await node_manager.sync_full(db_node.id, current_users, expected=pg_node, send=start) is not None
        except NodeAPIError as exc:
            if exc.code == -1:
                # The node carries on after a client timeout; keep the attachment.
                await NodeOperation._attach_if_running(pg_node, db_node.name)
            raise
        finally:
            NodeOperation._in_flight_connects.discard(db_node.id)

    @staticmethod
    async def _stop_if_inactive(node_id: int, pg_node: PasarGuardNode) -> None:
        async with GetDB() as db:
            db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if db_node is None or db_node.status in (NodeStatus.disabled, NodeStatus.limited):
            await pg_node.stop()

    @staticmethod
    async def _cleanup_cancelled_batched_start(node_id: int, pg_node: PasarGuardNode) -> None:
        cleanup_task = asyncio.create_task(node_manager.stop_node_if_current(node_id, pg_node))
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            # Keep waiting if shutdown requests cancellation again while the
            # backend is being returned to a consistent stopped state.
            try:
                await cleanup_task
            except Exception:
                pass
        except Exception:
            pass

    @staticmethod
    async def connect_node(
        db_node: Node, core, users: CoreUsers, *, force_start: bool = False, stop_first: bool = True
    ) -> dict | None:
        """
        Connect to a node and return status result (does NOT update database).

        Args:
            db_node (Node): Node object from database.
            core: Pre-fetched core config for this node.
            users: Core users or a deferred snapshot loader, used only for Start.
            force_start: If True, push a new Start RPC even when the core is already running.
            stop_first: With force_start, stop the core before Start. False lets the node apply
                a changed config to the running core when it can.

        Returns:
            dict: {node_id, status, message, xray_version, node_version, old_status}
            None: if connection should be skipped
        """
        pg_node: PasarGuardNode | None = await node_manager.get_node(db_node.id)
        if pg_node is None:
            return None

        old_status = db_node.status
        # A first MTProto Start timeout is seen only by the next attempt, so every other outcome
        # drops it. An admin restart or core apply (force_start) starts a fresh sequence.
        mtproto_start_timeouts = 0 if force_start else NodeOperation._mtproto_start_timeouts.get(db_node.id, 0)
        NodeOperation._mtproto_start_timeouts.pop(db_node.id, None)
        verify_maintenance = getattr(db_node, "verify_maintenance", False) is True and db_node.api_port
        if not force_start and not verify_maintenance:
            try:
                if await pg_node.get_health() == Health.HEALTHY:
                    if isinstance(core, XRayConfig) and core.has_classic_shadowsocks:
                        require_inbound_shadowsocks_support(await pg_node.node_version())
                    if old_status == NodeStatus.connected:
                        return None
                    node_version, core_version = await pg_node.get_versions()
                    return {
                        "node_id": db_node.id,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": core_version,
                        "node_version": node_version,
                        "old_status": old_status,
                    }
            except Exception:
                pass

        if core is None:
            # A core the node still runs keeps running, only a Start needs the config
            if not force_start and await NodeOperation._attach_if_running(pg_node, db_node.name):
                node_version, core_version = await pg_node.get_versions()
                return {
                    "node_id": db_node.id,
                    "status": NodeStatus.connected,
                    "message": "",
                    "xray_version": core_version,
                    "node_version": node_version,
                    "old_status": old_status,
                }
            message = f"Core config {db_node.core_config_id or 1} cannot be loaded, see the panel log"
            logger.error(f"Failed to connect node {db_node.name} with id {db_node.id}, Error: {message}")
            return {
                "node_id": db_node.id,
                "status": NodeStatus.error,
                "message": message,
                "xray_version": "",
                "node_version": "",
                "old_status": old_status,
            }

        type = backend_type_for_core(core.type)
        if type is None:
            message = f'core type "{getattr(core.type, "value", core.type)}" is not supported by nodes'
            logger.error(f"Failed to connect node {db_node.name} with id {db_node.id}, Error: {message}")
            return {
                "node_id": db_node.id,
                "status": NodeStatus.error,
                "message": message,
                "xray_version": "",
                "node_version": "",
                "old_status": old_status,
            }
        is_mtproto = core.type == CoreType.mtproto
        NodeOperation._in_flight_connects.add(db_node.id)

        warning = ""
        try:
            # The first maintenance check only warns: node traffic does not depend on it.
            if verify_maintenance and not await pg_node.check_connectivity():
                warning = MAINTENANCE_WARNING
                logger.warning(f'"{db_node.name}" node: {warning}')
            info = await NodeOperation._start_or_attach_node(
                pg_node, db_node, core, users, type, force_start=force_start, stop_first=stop_first
            )
            if info is None:
                return None

            log = logger.info if force_start or old_status != NodeStatus.connected else logger.debug
            log(f'Connected to "{db_node.name}" node v{info.node_version}, core run on v{info.core_version}')

            return {
                "node_id": db_node.id,
                "status": NodeStatus.connected,
                "message": warning,
                "xray_version": info.core_version,
                "node_version": info.node_version,
                "old_status": old_status,
            }
        except NodeAPIError as e:
            if e.code == -4:
                return None
            if e.code == 409:
                # Another worker holds the lifecycle lease; try attach once more.
                attached = await NodeOperation._attach_if_running(pg_node, db_node.name)
                if attached is not None:
                    return {
                        "node_id": db_node.id,
                        "status": NodeStatus.connected,
                        "message": warning,
                        "xray_version": attached.core_version,
                        "node_version": attached.node_version,
                        "old_status": old_status,
                    }

                # A 409 only ever happens while another worker holds a live, unexpired
                # lifecycle lease (a dead worker's lease always expires via TTL/heartbeat),
                # so this is always legitimate concurrent work elsewhere - starting,
                # stopping, or updating the node's core/geofiles - not a fault with the
                # node itself. The attach above simply couldn't catch up mid-operation.
                # Skip silently instead of flagging the node as errored on every other
                # worker; the next retry cycle will reassess once that operation completes.
                logger.debug(f'"{db_node.name}" node lifecycle lease is held by another worker, will retry')
                return None

            if e.code == -1:
                # A timed-out Start has an ambiguous outcome: cancelling the panel-side
                # request does not guarantee that the remote node stopped starting. Probe
                # it before reporting an error so a late success is attached instead of
                # being torn down by the next health-check reconnect.
                attached = await NodeOperation._attach_if_running(pg_node, db_node.name)
                if attached is not None:
                    logger.debug(f'Attached to "{db_node.name}" after its Start request timed out')
                    return {
                        "node_id": db_node.id,
                        "status": NodeStatus.connected,
                        "message": warning,
                        "xray_version": attached.core_version,
                        "node_version": attached.node_version,
                        "old_status": old_status,
                    }
                if is_mtproto and mtproto_start_timeouts == 0:
                    # The node holds its lock while telemt starts, so the probe above times out too.
                    NodeOperation._mtproto_start_timeouts[db_node.id] = 1
                    logger.warning(
                        f'"{db_node.name}" MTProto node is still starting after the Start timeout; '
                        "retrying on the next check"
                    )
                    return None

            detail = e.detail[:1020] + "..." if len(e.detail) > 1024 else e.detail
            if is_mtproto and "invalid backend type" in e.detail.lower():
                detail = MTPROTO_UNSUPPORTED_NODE_MESSAGE

            logger.error(f"Failed to connect node {db_node.name} with id {db_node.id}, Error: {detail}")

            return {
                "node_id": db_node.id,
                "status": NodeStatus.error,
                "message": detail,
                "xray_version": "",
                "node_version": "",
                "old_status": old_status,
            }
        finally:
            NodeOperation._in_flight_connects.discard(db_node.id)

    async def _connect_single_node_background(self, node_id: int, *, force_start: bool = False) -> None:
        try:
            async with GetDB() as db:
                await self._connect_single_impl(db, node_id, force_start=force_start)
        except Exception as exc:
            logger.error(f"Background node connection failed for node {node_id}: {exc}")

    @staticmethod
    def _warn_short_keep_alive(node_name: str, keep_alive: int) -> None:
        # Values that work today stay valid; this only explains a stopped core later.
        if keep_alive_too_short(keep_alive):
            logger.warning(
                'Node "%s" keep_alive %ss is short: the panel sends a heartbeat every %ss, and %s stop its '
                "core. Use at least %ss (120-300s on unstable links), or 0 to never stop it.",
                node_name,
                keep_alive,
                f"{heartbeat_interval(keep_alive):g}",
                "two lost in a row or a job leader change" if needs_job_leader() else "two lost in a row",
                shortest_safe_keep_alive(),
            )

    async def create_node(self, db: AsyncSession, new_node: NodeCreate, admin: AdminDetails) -> NodeResponse:
        await self.get_validated_core_config(db, new_node.core_config_id)
        try:
            db_node = await create_node(db, new_node)
        except IntegrityError:
            await self.raise_error(message=f'Node "{new_node.name}" already exists', code=409, db=db)
        return await self.activate_created_node(db, db_node, admin.username)

    async def activate_created_node(self, db: AsyncSession, db_node: Node, username: str) -> NodeResponse:
        self._warn_short_keep_alive(db_node.name, db_node.keep_alive)

        try:
            await self._update_node_impl(db_node)
            asyncio.create_task(self._connect_single_node_background(db_node.id))
        except NodeAPIError as e:
            await self._update_single_node_status(db, db_node.id, NodeStatus.error, message=e.detail)

        logger.info(f'New node "{db_node.name}" with id "{db_node.id}" added by admin "{username}"')

        node = NodeResponse.model_validate(db_node)
        asyncio.create_task(notification.create_node(node, username))

        return node

    async def modify_node(self, db: AsyncSession, node_id: int, modified_node: NodeModify, admin: AdminDetails) -> Node:
        db_node = await self.get_validated_node(db=db, node_id=node_id)
        if modified_node.core_config_id is not None:
            await self.get_validated_core_config(db, modified_node.core_config_id)

        updates = modified_node.model_dump(exclude_none=True, exclude_unset=True)
        current = {field: getattr(db_node, field) for field in NODE_RESTART_FIELDS}
        # A node without a core runs the default core; sending it is not a core change.
        current["core_config_id"] = current["core_config_id"] or 1
        force_start = any(field in updates and updates[field] != current[field] for field in NODE_RESTART_FIELDS)

        try:
            db_node = await modify_node(db, db_node, modified_node)
        except IntegrityError:
            await self.raise_error(message=f'Node "{db_node.name}" already exists', code=409, db=db)
        if "keep_alive" in updates and updates["keep_alive"] != current["keep_alive"]:
            self._warn_short_keep_alive(db_node.name, db_node.keep_alive)

        if db_node.status in (NodeStatus.disabled, NodeStatus.limited):
            await self.disconnect_single_node(db_node.id)
        else:
            try:
                await self._update_node_impl(db_node)
                asyncio.create_task(self._connect_single_node_background(db_node.id, force_start=force_start))
            except NodeAPIError as e:
                await self._update_single_node_status(db, db_node.id, NodeStatus.error, message=e.detail)

        logger.info(f'Node "{db_node.name}" with id "{db_node.id}" modified by admin "{admin.username}"')

        node = NodeResponse.model_validate(db_node)
        asyncio.create_task(notification.modify_node(node, admin.username))

        return node

    async def remove_node(self, db: AsyncSession, node_id: int, admin: AdminDetails) -> None:
        db_node: Node = await self.get_validated_node(db=db, node_id=node_id)
        node_response = NodeResponse.model_validate(db_node)

        await self._remove_node_impl(db_node.id)
        await remove_node(db=db, db_node=db_node)

        logger.info(f'Node "{node_response.name}" with id "{node_response.id}" deleted by admin "{admin.username}"')

        asyncio.create_task(notification.remove_node(node_response, admin.username))

    async def reset_node_usage(self, db: AsyncSession, node_id: int, admin: AdminDetails) -> NodeResponse:
        """
        Reset a node's traffic usage (uplink and downlink to 0) and create a log entry.

        Args:
            db: Database session
            node_id: ID of the node to reset
            admin: Admin performing the action

        Returns:
            NodeResponse: Updated node object
        """
        db_node = await self.get_validated_node(db=db, node_id=node_id)
        was_limited = db_node.status == NodeStatus.limited

        # Store old values for notification
        old_uplink = db_node.uplink
        old_downlink = db_node.downlink

        # Reset usage (creates log entry and sets uplink/downlink to 0)
        db_node = await reset_node_usage(db, db_node)

        if was_limited:
            await self.connect_single_node(db, db_node.id)
            db_node = await self.get_validated_node(db=db, node_id=node_id)

        # Create response
        node = NodeResponse.model_validate(db_node)

        # Send notification
        asyncio.create_task(notification.reset_node_usage(node, admin.username, old_uplink, old_downlink))

        logger.info(f'Node "{db_node.name}" (ID: {db_node.id}) usage reset by admin "{admin.username}"')

        return node

    async def connect_nodes_bulk(
        self,
        db: AsyncSession | None,
        nodes: list[Node],
        *,
        force_start: bool = False,
        stop_first: bool = True,
    ) -> None:
        """
        Connect multiple nodes and bulk update their statuses.

        Args:
            db (AsyncSession): Database session.
            nodes (list[Node]): List of nodes to connect.
            force_start: Push a new Start RPC (admin restart / core apply).
            stop_first: With force_start, stop each core before Start.

        Runs after a change that is already saved, so a missing node worker is only logged.
        """
        try:
            await self._connect_bulk_impl(db, nodes, force_start=force_start, stop_first=stop_first)
        except NodeWorkerUnavailableError as exc:
            logger.warning(f"Nodes were not started: {exc}")

    async def connect_single_node(
        self, db: AsyncSession, node_id: int, *, force_start: bool = False, health_check: bool = False
    ) -> None:
        """
        Connect a single node and update its status (optimized for single-node operations).

        Uses simple UPDATE statement instead of bulk update to avoid deadlock risks
        and unnecessary complexity.

        Args:
            db (AsyncSession): Database session.
            node_id (int): ID of the node to connect.
            force_start: Push a new Start RPC (admin restart / core apply).
            health_check: Defer automatic recovery status until probes confirm it.
        """
        if health_check:
            return await self.recover_node(db, node_id)
        return await self._connect_single_impl(db, node_id, force_start=force_start)

    async def disconnect_single_node(self, node_id: int) -> None:
        """
        Disconnect a single node from the node manager (stop it from running).

        Used when a node needs to be stopped (e.g., when limited or disabled).

        Args:
            node_id (int): ID of the node to disconnect.
        """
        await self._disconnect_single_impl(node_id)
        logger.info(f'Node "{node_id}" disconnected')

    async def restart_node(self, db: AsyncSession, node_id: int, admin: AdminDetails) -> None:
        try:
            await self.connect_single_node(db, node_id, force_start=True)
        except NodeWorkerUnavailableError as exc:
            await self.handle_rpc_error(exc)
        logger.info(f'Node "{node_id}" restarted by admin "{admin.username}"')

    async def restart_all_node(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        core_id: int | None = None,
        *,
        stop_first: bool = True,
        after_save: bool = False,
    ) -> None:
        """Restart nodes. ``after_save``: the change behind it is committed, so a missing node worker is only logged."""
        try:
            await self._restart_all_impl(db, admin, core_id, stop_first=stop_first)
        except NodeWorkerUnavailableError as exc:
            if not after_save:
                await self.handle_rpc_error(exc)
            logger.warning(f'Nodes were not restarted after a change by admin "{admin.username}": {exc}')
            return
        logger.info(f'All nodes restarted by admin "{admin.username}"')

    async def get_usage(
        self,
        db: AsyncSession,
        query: NodeUsageQuery,
    ) -> NodeUsageStatsList:
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        return await get_nodes_usage(
            db,
            start,
            end,
            period=query.period,
            node_id=query.node_id,
            group_by_node=query.group_by_node,
        )

    async def get_outbound_usage(
        self,
        db: AsyncSession,
        query: NodeOutboundUsageQuery,
    ) -> NodeOutboundUsageStatsList:
        # Outbound rows share the 10 minute bucket of node usage history
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        return await get_nodes_outbound_usage(
            db, start, end, period=query.period, node_id=query.node_id, group_by_node=query.group_by_node
        )

    async def get_user_count_metric(
        self,
        db: AsyncSession,
        metric: UserCountMetric,
        query: NodeUsageQuery,
    ) -> UserCountMetricStatsList:
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        try:
            validate_user_count_metric_scope(metric, node_id=query.node_id, group_by_node=query.group_by_node)
        except ValueError as exc:
            await self.raise_error(message=str(exc), code=400)

        return await get_user_count_metric_stats(
            db,
            admins=None,
            start=start,
            end=end,
            period=query.period,
            metric=metric,
            node_id=query.node_id,
            group_by_node=query.group_by_node,
        )

    async def get_logs(self, node_id: int) -> Callable[[], AsyncIterator[asyncio.Queue]]:
        return await self._get_logs_impl(node_id)

    async def get_node_stats_periodic(
        self, db: AsyncSession, node_id: int, query: NodeStatsPeriodQuery
    ) -> NodeStatsList:
        start, end = await self.validate_dates(query.start, query.end, True, period=query.period)

        return await get_node_stats(db, node_id, start, end, period=query.period)

    async def get_node_system_stats(self, node_id: int) -> NodeRealtimeStats:
        with phase("node.realtime"):
            return await self._node_stats_reads.run(node_id, lambda: self._get_node_stats_impl(node_id))

    async def get_nodes_system_stats(self) -> dict[int, NodeRealtimeStats | None]:
        return await self._get_nodes_stats_impl()

    async def get_outbounds_latency(
        self, node_id: int, name: str = "", timeout: int | None = None
    ) -> NodeOutboundsLatencyResponse:
        return await self._get_outbounds_latency_impl(node_id, name, timeout)

    async def test_outbounds(self, node_id: int, request: NodeOutboundTestRequest) -> NodeOutboundTestResponse:
        return await self._test_outbounds_impl(node_id, request)

    async def _get_node_stats_safe(self, node_id: int) -> NodeRealtimeStats | None:
        """Wrapper method that returns None instead of raising exceptions"""
        try:
            return await self.get_node_system_stats(node_id)
        except Exception as e:
            logger.error(f"Error getting system stats for node {node_id}: {e}")
            return None

    async def get_user_online_stats_by_node(self, node_id: int, user_id: int) -> dict[int, int]:
        return await self._get_user_online_stats_impl(node_id, user_id)

    async def get_user_ip_list_by_node(self, node_id: int, user_id: int) -> UserIPList:
        return await self._get_user_ip_list_impl(node_id, user_id)

    async def get_user_ip_list_all_nodes(self, user_id: int) -> UserIPListAll:
        return await self._get_user_ip_list_all_impl(user_id)

    async def _get_node_user_ip_list_safe(self, node_id: int, email: str) -> dict[str, int] | None:
        """Wrapper method that returns None instead of raising exceptions"""
        try:
            node = await node_manager.get_node(node_id)
            if node is None:
                return None

            stats = await node.get_user_online_ip_list(email=email)
            if stats is None:
                return None

            return stats.ips
        except NodeAPIError as e:
            if e.code != 404:
                logger.error(f"Error getting IP list for user {email} on node {node_id}: {e}")
            return None

    async def sync_node_users(self, db: AsyncSession, node_id: int, flush_users: bool = False) -> NodeResponse:
        return await self._sync_node_users_impl(db, node_id, flush_users)

    async def clear_usage_data(self, db: AsyncSession, table: UsageTable, query: NodeClearUsageQuery):
        if query.start and query.end and query.start >= query.end:
            await self.raise_error(code=400, message="Start time must be before end time.")

        try:
            await clear_usage_data(db, table, query.start, query.end)
            return {"detail": f"All data from '{table}' has been deleted successfully."}
        except Exception as e:
            await self.raise_error(code=400, message=f"Deletion failed due to server error: {e!s}")

    async def _require_maintenance(self, db: AsyncSession, node_id: int) -> None:
        node = await self.get_validated_node(db, node_id, load_usage_logs=False)
        if node.api_port == 0:
            await self.raise_error(message="Maintenance service is disabled", code=409)

    async def hard_reset_node(self, db: AsyncSession, node_id: int) -> dict:
        await self._require_maintenance(db, node_id)
        return await self._hard_reset_node_impl(db, node_id)

    async def update_node(self, db: AsyncSession, node_id: int) -> dict:
        await self._require_maintenance(db, node_id)
        return await self._update_node_api_impl(db, node_id)

    async def update_core(self, db: AsyncSession, node_id: int, node_core_update: NodeCoreUpdate) -> dict:
        await self._require_maintenance(db, node_id)
        return await self._update_core_impl(db, node_id, node_core_update)

    async def update_geofiles(self, db: AsyncSession, node_id: int, node_geofiles_update: NodeGeoFilesUpdate) -> dict:
        await self._require_maintenance(db, node_id)
        return await self._update_geofiles_impl(db, node_id, node_geofiles_update)

    async def _update_node_local(self, db_node: Node) -> None:
        await node_manager.update_node(db_node)

    async def _update_node_sync(self, db_node: Node) -> None:
        await self._update_node_local(db_node)
        await publish_node_sync("upsert", db_node.id)

    async def _update_node_remote(self, db_node: Node) -> None:
        await node_nats_client.publish("update_node", {"node_id": db_node.id})

    async def _remove_node_local(self, node_id: int) -> None:
        await node_manager.remove_node(node_id)
        await clear_bridge_memory_for_node(node_id)
        NodeOperation._drop_mtproto_start_timeouts(node_id)

    async def _remove_node_sync(self, node_id: int) -> None:
        await self._remove_node_local(node_id)
        await publish_node_sync("remove", node_id)

    async def _remove_node_remote(self, node_id: int) -> None:
        await node_nats_client.publish("remove_node", {"node_id": node_id})

    @staticmethod
    async def _release_read_session(db: AsyncSession | None) -> None:
        """Return a read-only session's connection to the pool before long-running node I/O.

        Precondition: the caller must have committed any prior writes (or executed reads only).
        SQLAlchemy does not expose a flag for flushed or Core DML, so this helper skips closing
        only when ORM-tracked pending changes exist and must only be called at commit-clean points.
        """
        if db is None or not hasattr(db, "in_transaction") or not db.in_transaction():
            return
        if getattr(db, "new", None) or getattr(db, "dirty", None) or getattr(db, "deleted", None):
            return
        await db.close()

    async def _connect_nodes_bulk_local(
        self, db: AsyncSession | None, nodes: list[Node], *, force_start: bool = False, stop_first: bool = True
    ) -> None:
        if not nodes:
            return

        node_names = {node.id: node.name for node in nodes if node is not None}
        core_ids = {node.core_config_id or 1 for node in nodes}
        cores_by_id, users_by_core = await self._get_core_users_map(core_ids)
        sem = asyncio.Semaphore(CONNECT_CONCURRENCY)
        status_write_lock = asyncio.Lock()

        async def connect_single(node: Node) -> dict | None:
            if node is None or node.status in (NodeStatus.disabled, NodeStatus.limited):
                return

            async with sem:
                try:
                    await node_manager.update_node(node)
                except NodeAPIError as e:
                    return {
                        "node_id": node.id,
                        "status": NodeStatus.error,
                        "message": e.detail,
                        "xray_version": "",
                        "node_version": "",
                        "old_status": node.status,
                    }

                core_id = node.core_config_id or 1
                return await self.connect_node(
                    node,
                    cores_by_id.get(core_id),
                    users_by_core.get(core_id, []),
                    force_start=force_start,
                    stop_first=stop_first,
                )

        async def connect_group(group: list[Node]) -> None:
            results = await asyncio.gather(*[connect_single(node) for node in group])

            # Filter out None results
            valid_results = [r for r in results if r is not None]
            if not valid_results:
                return

            notifications_to_send = []
            for result in valid_results:
                node_name = node_names.get(result["node_id"])
                if node_name is None:
                    continue

                # Create lightweight notification object
                node_notif = NodeNotification(
                    id=result["node_id"],
                    name=node_name,
                    xray_version=result.get("xray_version"),
                    node_version=result.get("node_version"),
                    message=result.get("message"),
                )

                notifications_to_send.append(
                    {
                        "node": node_notif,
                        "status": result["status"],
                        "old_status": result["old_status"],
                    }
                )

            # Bulk update the group's statuses in ONE query, on its own short-lived session: a retry after a
            # deadlock rolls back, which would expire ORM instances on a shared caller session. Serializing the
            # write lock keeps a single bulk connect within one pool connection even when both groups finish together.
            async with status_write_lock, GetDB() as status_db:
                replaced_statuses = await bulk_update_node_status(status_db, valid_results)

            # Send notifications only for rows whose status transition actually landed.
            for notif in notifications_to_send:
                if notif["node"].id not in replaced_statuses:
                    continue
                # The health check may have written and reported an error during the Start: that needs its recovery.
                # An error of the Start is news even then, so it is compared with the status from before.
                replaced = replaced_statuses[notif["node"].id]
                if notif["status"] == NodeStatus.connected and replaced != NodeStatus.connected:
                    asyncio.create_task(notification.connect_node(notif["node"]))
                elif notif["status"] == NodeStatus.error and notif["old_status"] != NodeStatus.error:
                    asyncio.create_task(notification.error_node(notif["node"]))

        # An MTProto Start can take up to MTPROTO_START_TIMEOUT, so MTProto nodes get their own
        # status write instead of holding back the status and notifications of every other node.
        def is_mtproto(node: Node) -> bool:
            core = cores_by_id.get(node.core_config_id or 1)
            return getattr(core, "type", None) == CoreType.mtproto

        groups = [
            [node for node in nodes if not is_mtproto(node)],
            [node for node in nodes if is_mtproto(node)],
        ]
        await asyncio.gather(*[connect_group(group) for group in groups if group])

    async def _connect_nodes_bulk_sync(
        self, db: AsyncSession | None, nodes: list[Node], *, force_start: bool = False, stop_first: bool = True
    ) -> None:
        await self._connect_nodes_bulk_local(db, nodes, force_start=force_start, stop_first=stop_first)
        for node in nodes:
            if node is not None and node.status not in (NodeStatus.disabled, NodeStatus.limited):
                await publish_node_sync("connect", node.id)

    async def _connect_nodes_bulk_remote(
        self, db: AsyncSession | None, nodes: list[Node], *, force_start: bool = False, stop_first: bool = True
    ) -> None:
        if not nodes:
            return
        await self._send_node_command(
            "connect_nodes_bulk",
            {"node_ids": [node.id for node in nodes], "force_start": force_start, "stop_first": stop_first},
        )

    async def recover_node(self, db: AsyncSession, node_id: int) -> None:
        """Repair a node, leaving status/notifications to consecutive health probes."""
        if (
            await self._connect_single_node_local(db, node_id, defer_health_status=True)
            and needs_shared_bridge_memory()
        ):
            await publish_node_sync("connect", node_id)

    async def _connect_single_node_local(
        self, db: AsyncSession, node_id: int, *, force_start: bool = False, defer_health_status: bool = False
    ) -> bool:
        db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if db_node is None or db_node.status in (NodeStatus.disabled, NodeStatus.limited):
            return False

        core_id = db_node.core_config_id or 1
        cores_by_id, users_by_core = await self._get_core_users_map({core_id})
        core = cores_by_id.get(core_id)
        users = users_by_core.get(core_id, [])

        # Update node manager
        old_status = db_node.status
        try:
            await node_manager.update_node(db_node)
        except NodeAPIError as e:
            if defer_health_status:
                logger.warning("Node recovery failed for %s: %s", node_id, e.detail)
                return False
            # Update status to error using simple CRUD
            await update_node_status(
                db=db,
                db_node=db_node,
                status=NodeStatus.error,
                message=e.detail,
            )

            if old_status != NodeStatus.error:
                node_notif = NodeNotification(
                    id=db_node.id,
                    name=db_node.name,
                    message=e.detail,
                )
                asyncio.create_task(notification.error_node(node_notif))
            return False

        # Connect the node
        result = await NodeOperation.connect_node(db_node, core, users, force_start=force_start)

        if not result:
            return False
        if defer_health_status:
            # A successful Start/attach is not yet a sustained health recovery.
            # A failed repair must not bypass the health failure threshold either.
            return result["status"] == NodeStatus.connected

        # Update status using simple CRUD (NOT bulk!)
        await update_node_status(
            db=db,
            db_node=db_node,
            status=result["status"],
            message=result.get("message", ""),
            xray_version=result.get("xray_version", ""),
            node_version=result.get("node_version", ""),
        )

        # Send appropriate notification
        if result["status"] == NodeStatus.connected and result["old_status"] != NodeStatus.connected:
            node_notif = NodeNotification(
                id=db_node.id,
                name=db_node.name,
                xray_version=result.get("xray_version"),
                node_version=result.get("node_version"),
            )
            asyncio.create_task(notification.connect_node(node_notif))
        elif result["status"] == NodeStatus.error and result["old_status"] != NodeStatus.error:
            node_notif = NodeNotification(
                id=db_node.id,
                name=db_node.name,
                message=result.get("message"),
            )
            asyncio.create_task(notification.error_node(node_notif))

        return True

    async def _connect_single_node_sync(self, db: AsyncSession, node_id: int, *, force_start: bool = False) -> None:
        if await self._connect_single_node_local(db, node_id, force_start=force_start):
            await publish_node_sync("connect", node_id)

    async def _send_node_command(self, action: str, payload: dict) -> None:
        """Send a start to the node worker.

        Raises when nobody received a restart; the callers decide whether that fails their request. Any other start
        is only logged: a node worker connects every node when it starts.
        """
        try:
            await node_nats_client.send(action, payload)
        except NodeWorkerUnavailableError as exc:
            if payload.get("force_start"):
                raise
            logger.warning(f"Node command {action} was not received: {exc}")

    async def _connect_single_node_remote(self, db: AsyncSession, node_id: int, *, force_start: bool = False) -> None:
        await self._send_node_command("connect_node", {"node_id": node_id, "force_start": force_start})

    async def _disconnect_single_node_local(self, node_id: int) -> None:
        await node_manager.remove_node(node_id)
        NodeOperation._drop_mtproto_start_timeouts(node_id)

    async def _disconnect_single_node_sync(self, node_id: int) -> None:
        await self._disconnect_single_node_local(node_id)
        await publish_node_sync("disconnect", node_id)

    async def _disconnect_single_node_remote(self, node_id: int) -> None:
        await node_nats_client.publish("disconnect_node", {"node_id": node_id})

    async def _restart_all_nodes_local(
        self, db: AsyncSession, admin: AdminDetails, core_id: int | None, *, stop_first: bool = True
    ) -> None:
        nodes, _ = await get_nodes(
            db,
            query=NodeListQuery(
                core_id=core_id,
                status=[NodeStatus.connected, NodeStatus.connecting, NodeStatus.error],
            ),
            load_usage_logs=False,
        )
        await NodeOperation._release_read_session(db)
        await self.connect_nodes_bulk(None, nodes, force_start=True, stop_first=stop_first)

    async def _restart_all_nodes_remote(
        self, db: AsyncSession, admin: AdminDetails, core_id: int | None, *, stop_first: bool = True
    ) -> None:
        await self._send_node_command(
            "connect_nodes_bulk", {"core_id": core_id, "force_start": True, "stop_first": stop_first}
        )

    async def _get_logs_local(self, node_id: int) -> Callable[[], AsyncIterator[asyncio.Queue]]:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        return node.stream_logs

    async def _get_logs_remote(self, node_id: int) -> Callable[[], AsyncIterator[asyncio.Queue]]:
        await self.raise_error(message="Node logs are only available via node-worker", code=409)

    async def _get_node_system_stats_local(self, node_id: int) -> NodeRealtimeStats:
        node = await node_manager.get_node(node_id)

        if node is None:
            await self.raise_error(message="Node not found", code=404)

        try:
            stats = await node.get_system_stats()
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)

        if stats is None:
            await self.raise_error(message="Stats not found", code=404)

        return NodeRealtimeStats(
            mem_total=stats.mem_total,
            mem_used=stats.mem_used,
            cpu_cores=stats.cpu_cores,
            cpu_usage=stats.cpu_usage,
            incoming_bandwidth_speed=stats.incoming_bandwidth_speed,
            outgoing_bandwidth_speed=stats.outgoing_bandwidth_speed,
            uptime=stats.uptime,
        )

    async def _get_node_system_stats_remote(self, node_id: int) -> NodeRealtimeStats:
        try:
            data = await node_nats_client.request("get_node_system_stats", {"node_id": node_id})
            return NodeRealtimeStats.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _get_nodes_system_stats_local(self) -> dict[int, NodeRealtimeStats | None]:
        nodes = await node_manager.get_healthy_nodes()
        stats_tasks = {id: asyncio.create_task(self._get_node_stats_safe(id)) for id, _ in nodes}

        await asyncio.gather(*stats_tasks.values(), return_exceptions=True)

        results = {}
        for node_id, task in stats_tasks.items():
            if task.exception():
                results[node_id] = None
            else:
                results[node_id] = task.result()

        return results

    async def _get_nodes_system_stats_remote(self) -> dict[int, NodeRealtimeStats | None]:
        try:
            data = await node_nats_client.request("get_nodes_system_stats", {})
            return {
                int(node_id): (NodeRealtimeStats.model_validate(value) if value else None)
                for node_id, value in data.items()
            }
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _get_outbounds_latency_local(
        self, node_id: int, name: str = "", timeout: int | None = None
    ) -> NodeOutboundsLatencyResponse:
        node = await node_manager.get_node(node_id)

        if node is None:
            await self.raise_error(message="Node not found", code=404)

        try:
            latency = await node.get_outbounds_latency(name=name, timeout=timeout)
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)

        if latency is None:
            await self.raise_error(message="Latency not found", code=404)

        return NodeOutboundsLatencyResponse(
            latencies=[
                {
                    "name": item.name,
                    "alive": item.alive,
                    "delay": item.delay,
                    "link": item.link,
                    "last_seen_time": item.last_seen_time,
                    "last_try_time": item.last_try_time,
                    "source": item.source,
                }
                for item in latency.latencies
            ]
        )

    async def _get_outbounds_latency_remote(
        self, node_id: int, name: str = "", timeout: int | None = None
    ) -> NodeOutboundsLatencyResponse:
        try:
            data = await node_nats_client.request(
                "get_outbounds_latency",
                {"node_id": node_id, "name": name, "timeout": timeout},
                timeout=timeout,
            )
            return NodeOutboundsLatencyResponse.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _test_outbounds_local(self, node_id: int, request: NodeOutboundTestRequest) -> NodeOutboundTestResponse:
        node = await node_manager.get_node(node_id)

        if node is None:
            await self.raise_error(message="Node not found", code=404)

        try:
            response = await node.test_outbounds(
                outbounds=json.dumps(request.outbounds),
                tags=request.tags,
                mode=request.mode.value,
                url=str(request.url),
                dns=json.dumps(request.dns) if request.dns else "",
                test_timeout=request.timeout,
            )
        except NodeAPIError as e:
            # Over REST an older node has no such route, over gRPC no such method.
            if e.code == 404 or "unknown method" in e.detail:
                await self.raise_error(message="This node is too old to test outbounds. Update it first.", code=501)
            await self.raise_error(message=e.detail, code=e.code)

        return NodeOutboundTestResponse.model_validate(response)

    async def _test_outbounds_remote(self, node_id: int, request: NodeOutboundTestRequest) -> NodeOutboundTestResponse:
        try:
            data = await node_nats_client.request(
                "test_outbounds",
                {"node_id": node_id, "request": request.model_dump(mode="json")},
                timeout=request.timeout + _OUTBOUND_TEST_RPC_MARGIN,
            )
            return NodeOutboundTestResponse.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    # The routes have already loaded the user and checked access, so the three lookups below only need the id.
    async def _get_user_online_stats_local(self, node_id: int, user_id: int) -> dict[int, int]:
        node = await node_manager.get_node(node_id)

        if node is None:
            await self.raise_error(message="Node not found", code=404)

        try:
            stats = await node.get_user_online_stats(email=f"{user_id}")
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)

        if stats is None:
            await self.raise_error(message="Stats not found", code=404)

        return {node_id: stats.value}

    async def _get_user_online_stats_remote(self, node_id: int, user_id: int) -> dict[int, int]:
        try:
            return await node_nats_client.request("get_user_online_stats", {"node_id": node_id, "user_id": user_id})
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _get_user_ip_list_local(self, node_id: int, user_id: int) -> UserIPList:
        email = f"{user_id}"
        ips = await self._get_node_user_ip_list_safe(node_id, email)

        if ips is None:
            await self.raise_error(message="Node unavailable or user not found", code=404)

        return UserIPList(ips=ips)

    async def _get_user_ip_list_remote(self, node_id: int, user_id: int) -> UserIPList:
        try:
            data = await node_nats_client.request("get_user_ip_list", {"node_id": node_id, "user_id": user_id})
            return UserIPList.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _get_user_ip_list_all_local(self, user_id: int) -> UserIPListAll:
        nodes = await node_manager.get_healthy_nodes()
        email = f"{user_id}"

        ip_list_tasks = {id: asyncio.create_task(self._get_node_user_ip_list_safe(id, email)) for id, _ in nodes}

        await asyncio.gather(*ip_list_tasks.values(), return_exceptions=True)

        results = {}
        for node_id, task in ip_list_tasks.items():
            if task.exception() or task.result() is None:
                continue
            else:
                results[node_id] = UserIPList(ips=task.result())

        return UserIPListAll(nodes=results)

    async def _get_user_ip_list_all_remote(self, user_id: int) -> UserIPListAll:
        try:
            data = await node_nats_client.request("get_user_ip_list_all", {"user_id": user_id})
            return UserIPListAll.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _sync_node_users_local(self, db: AsyncSession, node_id: int, flush_users: bool) -> NodeResponse:
        db_node = await self.get_validated_node(db, node_id=node_id)

        if db_node.status != NodeStatus.connected:
            await self.raise_error(message="Node is not connected", code=406)

        pg_node = await node_manager.get_node(node_id)
        if pg_node is None:
            await self.raise_error(message="Node is not connected", code=409)

        core_id = db_node.core_config_id or 1
        try:
            # Defer the snapshot read: sync_full takes it inside the node's
            # fence, after any queued deltas were drained, so nothing created
            # between the read and the flush can be lost.
            cores_by_id, users_by_core = await self._get_core_users_map({core_id})
            if cores_by_id.get(core_id) is None:
                # An empty list would remove every user from the node
                await self.raise_error(message=f"Core config {core_id} cannot be loaded, see the panel log", code=409)
            users = users_by_core.get(core_id, [])
            if await node_manager.sync_full(node_id, users, flush_pending=flush_users) is None:
                await self.raise_error(message="Node is not connected", code=409)
        except UserSyncPreemptedError:
            # An edit of the node's connection or its removal won; this is not a node fault,
            # so the node status is left alone and the admin can simply retry.
            await self.raise_error(
                message="User sync was interrupted by a change to the node's connection or its removal, retry",
                code=409,
            )
        except FullSyncConflictError as e:
            # Another snapshot (a Start, a repair) holds the node's fence (409), or deliveries are
            # still in flight past their lease (503); nothing reached the node.
            await self.raise_error(message=e.detail, code=e.code)
        except NodeAPIError as e:
            core = await core_manager.get_core(core_id)
            if core is not None and core.type == CoreType.mtproto and is_mtproto_retry_later_error(e):
                # The node keeps applying the users after this call returns: not a node failure.
                logger.info(f'"{db_node.name}" MTProto node is still applying the users: {e.detail}')
                node_answer = (e.detail or "").strip()
                message = (
                    f"{MTPROTO_SYNC_PENDING_MESSAGE} Node: {node_answer}"
                    if node_answer
                    else MTPROTO_SYNC_PENDING_MESSAGE
                )
                await self.raise_error(message=message, code=409)
            await update_node_status(db=db, db_node=db_node, status=NodeStatus.error, message=e.detail)
            await self.raise_error(message=e.detail, code=e.code)

        return NodeResponse.model_validate(db_node)

    async def _sync_node_users_remote(self, db: AsyncSession, node_id: int, flush_users: bool) -> NodeResponse:
        await self.get_validated_node(db, node_id)
        await NodeOperation._release_read_session(db)
        try:
            await node_nats_client.request(
                "sync_node_users",
                {"node_id": node_id, "flush_users": flush_users},
                timeout=_MAINTENANCE_RPC_TIMEOUT,
                subject=node_sync_subject(),
            )
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)
        except nats.errors.NoRespondersError:
            await self.raise_error(
                message="No node worker of this version is running, the users were not synced", code=503
            )
        except TimeoutError:
            await self.raise_error(message="The node worker is still syncing the users, check the node", code=504)
        return NodeResponse.model_validate(await self.get_validated_node(db, node_id))

    @staticmethod
    async def refresh_node_versions(
        db: AsyncSession,
        node_id: int,
        node: PasarGuardNode,
        timeout: int | None = None,
        *,
        persist: bool = True,
    ) -> bool:
        """Read live versions and persist them only for the current connected node."""
        info = await node.info(timeout=timeout)
        if info is None or not info.started or not info.node_version or not info.core_version:
            return False
        if await node_manager.get_node(node_id) is not node:
            return False

        if not persist:
            await node.set_reported_versions(info.node_version, info.core_version)
            return True

        db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if db_node is None or db_node.status != NodeStatus.connected:
            return False
        if db_node.node_version != info.node_version or db_node.xray_version != info.core_version:
            db_node.node_version = info.node_version
            db_node.xray_version = info.core_version
            await db.commit()
        await node.set_reported_versions(info.node_version, info.core_version)
        return True

    @staticmethod
    async def _mark_node_reconnecting_after_update(db: AsyncSession, node_id: int, node: PasarGuardNode) -> None:
        """Leave a restarted node for the health job to attach or start."""
        db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if db_node is None or db_node.status in (NodeStatus.disabled, NodeStatus.limited):
            return
        await update_node_status(
            db,
            db_node,
            NodeStatus.connecting,
            message="",
            xray_version="",
            node_version="",
        )
        await node.set_health(Health.NOT_CONNECTED)

    async def _hard_reset_node_local(self, db: AsyncSession, node_id: int) -> dict:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        try:
            response = await node.hard_reset()
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)
        await self._mark_node_reconnecting_after_update(db, node_id, node)
        return response.json()

    async def _hard_reset_node_remote(self, db: AsyncSession, node_id: int) -> dict:
        try:
            return await node_nats_client.request(
                "hard_reset_node", {"node_id": node_id}, timeout=_MAINTENANCE_RPC_TIMEOUT
            )
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _update_node_api_local(self, db: AsyncSession, node_id: int) -> dict:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        try:
            response = await node.update_node()
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)
        await self._mark_node_reconnecting_after_update(db, node_id, node)
        return response.json()

    async def _update_node_api_remote(self, db: AsyncSession, node_id: int) -> dict:
        try:
            return await node_nats_client.request(
                "update_node_api", {"node_id": node_id}, timeout=_MAINTENANCE_RPC_TIMEOUT
            )
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _update_core_local(self, db: AsyncSession, node_id: int, node_core_update: NodeCoreUpdate) -> dict:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        try:
            response = await node.update_core(node_core_update.model_dump(mode="json"))
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)
        await self._mark_node_reconnecting_after_update(db, node_id, node)
        return response.json()

    async def _update_core_remote(self, db: AsyncSession, node_id: int, node_core_update: NodeCoreUpdate) -> dict:
        return await node_nats_client.request(
            "update_core",
            {"node_id": node_id, "core_update": node_core_update.model_dump(mode="json")},
            timeout=_MAINTENANCE_RPC_TIMEOUT,
        )

    async def _update_geofiles_local(
        self, db: AsyncSession, node_id: int, node_geofiles_update: NodeGeoFilesUpdate
    ) -> dict:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        try:
            response = await node.update_geofiles(node_geofiles_update.model_dump(mode="json"))
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)
        await self._mark_node_reconnecting_after_update(db, node_id, node)
        return response.json()

    async def _update_geofiles_remote(
        self, db: AsyncSession, node_id: int, node_geofiles_update: NodeGeoFilesUpdate
    ) -> dict:
        return await node_nats_client.request(
            "update_geofiles",
            {"node_id": node_id, "geofiles_update": node_geofiles_update.model_dump(mode="json")},
            timeout=_MAINTENANCE_RPC_TIMEOUT,
        )

    async def bulk_remove_nodes(
        self, db: AsyncSession, bulk_nodes: BulkNodeSelection, admin: AdminDetails
    ) -> RemoveNodesResponse:
        """Remove multiple nodes by ID"""
        db_nodes = []
        for node_id in bulk_nodes.ids:
            db_node = await self.get_validated_node(db, node_id)
            db_nodes.append(db_node)

        node_ids = [n.id for n in db_nodes]
        node_names = [n.name for n in db_nodes]
        node_responses = [NodeResponse.model_validate(n) for n in db_nodes]

        # Remove nodes from RPC first
        for node_id in node_ids:
            await self._remove_node_impl(node_id)

        # Batch delete using CRUD function
        await remove_nodes(db, node_ids)

        # Notify
        for node_response in node_responses:
            logger.info(f'Node "{node_response.name}" with id "{node_response.id}" deleted by admin "{admin.username}"')
            asyncio.create_task(notification.remove_node(node_response, admin.username))

        return RemoveNodesResponse(nodes=node_names, count=len(db_nodes))

    async def _get_validated_nodes(self, db: AsyncSession, node_ids: list[int] | set[int]) -> list[Node]:
        if not node_ids:
            return []

        ids_list = list(node_ids)
        db_nodes, _ = await get_nodes(db, NodeListQuery(ids=ids_list, limit=len(ids_list)), load_usage_logs=False)

        found_ids = {n.id for n in db_nodes}
        missing = set(ids_list) - found_ids
        if missing:
            await self.raise_error(message="Node not found", code=404)

        return list(db_nodes)

    @staticmethod
    def _build_bulk_action_response(nodes: list[Node | NodeResponse]) -> BulkNodesActionResponse:
        names = [node.name for node in nodes]
        return BulkNodesActionResponse(nodes=names, count=len(names))

    @staticmethod
    def _build_node_modify_payload(node: Node) -> NodeModify:
        return NodeModify(
            name=node.name,
            address=node.address,
            port=node.port,
            api_port=node.api_port,
            usage_coefficient=node.usage_coefficient,
            connection_type=node.connection_type,
            server_ca=node.server_ca,
            certificate_sha256=node.certificate_sha256,
            keep_alive=node.keep_alive,
            core_config_id=node.core_config_id,
            api_key=node.api_key,
            data_limit=node.data_limit,
            data_limit_reset_strategy=node.data_limit_reset_strategy,
            reset_time=node.reset_time,
            default_timeout=node.default_timeout,
            internal_timeout=node.internal_timeout,
        )

    async def bulk_set_nodes_status(
        self,
        db: AsyncSession,
        bulk_nodes: BulkNodeSelection,
        admin: AdminDetails,
        *,
        status: NodeStatus,
    ) -> BulkNodesActionResponse:
        db_nodes = await self._get_validated_nodes(db, bulk_nodes.ids)
        nodes_to_update = [db_node for db_node in db_nodes if db_node.status != status]

        for db_node in nodes_to_update:
            payload = self._build_node_modify_payload(db_node)
            payload.status = status
            await self.modify_node(db, node_id=db_node.id, modified_node=payload, admin=admin)

        action = "enabled" if status != NodeStatus.disabled else "disabled"
        for db_node in nodes_to_update:
            logger.info(f'Node "{db_node.name}" bulk {action} by admin "{admin.username}"')

        return self._build_bulk_action_response(nodes_to_update)

    async def bulk_reset_nodes_usage(
        self, db: AsyncSession, bulk_nodes: BulkNodeSelection, admin: AdminDetails
    ) -> BulkNodesActionResponse:
        db_nodes = await self._get_validated_nodes(db, bulk_nodes.ids)
        old_usages = {node.id: (node.uplink, node.downlink) for node in db_nodes}
        limited_node_ids = {node.id for node in db_nodes if node.status == NodeStatus.limited}

        db_nodes = await bulk_reset_node_usage(db, db_nodes)

        for db_node in db_nodes:
            if db_node.id in limited_node_ids:
                await self.connect_single_node(db, db_node.id)
                db_node = await self.get_validated_node(db=db, node_id=db_node.id)

            node = NodeResponse.model_validate(db_node)
            old_uplink, old_downlink = old_usages[db_node.id]
            asyncio.create_task(notification.reset_node_usage(node, admin.username, old_uplink, old_downlink))
            logger.info(f'Node "{db_node.name}" usage reset by admin "{admin.username}"')

        return self._build_bulk_action_response(db_nodes)

    async def bulk_restart_nodes(
        self, db: AsyncSession, bulk_nodes: BulkNodeSelection, admin: AdminDetails
    ) -> BulkNodesActionResponse:
        db_nodes = await self._get_validated_nodes(db, bulk_nodes.ids)
        response = self._build_bulk_action_response(db_nodes)
        await NodeOperation._release_read_session(db)

        try:
            await self._connect_bulk_impl(None, db_nodes, force_start=True)
        except NodeWorkerUnavailableError as exc:
            await self.handle_rpc_error(exc)

        for node_name in response.nodes:
            logger.info(f'Node "{node_name}" restarted by admin "{admin.username}"')

        return response

    async def bulk_update_nodes(
        self, db: AsyncSession, bulk_nodes: BulkNodeSelection, admin: AdminDetails
    ) -> BulkNodesActionResponse:
        db_nodes = await self._get_validated_nodes(db, bulk_nodes.ids)

        updated_nodes = []
        errors = []
        for db_node in db_nodes:
            try:
                await self.update_node(db, db_node.id)
            except HTTPException as exc:
                errors.append(exc)
                logger.warning(f'Node "{db_node.name}" bulk update failed by admin "{admin.username}": {exc}')
                continue

            updated_nodes.append(db_node)
            logger.info(f'Node "{db_node.name}" updated by admin "{admin.username}"')

        if not updated_nodes and errors:
            raise errors[0]

        return self._build_bulk_action_response(updated_nodes)
