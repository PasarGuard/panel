from app.models.subscription import TLSConfig
from app.subscription.xray import XrayConfiguration
from tests.api import client
from tests.api.helpers import auth_headers, create_core, delete_core, get_inbounds, unique_name


def test_host_preserves_multiple_tls_pins(access_token):
    headers = auth_headers(access_token)
    core = create_core(access_token)
    host_id = None
    pins = ",".join(("a1" * 32, "b2" * 32))
    try:
        response = client.post(
            "/api/host",
            headers=headers,
            json={
                "remark": unique_name("multi_pin_host"),
                "address": ["127.0.0.1"],
                "priority": 1,
                "inbound_tag": get_inbounds(access_token)[0],
                "pinned_peer_cert_sha256": pins,
            },
        )
        assert response.status_code == 201, response.text
        host_id = response.json()["id"]
        hosts = client.get("/api/hosts", headers=headers)
        assert hosts.status_code == 200, hosts.text
        host = next(host for host in hosts.json() if host["id"] == host_id)
        assert host["pinned_peer_cert_sha256"] == pins
        tls = TLSConfig(pinned_peer_cert_sha256=host["pinned_peer_cert_sha256"])
        assert XrayConfiguration()._apply_tls(tls, "tls")["pinnedPeerCertSha256"] == pins
    finally:
        if host_id is not None:
            client.delete(f"/api/host/{host_id}", headers=headers)
        delete_core(access_token, core["id"])
