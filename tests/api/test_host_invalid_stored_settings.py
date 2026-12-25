"""A host row that no longer validates (#975) is not served, and neither the panel nor the other hosts suffer."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from app.core.hosts import HostManager, host_manager
from app.db.models import ProxyHost
from app.models.host import BaseHost, HostResponse
from tests.api import GetTestDB, client
from tests.api.helpers import auth_headers, create_core, delete_core, get_inbounds, unique_name

# "rand" is not a noise type, the API refuses it; another version or a manual edit can still have stored it
INVALID = {
    "tcp": None,
    "udp": [{"type": "noise", "settings": {"noise": [{"type": "rand", "packet": "secret-value"}]}}],
    "quic_params": None,
}


@pytest.fixture
def hosts(access_token, monkeypatch):
    """A healthy host and one with invalid stored settings."""
    monkeypatch.setattr("app.core.hosts.GetDB", GetTestDB)
    headers = auth_headers(access_token)
    core = create_core(access_token)
    inbound = get_inbounds(access_token)[0]
    ids = []
    for name in ("good", "bad"):
        body = {"remark": unique_name(name), "address": [f"{name}.example.com"], "inbound_tag": inbound, "priority": 1}
        response = client.post("/api/host", headers=headers, json=body)
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])

    async def corrupt():
        async with GetTestDB() as db:
            await db.execute(update(ProxyHost).where(ProxyHost.id == ids[1]).values(final_mask_settings=INVALID))
            await db.commit()

    asyncio.run(corrupt())
    yield ids
    for host_id in ids:
        client.delete(f"/api/host/{host_id}", headers=headers)
    delete_core(access_token, core["id"])


@pytest.mark.parametrize("path", ["startup", "reconnect"])
def test_panel_loads_the_other_hosts(hosts, path):
    async def load():
        manager = HostManager()
        manager._nats_enabled = False
        manager._add_hosts_impl = manager._add_hosts_local
        if path == "startup":
            async with GetTestDB() as db:
                await manager.setup(db)
        else:
            await manager.resync_from_db()
        return manager._hosts

    good, bad = hosts
    served = asyncio.run(load())
    assert good in served
    assert bad not in served


def test_admin_sees_the_invalid_host_and_saving_repairs_it(access_token, hosts):
    headers = auth_headers(access_token)
    good, bad = hosts

    listed = {host["id"]: host for host in client.get("/api/hosts", headers=headers).json()}
    assert listed[good]["invalid_settings"] == []
    assert listed[bad]["invalid_settings"] == ["final_mask_settings"]
    assert listed[bad]["address"] == ["bad.example.com"]
    assert client.get(f"/api/host/{bad}", headers=headers).json() == listed[bad]

    response = client.put("/api/hosts/priorities", headers=headers, json=[{"id": good, "priority": 5}])
    assert response.is_success, response.text
    assert bad not in host_manager._hosts

    response = client.put(f"/api/host/{bad}", headers=headers, json=listed[bad])
    assert response.status_code == 200, response.text
    assert client.get(f"/api/host/{bad}", headers=headers).json()["invalid_settings"] == []
    assert bad in host_manager._hosts


@pytest.mark.parametrize("bulk", [False, True])
def test_invalid_host_can_be_deleted(access_token, hosts, bulk):
    headers = auth_headers(access_token)
    good, bad = hosts
    if bulk:
        response = client.post("/api/hosts/bulk/delete", headers=headers, json={"ids": [bad]})
    else:
        response = client.delete(f"/api/host/{bad}", headers=headers)
    assert response.is_success, response.text
    assert [host["id"] for host in client.get("/api/hosts", headers=headers).json() if host["id"] in hosts] == [good]


def test_disabling_keeps_the_invalid_stored_settings(access_token, hosts):
    headers = auth_headers(access_token)
    _, bad = hosts

    async def stored():
        async with GetTestDB() as db:
            row = (await db.execute(select(ProxyHost).where(ProxyHost.id == bad))).scalar_one()
            return row.is_disabled, row.final_mask_settings

    for action, disabled in (("disable", True), ("enable", False)):
        response = client.post(f"/api/hosts/bulk/{action}", headers=headers, json={"ids": [bad]})
        assert response.is_success, response.text
        assert asyncio.run(stored()) == (disabled, INVALID)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("wireguard_overrides", {"allowed_ips": "10.0.0.0/8"}),
        ("priority", "broken"),
        ("remark", None),
        ("transport_settings", "text"),
        ("alpn", ["h9"]),
    ],
)
def test_any_invalid_field_is_named_and_the_rest_is_kept(field, value):
    valid = BaseHost(remark="host", priority=3, address={"a.example.com"}, port=443).model_dump()
    host = HostResponse.from_stored(SimpleNamespace(**{**valid, field: value}))

    assert host.invalid_settings == [field]
    assert host.address == {"a.example.com"}
    assert host.port == 443


def test_invalid_download_host_does_not_put_its_values_in_the_log(hosts, monkeypatch):
    _, bad = hosts
    messages = []
    manager = HostManager()
    monkeypatch.setattr(manager, "_logger", SimpleNamespace(warning=messages.append, error=messages.append))
    parent = BaseHost(
        id=0,
        remark="parent",
        priority=1,
        address={"p.example.com"},
        transport_settings={"xhttp_settings": {"download_settings": bad}},
    )

    async def prepare():
        async with GetTestDB() as db:
            row = (await db.execute(select(ProxyHost).where(ProxyHost.id == bad))).scalar_one()
            parent.inbound_tag = row.inbound_tag
            await manager._prepare_host_entry(db, parent, [row.inbound_tag])

    asyncio.run(prepare())
    assert "final_mask_settings" in messages[0]
    assert "secret-value" not in " ".join(messages)
