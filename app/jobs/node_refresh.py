"""Bring cores that this panel only attached to up to date with the database.

Several workers share their nodes, so a worker that finds a core running attaches to it instead of sending a Start.
Nothing then notices what the core missed: a config that was saved without a restart, or a user update that was lost
when the panel stopped or NATS was away. The job leader catches up on that, one time for each reason to.
"""

import asyncio
import os
import time

import psutil
from PasarGuardNodeBridge import Health, PasarGuardNode

from app.db import GetDB
from app.db.crud.node import get_node_by_id
from app.db.models import Node, NodeStatus
from app.nats import needs_shared_bridge_memory
from app.nats.leader import is_job_leader, needs_job_leader
from app.node import UserSyncPreemptedError, node_manager
from app.operation.node import NodeOperation
from app.utils.logger import get_logger

logger = get_logger("node-refresh")

# Every refresh reads all users, so a few nodes at a time.
CONCURRENCY = 2
# The workers of a panel start right after the process that runs them. One that starts later replaces another worker,
# and must not apply configs that an admin saved without a restart.
PANEL_START_SECONDS = 120.0
# Every worker notes what is due, only the leader does it. The others forget it after this time, as done by the leader.
HANDOVER_SECONDS = 300.0
# At most one refresh in this time for a node, or a NATS connection, that comes and goes.
RECOVERY_INTERVAL = 300.0
REQUEST_INTERVAL = 60.0
RETRY_SECONDS = 60.0
MAX_RETRY_SECONDS = 900.0


def _starts_with_panel() -> bool:
    try:
        return time.time() - psutil.Process(os.getppid()).create_time() < PANEL_START_SECONDS
    except psutil.Error:
        return False


def _is_leader() -> bool:
    return not needs_job_leader() or is_job_leader()


class NodeRefresh:
    def __init__(self) -> None:
        self._startup_pending = _starts_with_panel()
        # Node id to whether its config is due too, or only its users.
        self._due: dict[int, bool] = {}
        self._due_since: dict[int, float] = {}
        self._users_requested = False
        self._down: set[int] = set()
        self._done_at: dict[int, float] = {}
        self._not_before: dict[int, float] = {}
        self._retry_delay: dict[int, float] = {}
        self._task: asyncio.Task | None = None

    def request_users(self) -> None:
        """User updates may have been lost on their way to every node."""
        self._users_requested = True

    def schedule(self, db_nodes: list[Node]) -> None:
        """Called by every health check run with the active nodes; starts the due refreshes in the background."""
        now = time.monotonic()
        node_ids = {db_node.id for db_node in db_nodes}
        for tracked in (self._due, self._due_since, self._done_at, self._not_before, self._retry_delay):
            for node_id in tracked.keys() - node_ids:
                tracked.pop(node_id)
        self._note_reasons(db_nodes, node_ids, now)

        if not _is_leader():
            for node_id in [i for i in self._due if now - self._due_since.get(i, now) > HANDOVER_SECONDS]:
                self._due.pop(node_id)
            return
        # The time for a successor starts when this worker stops being the leader.
        self._due_since = dict.fromkeys(self._due, now)

        ready = self._ready(now, db_nodes)
        if ready and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._run(ready), name="node_refresh")

    def _note_reasons(self, db_nodes: list[Node], node_ids: set[int], now: float) -> None:
        recovered = {node.id for node in db_nodes if node.status == NodeStatus.connected} & self._down
        self._down = (self._down & node_ids) - recovered
        self._down |= {node.id for node in db_nodes if node.status == NodeStatus.error}

        if self._users_requested:
            self._users_requested = False
            for node_id in node_ids - self._due.keys():
                self._note(node_id, False, now, REQUEST_INTERVAL)
        # A single worker sends a Start to every node itself, at startup and after an outage.
        if needs_shared_bridge_memory():
            for node_id in recovered:
                self._note(node_id, True, now, RECOVERY_INTERVAL)
            if self._startup_pending:
                for node_id in node_ids:
                    self._note(node_id, True, now, 0.0)
        self._startup_pending = False

    def _note(self, node_id: int, with_config: bool, now: float, interval: float) -> None:
        self._due[node_id] = with_config
        self._due_since[node_id] = now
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
        # The leadership can end while this node waits for its turn.
        with_config = self._due.pop(node_id, None) if _is_leader() else None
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
        except UserSyncPreemptedError as exc:
            logger.debug("%s", exc)
            done = False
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
        self._due_since[node_id] = time.monotonic()

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None


node_refresh = NodeRefresh()
