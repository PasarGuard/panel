"""Bring cores that this panel only attached to up to date with the database.

Several workers share their nodes, so a worker that finds a core running attaches to it instead of sending a Start.
Nothing then notices what the core missed: a config that was saved without a restart, or a user update that was lost
when the panel stopped or NATS was away. The job leader catches up on that, one time for each reason to.
"""

import asyncio
import time

from PasarGuardNodeBridge import Health, PasarGuardNode

from app.db import GetDB
from app.db.crud.node import get_node_by_id
from app.db.models import Node, NodeStatus
from app.nats import needs_shared_bridge_memory
from app.node import node_manager
from app.operation.node import NodeOperation
from app.utils.logger import get_logger

logger = get_logger("node-refresh")

# Every refresh reads all users, so a few nodes at a time.
CONCURRENCY = 2
# Only the panel's start counts as one: a worker that takes over the leadership much later must not apply configs that
# an admin saved without a restart.
STARTUP_WINDOW = 300.0
# An outage of NATS takes the leadership away too; a request waits this long for the next leader.
REQUEST_WINDOW = 300.0
# At most one refresh in this time for a node, or a NATS connection, that comes and goes.
RECOVERY_INTERVAL = 300.0
REQUEST_INTERVAL = 60.0
RETRY_SECONDS = 60.0
MAX_RETRY_SECONDS = 900.0


class NodeRefresh:
    def __init__(self) -> None:
        self._process_started = time.monotonic()
        self._startup_pending = True
        # Node id to whether its config is due too, or only its users.
        self._due: dict[int, bool] = {}
        self._users_requested_at: float | None = None
        self._down: set[int] = set()
        self._done_at: dict[int, float] = {}
        self._not_before: dict[int, float] = {}
        self._retry_delay: dict[int, float] = {}
        self._task: asyncio.Task | None = None

    def request_users(self) -> None:
        """User updates may have been lost on their way to every node."""
        self._users_requested_at = time.monotonic()

    def schedule(self, db_nodes: list[Node], *, leader: bool) -> None:
        """Called by every health check run with the active nodes; starts the due refreshes in the background."""
        now = time.monotonic()
        if now - self._process_started > STARTUP_WINDOW:
            self._startup_pending = False
        if self._users_requested_at is not None and now - self._users_requested_at > REQUEST_WINDOW:
            self._users_requested_at = None

        # Every worker sees which nodes were down, so that a new leader knows it as well.
        recovered = {node.id for node in db_nodes if node.status == NodeStatus.connected} & self._down
        self._down -= recovered
        self._down |= {node.id for node in db_nodes if node.status == NodeStatus.error}
        if not leader:
            self._due.clear()
            return

        node_ids = {db_node.id for db_node in db_nodes}
        for tracked in (self._due, self._done_at, self._not_before, self._retry_delay):
            for node_id in tracked.keys() - node_ids:
                tracked.pop(node_id)
        self._down &= node_ids

        if self._users_requested_at is not None:
            self._users_requested_at = None
            for node_id in node_ids - self._due.keys():
                self._due[node_id] = False
                self._wait_after_last(node_id, REQUEST_INTERVAL)
        # A single worker sends a Start to every node itself, at startup and after an outage.
        if needs_shared_bridge_memory():
            if self._startup_pending:
                self._startup_pending = False
                self._due.update(dict.fromkeys(node_ids, True))
            for node_id in recovered:
                self._due[node_id] = True
                self._wait_after_last(node_id, RECOVERY_INTERVAL)

        ready = self._ready(now, db_nodes)
        if ready and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._run(ready), name="node_refresh")

    def _wait_after_last(self, node_id: int, interval: float) -> None:
        if (done_at := self._done_at.get(node_id)) is not None:
            self._not_before[node_id] = max(self._not_before.get(node_id, 0.0), done_at + interval)

    def _ready(self, now: float, db_nodes: list[Node]) -> list[int]:
        return [
            db_node.id
            for db_node in db_nodes
            if db_node.status == NodeStatus.connected
            and db_node.id in self._due
            and now >= self._not_before.get(db_node.id, 0.0)
        ]

    async def _run(self, node_ids: list[int]) -> None:
        slots = asyncio.Semaphore(CONCURRENCY)

        async def refresh(node_id: int) -> None:
            async with slots:
                await self._refresh(node_id)

        await asyncio.gather(*(refresh(node_id) for node_id in node_ids))

    async def _refresh(self, node_id: int) -> None:
        with_config = self._due.pop(node_id, None)
        if with_config is None:
            return
        try:
            async with GetDB() as db:
                db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
            node: PasarGuardNode | None = await node_manager.get_node(node_id)
            done = (
                db_node is not None
                and db_node.status == NodeStatus.connected
                and node is not None
                and await node.get_health() is Health.HEALTHY
                and await NodeOperation.refresh_running_core(db_node, node, with_config=with_config)
            )
        except Exception as exc:
            logger.warning("Could not bring node %s up to date, trying again later: %s", node_id, exc)
            done = False
        if done:
            self._retry_delay.pop(node_id, None)
            self._not_before.pop(node_id, None)
            self._done_at[node_id] = time.monotonic()
            logger.debug("Node %s has the current %s", node_id, "config and users" if with_config else "users")
            return
        delay = min(2 * self._retry_delay.get(node_id, RETRY_SECONDS / 2), MAX_RETRY_SECONDS)
        self._retry_delay[node_id] = delay
        self._not_before[node_id] = time.monotonic() + delay
        self._due[node_id] = with_config or self._due.get(node_id, False)

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None


node_refresh = NodeRefresh()
