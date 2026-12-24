import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.models.stats import NodeRealtimeStats
from app.routers import node
from app.utils.pending_reads import PendingReads


async def test_node_samples_share_only_pending_reads(monkeypatch):
    read = AsyncMock(side_effect=lambda node_id: object())

    async def delayed(node_id):
        await asyncio.sleep(0)
        return await read(node_id)

    operator = node.node_operator
    monkeypatch.setattr(operator, "_get_node_stats_impl", delayed)
    samples = await asyncio.gather(*(operator.get_node_system_stats(i) for i in [1, 1, 2, 1]))
    assert samples[0] is samples[1] is samples[3]
    assert samples[2] is not samples[0]
    assert read.await_count == 2
    assert await operator.get_node_system_stats(1) is not samples[0]
    assert read.await_count == 3


@pytest.mark.parametrize("cancel_owner", [True, False])
async def test_pending_reads_survive_one_disconnect(cancel_owner):
    reads = PendingReads[int]()
    release = asyncio.Event()

    async def first():
        await release.wait()
        return 1

    second = AsyncMock(return_value=2)
    owner = asyncio.create_task(reads.run(7, first))
    follower = asyncio.create_task(reads.run(7, second))
    await asyncio.sleep(0)
    cancelled, survivor = (owner, follower) if cancel_owner else (follower, owner)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    release.set()
    assert await survivor == (2 if cancel_owner else 1)
    assert not reads._pending


async def test_failed_read_is_retried_on_next_request():
    reads = PendingReads[int]()
    read = AsyncMock(side_effect=[RuntimeError("offline"), 3])
    with pytest.raises(RuntimeError, match="offline"):
        await reads.run(7, read)
    assert await reads.run(7, read) == 3


async def test_live_stream_stops_on_permission_loss(monkeypatch):
    auth = AsyncMock(side_effect=[None, HTTPException(status_code=403)])
    monkeypatch.setattr(node, "require_permission_for_request", auth)
    sample = NodeRealtimeStats(
        mem_total=8,
        mem_used=4,
        cpu_cores=2,
        cpu_usage=1,
        incoming_bandwidth_speed=2,
        outgoing_bandwidth_speed=3,
        uptime=99,
    )
    monkeypatch.setattr(node.node_operator, "get_node_system_stats", AsyncMock(return_value=sample))
    monkeypatch.setattr(node, "_next_sample", AsyncMock(return_value=sample))
    response = await node.stream_node_stats(1, object(), token="test")
    assert [item async for item in response.body_iterator] == [sample.model_dump_json()]
    assert auth.await_count == 2
    assert auth.await_args.args[-2:] == ("nodes", "stats")
    assert not node._live_samples._pending


async def test_stream_requires_permission_before_sampling(monkeypatch):
    monkeypatch.setattr(node, "require_permission_for_request", AsyncMock(side_effect=HTTPException(status_code=403)))
    read = AsyncMock()
    monkeypatch.setattr(node.node_operator, "get_node_system_stats", read)
    with pytest.raises(HTTPException) as exc:
        await node.stream_node_stats(1, object(), token="test")
    assert exc.value.status_code == 403
    read.assert_not_awaited()
