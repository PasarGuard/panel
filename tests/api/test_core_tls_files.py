"""Core create and edit through the API read only real certificate and key files."""

from fastapi import status

from tests.api import client
from tests.api.helpers import auth_headers, delete_core, unique_name
from tests.test_xray_tls_fallback import _config, _parent_inbound, _write_self_signed


def _payload(cert_path: str, key_path: str) -> dict:
    return {
        "config": _config([_parent_inbound([{"certificateFile": cert_path, "keyFile": key_path}], [])]),
        "name": unique_name("tls_core"),
        "type": "xray",
        "exclude_inbound_tags": [],
        "fallbacks_inbound_tags": [],
    }


def test_only_a_real_key_file_can_be_saved(access_token, tmp_path):
    cert_path, key_path = _write_self_signed(tmp_path)
    secret = tmp_path / "panel.env"
    secret.write_text("SQLALCHEMY_DATABASE_URL=postgresql://user:hunter2@db/pasarguard\n")
    headers = auth_headers(access_token)

    refused = client.post("/api/core", headers=headers, json=_payload(cert_path, str(secret)))
    created = client.post("/api/core", headers=headers, json=_payload(cert_path, key_path))
    assert created.status_code == status.HTTP_201_CREATED, created.text
    core_id = created.json()["id"]
    params = {"restart_nodes": False}
    renamed = client.put(f"/api/core/{core_id}", headers=headers, params=params, json=_payload(cert_path, key_path))
    edited = client.put(f"/api/core/{core_id}", headers=headers, params=params, json=_payload(cert_path, str(secret)))

    assert renamed.status_code == status.HTTP_200_OK, renamed.text
    for response in (refused, edited):
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not an unencrypted PEM private key" in response.text
        assert "hunter2" not in response.text
    delete_core(access_token, core_id)
