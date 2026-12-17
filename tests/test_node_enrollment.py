import json
from pathlib import Path

import pytest

CASES = json.loads(Path(__file__).with_name("node-connections.json").read_text())


@pytest.mark.parametrize(("address", "protocol", "maintenance", "value"), CASES)
def test_connection_string(address, protocol, maintenance, value):
    from app.models.node_enrollment import decode_connection

    data = decode_connection(value)
    assert data.address == address
    assert data.port == 62050
    assert data.api_port == maintenance
    assert data.connection_type == protocol
    assert data.api_key == "00010203-0405-0607-0809-0a0b0c0d0e0f"
    assert data.certificate_sha256 == bytes(range(16, 48)).hex()


def test_malformed_connection_strings():
    from app.models.node_enrollment import decode_connection

    value = CASES[0][-1]
    for bad in [
        value[:-1],
        value + "=",
        value + "?",
        value.replace("://A", "://8"),
        value.replace("pasarguard", "pg"),
        "pasarguard://",
    ]:
        with pytest.raises(ValueError):
            decode_connection(bad)


def test_command_uses_verified_https_and_keeps_secret_off_argv():
    from app.models.node_enrollment import Invitation
    from app.operation.node_enrollment import install_command

    settings = Invitation(name="eu", core_config_id=1, address="2001:db8::1", panel_url="https://example.org")
    cmd = install_command(settings, "abc", "joinsecret", "progresssecret")
    assert "--self-signed" in cmd and "IP:2001:db8::1" in cmd
    assert "sha256sum" in cmd and "joinsecret" not in cmd.splitlines()[0]
    assert "https://example.org/api/node-enrollments/abc" in cmd
    for url in [
        "http://panel",
        "https://example.com/\nmalicious",
        "https://admin:x@example.org",
        "https://example.org/?cmd=x",
    ]:
        with pytest.raises(ValueError):
            Invitation(name="test", core_config_id=1, address="example.org", panel_url=url)


@pytest.mark.asyncio
async def test_consume_once_and_reconcile_manual_retry(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db.crud.node import bulk_update_node_status
    from app.db.models import Base, CoreConfig, Node, NodeStatus
    from app.models.admin import AdminDetails
    from app.models.node_enrollment import Invitation
    from app.operation import OperatorType
    from app.operation.node_enrollment import EnrollmentOperation
    from config import auth_settings

    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "join.db"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    admin = AdminDetails(username="owner")
    monkeypatch.setattr(auth_settings, "sudoers", {"owner": "test"})
    op = EnrollmentOperation(operator_type=OperatorType.API)
    activated = AsyncMock()
    monkeypatch.setattr(op, "activate_created_node", activated)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(CoreConfig(name="base", config={}))
        await db.commit()
        req = Invitation(name="eu", core_config_id=1, address=CASES[0][0], panel_url="https://panel.example.org")
        invite = await op.issue(db, req, admin)
        join, status = invite.command.splitlines()[2:4]
        with pytest.raises(HTTPException):
            await op.complete(db, invite.id, CASES[0][-1], token=status)
        await db.rollback()
        await op.progress(db, invite.id, status, 3)
        await op.progress(db, invite.id, status, 1)
        assert (await op.state(db, invite.id, admin)).stage == 3
        with pytest.raises(HTTPException):
            await op.complete(db, invite.id, CASES[1][-1], token=join)
        await db.rollback()
        node_id = await op.complete(db, invite.id, CASES[0][-1], token=join)
        assert await op.complete(db, invite.id, CASES[0][-1], token=join) == node_id
        assert await op.complete(db, invite.id, CASES[0][-1], admin=admin) == node_id
        assert (await db.scalars(select(Node.id))).all() == [node_id]
        for status in (NodeStatus.error, NodeStatus.connected):
            await bulk_update_node_status(
                db, [{"node_id": node_id, "status": status, "message": "", "xray_version": "", "node_version": ""}]
            )
            assert await db.scalar(select(Node.verify_maintenance)) == (status == NodeStatus.error)
        activated.assert_awaited_once()
        with pytest.raises(HTTPException):
            await op.complete(db, invite.id, CASES[0][-1][:-1] + "A", token=join)
    await engine.dispose()


def test_registration_routes_are_mounted():
    from fastapi import FastAPI

    from app.routers import api_router

    app = FastAPI()
    app.include_router(api_router)
    paths = app.openapi()["paths"]
    assert "/api/node-enrollments/{invitation_id}/complete" in paths
    assert "/api/node-enrollments/{invitation_id}/progress" in paths
    assert "/api/node-enrollments/import" in paths
    assert "/api/node-enrollments/pin/{node_id}" in paths


def test_legacy_pin_rejects_bundles():
    import certifi

    from app.operation.node_enrollment import legacy_fingerprint

    with pytest.raises(ValueError):
        legacy_fingerprint(certifi.contents())


@pytest.mark.asyncio
async def test_installer_http_and_paste_after_dialog_reopen(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db import get_db
    from app.db.models import Base, CoreConfig
    from app.models.admin import AdminDetails, AdminRoleData
    from app.routers.authentication import get_current
    from app.routers.node_enrollment import operator, router
    from config import auth_settings

    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "join-http.db"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session = async_sessionmaker(engine, expire_on_commit=False)
    async with session() as db:
        db.add(CoreConfig(name="base", config={}))
        await db.commit()

    async def get_test_db():
        async with session() as db:
            yield db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = get_test_db
    monkeypatch.setattr(auth_settings, "sudoers", {"owner": "test"})
    activated = AsyncMock()
    monkeypatch.setattr(operator, "activate_created_node", activated)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://panel.test") as client:
        path = "/api/node-enrollments"
        settings = {"name": "east", "core_config_id": 1, "address": CASES[0][0], "panel_url": "https://panel.test"}
        assert (await client.post(path, json=settings)).status_code == 401
        admin = AdminDetails(username="owner", role=AdminRoleData(id=1, name="owners", is_owner=True))
        app.dependency_overrides[get_current] = lambda: admin
        invite = (await client.post(path, json=settings)).json()
        endpoint = path + "/" + invite["id"]
        token, progress = invite["command"].splitlines()[2:4]
        assert (
            await client.post(endpoint + "/progress", content="3", headers={"Authorization": "Bearer " + token})
        ).status_code == 403
        assert (
            await client.post(endpoint + "/progress", content="2", headers={"Authorization": "Bearer " + progress})
        ).status_code == 204
        assert (await client.get(endpoint)).json()["stage"] == 2
        assert (await client.delete(endpoint)).status_code == 204
        assert (
            await client.post(
                endpoint + "/complete", content=CASES[0][-1], headers={"Authorization": "Bearer " + token}
            )
        ).status_code == 403
        invite = (await client.post(path, json=settings)).json()
        endpoint = path + "/" + invite["id"]
        async with session() as db:
            from app.db.models import NodeEnrollment

            row = await db.get(NodeEnrollment, invite["id"])
            row.expires = 1
            await db.commit()
        assert (
            await client.post(
                endpoint + "/complete",
                content=CASES[0][-1],
                headers={"Authorization": "Bearer " + invite["command"].splitlines()[2]},
            )
        ).status_code == 403
        manual = {"name": "east", "core_config_id": 1, "connection": CASES[0][-1]}
        pasted = await client.post(path + "/import", json=manual)
        assert pasted.status_code == 200, pasted.text
        assert (await client.get(endpoint)).json()["node_id"] == pasted.json()["node_id"]
        assert (await client.post(path + "/import", json=manual)).json()["node_id"] == pasted.json()["node_id"]
        activated.assert_awaited_once()
        settings.update(name="west", address=CASES[1][0], connection_type="rest")
        invite = (await client.post(path, json=settings)).json()
        endpoint = path + "/" + invite["id"]
        headers = {"Authorization": "Bearer " + invite["command"].splitlines()[2]}
        for _ in range(2):
            response = await client.post(endpoint + "/complete", content=CASES[1][-1] + "\n", headers=headers)
            assert response.text == "registered"
        assert activated.await_count == 2
    await engine.dispose()


@pytest.mark.asyncio
async def test_migration_verifies_saved_leaf_and_preserves_service_port(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app import notification
    from app.db.crud.node import create_node
    from app.db.models import Base, CoreConfig, Node
    from app.models.admin import AdminDetails
    from app.models.node import NodeCreate
    from app.operation import OperatorType, node_enrollment as enrollment

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "node.example.org")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(7)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("node.example.org")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "pin.db"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    op = enrollment.EnrollmentOperation(OperatorType.API)
    admin = AdminDetails(username="owner")
    probe = AsyncMock()
    probe.check_connectivity.return_value = False
    monkeypatch.setattr(enrollment, "create_probe", lambda *a, **kw: probe)
    monkeypatch.setattr(op, "_update_node_impl", AsyncMock())
    monkeypatch.setattr(op, "_connect_single_node_background", AsyncMock())
    monkeypatch.setattr(notification, "modify_node", AsyncMock())
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(CoreConfig(name="base", config={}))
        await db.commit()
        data = NodeCreate(
            name="existing",
            address="node.example.org",
            api_port=65533,
            api_key="00010203-0405-0607-0809-0a0b0c0d0e0f",
            server_ca=pem,
            core_config_id=1,
            connection_type="rest",
            keep_alive=60,
        )
        node = await create_node(db, data)
        node_id = node.id
        with pytest.raises(HTTPException):
            await op.pin_legacy(db, node_id, admin)
        assert (await db.get(Node, node_id)).server_ca == pem.strip()
        probe.check_connectivity.return_value = True
        await op.pin_legacy(db, node_id, admin)
        assert node.api_port == 65533
        assert node.server_ca == ""
        assert node.certificate_sha256 == cert.fingerprint(hashes.SHA256()).hex()
        assert probe.aclose.await_count == 2
    await engine.dispose()


@pytest.mark.asyncio
async def test_initial_maintenance_check_warns_without_blocking(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from PasarGuardNodeBridge import Health

    from app.db.models import CoreType, NodeStatus
    from app.operation import node as operation

    bridge = AsyncMock()
    bridge.get_health.return_value = Health.HEALTHY
    bridge.get_versions.return_value = ("v1", "v2")
    bridge.check_connectivity.return_value = False
    monkeypatch.setattr(operation.node_manager, "get_node", AsyncMock(return_value=bridge))
    node = SimpleNamespace(id=987, name="new", status=NodeStatus.connecting, api_port=62051, verify_maintenance=True)
    started = AsyncMock(return_value=SimpleNamespace(node_version="v1", core_version="v2"))
    monkeypatch.setattr(operation.NodeOperation, "_start_or_attach_node", started)
    result = await operation.NodeOperation.connect_node(node, SimpleNamespace(type=CoreType.xray), [])
    # Cached health must not skip the first check, and a failed check must not block the node.
    bridge.check_connectivity.assert_awaited_once()
    started.assert_awaited_once()
    assert result["status"] == NodeStatus.connected
    assert result["message"] == operation.MAINTENANCE_WARNING
