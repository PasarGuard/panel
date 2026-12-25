"""Host changes that overlap on one worker: the served hosts must end up as the database holds them."""

import asyncio

import pytest
from fastapi import status

from app.core.hosts import HostManager, host_manager
from app.models.admin import AdminDetails, AdminRoleData
from app.models.host import BulkHostSelection, CreateHost
from app.nats.router import router
from app.operation import OperatorType
from app.operation.host import HostOperation
from tests.api import GetTestDB, client
from tests.api.helpers import auth_headers, create_core, delete_core, get_inbounds, unique_name

OWNER = AdminDetails(id=None, username="owner", role=AdminRoleData(id=1, name="owner", is_owner=True))
OPERATION = HostOperation(operator_type=OperatorType.API)


def _create_host(access_token: str, inbound: str, address: str) -> dict:
    response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": unique_name("order_host"),
            "address": [address],
            "port": 443,
            "inbound_tag": inbound,
            "priority": 1,
            "is_disabled": True,
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


async def _bulk_enable(host_ids: list[int]):
    async with GetTestDB() as db:
        await OPERATION.bulk_set_hosts_disabled(db, BulkHostSelection(ids=host_ids), OWNER, is_disabled=False)


async def _change(change: str, host: dict):
    async with GetTestDB() as db:
        if change == "delete":
            await OPERATION.remove_host(db, host["id"], OWNER)
        else:
            edited = CreateHost.model_validate({**host, "address": ["new.example.com"], "is_disabled": False})
            await OPERATION.modify_host(db, host["id"], edited, OWNER)


@pytest.mark.parametrize("nats", [False, True])
@pytest.mark.parametrize("change", ["edit", "delete"])
@pytest.mark.parametrize("pause_at", ["add_hosts", "_prepare_host_entry", "_add_prepared_hosts_local"])
def test_bulk_enable_overtaken_by_a_single_host_change(access_token, monkeypatch, pause_at, change, nats):
    core = create_core(access_token, name=unique_name("order_core"))
    inbound = get_inbounds(access_token)[0]
    changed = _create_host(access_token, inbound, "old.example.com")
    other = _create_host(access_token, inbound, "other.example.com")
    host_ids = [changed["id"], other["id"]]
    published: list[dict] = []

    async def _publish(topic, data):
        published.append(data)

    async def scenario():
        paused, resume = asyncio.Event(), asyncio.Event()
        real = getattr(host_manager, pause_at)

        async def gated(*args, **kwargs):
            if not paused.is_set():
                paused.set()
                await resume.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(host_manager, pause_at, gated)
        bulk = asyncio.create_task(_bulk_enable(host_ids))
        await asyncio.wait_for(paused.wait(), 10)
        single = asyncio.create_task(_change(change, changed))
        # It either finishes first or waits for its turn, with its change committed
        await asyncio.wait({single}, timeout=0.3)
        resume.set()
        await asyncio.wait_for(asyncio.gather(bulk, single), 10)

        # Before the messages come back, which would repair a wrong order here
        own = dict(host_manager._hosts)
        other_worker = HostManager()
        for message in published:
            # Every worker gets the messages in the order of the server, the sender too
            await other_worker._handle_host_message(message)
            await host_manager._handle_host_message(message)
        return own, other_worker._hosts

    # A lock that was waited for belongs to its event loop
    monkeypatch.setattr(host_manager, "_write_lock", asyncio.Lock(), raising=False)
    monkeypatch.setattr(router, "publish", _publish)
    if nats:
        monkeypatch.setattr(host_manager, "_add_hosts_impl", host_manager._add_hosts_nats)
        monkeypatch.setattr(host_manager, "_remove_host_impl", host_manager._remove_host_nats)
    try:
        own, other_hosts = asyncio.run(scenario())
        for hosts in (own, host_manager._hosts, other_hosts) if nats else (own,):
            served = {host_id: hosts[host_id].address for host_id in host_ids if host_id in hosts}
            expected = {other["id"]: ["other.example.com"]}
            if change == "edit":
                expected[changed["id"]] = ["new.example.com"]
            assert served == expected
    finally:
        monkeypatch.undo()
        for host_id in host_ids:
            client.delete(f"/api/host/{host_id}", headers=auth_headers(access_token))
        delete_core(access_token, core["id"])
