import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from functools import partial
from typing import Any

from aiorwlock import RWLock
from PasarGuardNodeBridge import Health, NodeType, PasarGuardNode
from PasarGuardNodeBridge.common.service_pb2 import User as ProtoUser

from app.db.models import Node, NodeConnectionType
from app.node.bridge import create_node
from app.node.nats_memory import ensure_bridge_memory, get_bridge_memory
from app.node.user import core_users
from app.utils.logger import get_logger
from config import nats_settings

type_map = {
    NodeConnectionType.rest: NodeType.rest,
    NodeConnectionType.grpc: NodeType.grpc,
}


class UserSyncPreemptedError(RuntimeError):
    """A connection change or removal of the node cancelled an in-flight user sync."""


class NodeManager:
    def __init__(self):
        self._nodes: dict[int, PasarGuardNode] = {}
        self._node_signatures: dict[int, tuple] = {}
        # keep_alive goes to Start, not to the bridge object; the heartbeat reads it here.
        self._keep_alives: dict[int, int] = {}
        self._user_sync_locks: dict[int, asyncio.Lock] = {}
        self._user_sync_tasks: dict[int, set[asyncio.Task]] = {}
        self._lock = RWLock(fast=True)
        # Counts the user changes this process has sent to nodes, see SharedNodeUserReads.
        self.user_changes = 0
        self.logger = get_logger("node-manager")

    @staticmethod
    def _connection_signature(node: Node) -> tuple:
        """Fields that, if changed, actually require tearing down the remote backend."""
        return (
            node.connection_type,
            node.address,
            node.port,
            node.api_port,
            node.server_ca,
            node.certificate_sha256,
            node.api_key,
            node.default_timeout,
            node.internal_timeout,
            node.proxy_url,
        )

    def _create_node_kwargs(self, node: Node) -> dict:
        kwargs = {
            "connection": type_map[node.connection_type],
            "address": node.address,
            "port": node.port,
            "api_port": node.api_port,
            "server_ca": node.server_ca,
            "certificate_sha256": node.certificate_sha256,
            "api_key": node.api_key,
            "name": node.name,
            "logger": self.logger,
            "default_timeout": node.default_timeout,
            "internal_timeout": node.internal_timeout,
            "proxy": node.proxy_url,
            "extra": self._node_metadata(node),
            "node_id": str(node.id),
            # A delivery claim must outlive the slowest single RPC so an expired
            # claim always means its send is no longer in flight.
            "sync_lease_seconds": max(30.0, 2.0 * float(node.internal_timeout or 15) + 5.0),
        }
        store, coordinator, worker_id = get_bridge_memory()
        if store is not None and coordinator is not None:
            kwargs["user_sync_store"] = store
            kwargs["lifecycle_coordinator"] = coordinator
            kwargs["worker_id"] = worker_id
        return kwargs

    @staticmethod
    def _node_metadata(node: Node) -> dict:
        return {
            "id": node.id,
            "usage_coefficient": node.usage_coefficient,
            "core_config_id": node.core_config_id or 1,
        }

    async def _shutdown_node(self, node: PasarGuardNode | None, *, remote_stop: bool = True):
        if node is None:
            return

        try:
            await node.set_health(Health.INVALID)
            if remote_stop:
                await node.stop()
        except Exception:
            pass
        finally:
            close = getattr(node, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    self.logger.exception("Failed to close retired node connections")

    async def _cancel_user_syncs(self, node_id: int) -> None:
        current = asyncio.current_task()
        tasks = [task for task in self._user_sync_tasks.get(node_id, ()) if task is not current and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _track_user_sync(self, node_id: int, task: asyncio.Task | None = None) -> asyncio.Task | None:
        if task is None:
            task = asyncio.current_task()
        if task is not None:
            self._user_sync_tasks.setdefault(node_id, set()).add(task)
        return task

    def _untrack_user_sync(self, node_id: int, task: asyncio.Task | None) -> None:
        if task is None:
            return
        tasks = self._user_sync_tasks.get(node_id)
        if tasks is None:
            return
        tasks.discard(task)
        if not tasks:
            self._user_sync_tasks.pop(node_id, None)

    async def update_node(self, node: Node) -> PasarGuardNode:
        await ensure_bridge_memory()

        self._keep_alives[node.id] = node.keep_alive or 0
        signature = self._connection_signature(node)
        metadata = self._node_metadata(node)
        async with self._lock.reader_lock:
            existing = self._nodes.get(node.id)
            existing_signature = self._node_signatures.get(node.id)

        # update_node() runs on every reconnect attempt, including the automated
        # ones the health-check watchdog fires every ~minute. If nothing about the
        # connection actually changed, reuse the live object without interrupting sync.
        if existing is not None and existing_signature == signature:
            existing_extra = await existing.get_extra()
            if existing.name == node.name and existing_extra == metadata:
                return existing

        # A connection change takes precedence over an old user sync: the sync talks to
        # the old address/credentials, and cancelling it keeps a failed bridge fallback
        # from holding this node's lock for minutes. A metadata-only change (name or
        # usage coefficient) keeps the sync and waits for the lock instead, so pending
        # user deltas are not dropped; bulk deliveries release the lock between batches
        # and continue on the replacement object.
        if existing_signature != signature:
            await self._cancel_user_syncs(node.id)

        lock = self._user_sync_locks.setdefault(node.id, asyncio.Lock())
        async with lock:
            # Another update may have completed while this call was waiting.
            async with self._lock.reader_lock:
                existing = self._nodes.get(node.id)
                existing_signature = self._node_signatures.get(node.id)
            if existing is not None and existing_signature == signature:
                existing_extra = await existing.get_extra()
                if existing.name == node.name and existing_extra == metadata:
                    return existing

            creation_error: Exception | None = None
            async with self._lock.writer_lock:
                old_node: PasarGuardNode | None = self._nodes.pop(node.id, None)
                self._node_signatures.pop(node.id, None)
                try:
                    new_node = create_node(**self._create_node_kwargs(node))
                except Exception as exc:
                    creation_error = exc
                else:
                    self._nodes[node.id] = new_node
                    self._node_signatures[node.id] = signature

            if creation_error is not None:
                try:
                    await self._shutdown_node(old_node, remote_stop=False)
                except Exception:
                    self.logger.exception("Failed to shut down old node after creation failure")
                raise creation_error

            # Metadata-only changes require a fresh bridge object, but must not stop a
            # healthy remote backend. The reconnect path will attach the replacement.
            await self._shutdown_node(old_node, remote_stop=existing_signature != signature)

        return new_node

    async def remove_node(self, id: int, *, remote_stop: bool = True) -> None:
        await self._cancel_user_syncs(id)

        # Keep the per-node lock identity stable for the lifetime of the manager so a
        # waiter cannot overlap a later operation through a newly-created lock.
        lock = self._user_sync_locks.setdefault(id, asyncio.Lock())
        async with lock, self._lock.writer_lock:
            old_node: PasarGuardNode | None = self._nodes.pop(id, None)
            self._node_signatures.pop(id, None)
            self._keep_alives.pop(id, None)
            self._user_sync_tasks.pop(id, None)

        # Do cleanup without holding the lock to avoid slow delete operations.
        asyncio.create_task(self._shutdown_node(old_node, remote_stop=remote_stop))

    async def get_node(self, id: int) -> PasarGuardNode | None:
        async with self._lock.reader_lock:
            return self._nodes.get(id, None)

    async def stop_node_if_current(self, node_id: int, node: PasarGuardNode) -> bool:
        """Stop a node only while it is still the manager's current connection."""
        lock = self._user_sync_locks.setdefault(node_id, asyncio.Lock())
        async with lock:
            if await self.get_node(node_id) is not node:
                return False
            await node.stop()
            return True

    async def get_nodes(self) -> dict[int, PasarGuardNode]:
        async with self._lock.reader_lock:
            return self._nodes

    async def get_keep_alive_nodes(self) -> list[tuple[int, PasarGuardNode, int]]:
        """Nodes whose core stops without regular requests, with their keep_alive."""
        async with self._lock.reader_lock:
            return [
                (node_id, node, self._keep_alives[node_id])
                for node_id, node in self._nodes.items()
                if self._keep_alives.get(node_id, 0) > 0
            ]

    async def get_healthy_nodes(self) -> list[tuple[int, PasarGuardNode]]:
        async with self._lock.reader_lock:
            nodes: list[tuple[int, PasarGuardNode]] = [
                (id, node) for id, node in self._nodes.items() if (await node.get_health() == Health.HEALTHY)
            ]
            return nodes

    async def _snapshot_nodes(self) -> list[PasarGuardNode]:
        async with self._lock.reader_lock:
            return list(self._nodes.values())

    async def _snapshot_node_items(self) -> list[tuple[int, PasarGuardNode]]:
        async with self._lock.reader_lock:
            return list(self._nodes.items())

    @staticmethod
    def _chunk_users(users: list[ProtoUser], size: int) -> list[list[ProtoUser]]:
        return [users[start : start + size] for start in range(0, len(users), size)]

    async def _sync_user_batch_to_node(self, node: PasarGuardNode, batch: list[ProtoUser]) -> list[ProtoUser]:
        """Deliver one bounded batch directly; returns the users that failed."""
        users_to_sync = batch
        supports_chunked = True
        supports_chunked_check = getattr(node, "_supports_chunked_sync", None)
        if callable(supports_chunked_check):
            supports_chunked, _ = await supports_chunked_check()

        if supports_chunked:
            users_to_sync = await node.sync_users_chunked(
                batch,
                chunk_size=len(batch),
                flush_pending=False,
            )
            if not users_to_sync:
                return []

        sync_batch_users = getattr(node, "_sync_batch_users", None)
        if callable(sync_batch_users):
            users_to_sync = await sync_batch_users(users_to_sync)

        return list(users_to_sync)

    async def _sync_user_batches(
        self, node_id: int, node: PasarGuardNode, users: list[ProtoUser], *, batch_size: int | None = None
    ) -> None:
        batch_size = max(1, batch_size or nats_settings.node_update_users_batch_size)
        failed_count = 0

        for batch in self._chunk_users(users, batch_size):
            failed_count += len(await self._sync_user_batch_to_node(node, batch))

        if failed_count:
            raise RuntimeError(f"failed to sync {failed_count}/{len(users)} users to node {node_id}")

    async def _sync_users_to_node(self, node_id: int, node: PasarGuardNode | None, users: list[ProtoUser]):
        batch_size = max(1, nats_settings.node_update_users_batch_size)
        lock = self._user_sync_locks.setdefault(node_id, asyncio.Lock())
        failed_count = 0
        task = self._track_user_sync(node_id)

        try:
            # The bridge exposes the fence methods on local nodes too, but the
            # process-local store cannot provide shared fencing/recovery. Keep the
            # direct path unless the complete shared protocol is available.
            current_node = node
            if current_node is None:
                async with lock:
                    current_node = await self.get_node(node_id)
            if current_node is None:
                return
            if self._supports_shared_sync(current_node):
                # Bulk updates use the same durable, fenced delivery as single
                # updates only when the shared-store protocol is available.
                await current_node.update_users(users)
                return

            for batch in self._chunk_users(users, batch_size):
                # Release the lock after every bounded batch so node lifecycle operations
                # can preempt a large sync. Managed calls resolve the current node again
                # after every yield and therefore never continue on a replaced instance.
                async with lock:
                    current_node = node if node is not None else await self.get_node(node_id)
                    if current_node is None:
                        return
                    failed_count += len(await self._sync_user_batch_to_node(current_node, batch))
        finally:
            self._untrack_user_sync(node_id, task)

        if failed_count:
            raise RuntimeError(f"failed to sync {failed_count}/{len(users)} users to node {node_id}")

    async def _run_preemptible_sync(
        self, node_id: int, sync: Coroutine[Any, Any, PasarGuardNode | None]
    ) -> PasarGuardNode | None:
        """Run a user sync in its own tracked task so lifecycle operations can preempt it.

        A connection change or removal of the node cancels only that task, never the
        caller (for example the admin's HTTP request); the caller gets
        ``UserSyncPreemptedError`` instead. Cancelling the caller still cancels the sync.
        """
        task = asyncio.create_task(sync)
        self._track_user_sync(node_id, task)
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and (current is None or not current.cancelling()):
                raise UserSyncPreemptedError(
                    f"user sync to node {node_id} was cancelled by a connection change or removal of the node"
                ) from None
            raise
        finally:
            self._untrack_user_sync(node_id, task)

    async def sync_users_batched(
        self, node_id: int, node: PasarGuardNode, users: list[ProtoUser], *, batch_size: int | None = None
    ) -> PasarGuardNode | None:
        """Apply a large initial user set through bounded delta batches.

        Holds the per-node lock for all batches, so a metadata-only edit waits for the
        whole set; a connection change or removal preempts it like ``sync_full``.
        """
        return await self._run_preemptible_sync(
            node_id, self._sync_users_batched(node_id, node, users, batch_size=batch_size)
        )

    async def _sync_users_batched(
        self, node_id: int, node: PasarGuardNode, users: list[ProtoUser], *, batch_size: int | None
    ) -> PasarGuardNode | None:
        lock = self._user_sync_locks.setdefault(node_id, asyncio.Lock())
        async with lock:
            if await self.get_node(node_id) is not node:
                return None
            await self._sync_user_batches(node_id, node, users, batch_size=batch_size)
        return node

    @staticmethod
    def _supports_shared_sync(node: PasarGuardNode) -> bool:
        # The panel adapter implements a safe process-local fence as well as
        # the NATS-backed one. The upstream bridge's base fence alone is not
        # enough: it lacks the capture/release protocol used below.
        required = (
            "full_sync_fence",
            "capture_queued_work",
            "release_queued_work",
            "retire_queued_work",
        )
        return all(callable(getattr(node, name, None)) for name in required)

    async def sync_full(
        self,
        node_id: int,
        users: list[ProtoUser] | Callable[[], Awaitable[list[ProtoUser]]],
        *,
        flush_pending: bool = False,
        expected: PasarGuardNode | None = None,
        send: Callable[[list[ProtoUser]], Awaitable[object]] | None = None,
    ) -> PasarGuardNode | None:
        """Push a full user snapshot to a node, coordinated with update_node/remove_node.

        With ``expected`` nothing is sent, and None returned, when that is no longer the node's
        connection. ``send`` replaces the full user sync, e.g. by a Start that carries the users.

        ``users`` may be a deferred loader. It is resolved inside the node's
        full-sync fence, so every update queued afterwards stays queued until
        the snapshot has landed. Flushing is non-destructive: the queued
        entries the snapshot covers are recorded first and retired only after
        the RPC succeeded, so a failed read, a failed RPC, or a crash leaves the
        original queue intact.

        Guards against the reconnect/health-check watchdog tearing down the node object
        mid-sync (which previously restarted the sync from scratch and could loop).
        A connection change or removal cancels the sync before taking the per-node lock,
        while unchanged health-check reconnects and metadata-only edits let it finish.

        The sync runs in its own tracked task, so preemption cancels only that task and
        never the caller (in single-process mode the caller is the admin's HTTP request);
        the caller gets ``UserSyncPreemptedError`` instead. Cancelling the caller still
        cancels the sync.
        """
        return await self._run_preemptible_sync(
            node_id, self._sync_full(node_id, users, flush_pending=flush_pending, expected=expected, send=send)
        )

    async def _sync_full(
        self,
        node_id: int,
        users: list[ProtoUser] | Callable[[], Awaitable[list[ProtoUser]]],
        *,
        flush_pending: bool,
        expected: PasarGuardNode | None = None,
        send: Callable[[list[ProtoUser]], Awaitable[object]] | None = None,
    ) -> PasarGuardNode | None:
        lock = self._user_sync_locks.setdefault(node_id, asyncio.Lock())
        async with lock:
            node = await self.get_node(node_id)
            if node is None or (expected is not None and node is not expected):
                return None
            shared = self._supports_shared_sync(node)
            if send is None:
                send = partial(node.sync_users, flush_pending=flush_pending and not shared)

            # Do not call full_sync_fence merely because bridge 0.9.x exposes
            # it: without a shared snapshot store it raises NodeAPIError.
            if not shared:
                if callable(users):
                    users = await users()
                await send(users)
                return node
            async with node.full_sync_fence() as held:
                # Always wait for in-flight deliveries to settle; retire the
                # captured entries only when flushing was requested.
                captured = await node.capture_queued_work()
                if not flush_pending:
                    captured = {} if isinstance(captured, dict) else captured
                try:
                    if callable(users):
                        users = await users()
                    # A fence this worker no longer owns must not send or retire.
                    held.check()
                    await send(users)
                    held.check()
                except BaseException:
                    await node.release_queued_work(captured)
                    raise
                if flush_pending:
                    await node.retire_queued_work(captured)
                else:
                    await node.release_queued_work(captured)
            return node

    async def _update_users(self, users: list[ProtoUser]):
        nodes = await self._snapshot_node_items()
        if not nodes:
            return

        results = await asyncio.gather(
            *(self._sync_users_to_node(node_id, None, users) for node_id, _node in nodes), return_exceptions=True
        )
        for (node_id, _node), result in zip(nodes, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                # A connection change or removal of the node preempted this delivery.
                self.logger.debug("User sync to node %s was cancelled by a node lifecycle change", node_id)
            elif isinstance(result, Exception):
                self.logger.error("Failed to sync users to node %s: %s", node_id, result)

    async def update_users(self, users: list[ProtoUser], *, await_dispatch: bool = False) -> None:
        """Queue a batch, optionally waiting so a producer cannot outrun node dispatch.

        Per-node failures are logged, never raised: a node that misses a batch gets a
        full snapshot when it reconnects.
        """
        self.user_changes += 1
        if await_dispatch:
            await self._update_users(users)
        else:
            asyncio.create_task(self._update_users(users))

    async def update_user(self, user: ProtoUser) -> None:
        self.user_changes += 1
        nodes = await self._snapshot_nodes()
        if not nodes:
            return

        results = await asyncio.gather(*(node.update_user(user) for node in nodes), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                raise result


node_manager: NodeManager = NodeManager()


__all__ = ["UserSyncPreemptedError", "core_users", "node_manager"]
