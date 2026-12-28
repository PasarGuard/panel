import base64
import datetime as dt
import hashlib
import json
from urllib.parse import urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.core.xray import XRayConfig
from app.models.subscription import SubscriptionInboundData, TCPTransportConfig, TLSConfig
from app.subscription.links import StandardLinks
from app.subscription.share_links import parse_share_link
from app.subscription.singbox import SingBoxConfiguration
from app.subscription.wireguard import WireGuardConfiguration
from app.subscription.xray import XrayConfiguration
from app.utils.crypto import certificate_key_pin, public_key_pins

UUID = "8c1ab8a9-60a5-4f0f-a7ca-0a3f3a1b7a51"
SETTINGS = {
    "vless": {"id": UUID},
    "vmess": {"id": UUID},
    "trojan": {"password": "p"},
    "shadowsocks": {"password": "p", "method": "aes-256-gcm"},
    "hysteria": {"auth": "p"},
    "wireguard": {"private_key": "a" * 43 + "=", "peer_ips": ["10.0.0.2/32"]},
}
TEMPLATE = {
    "dns": {
        "servers": [
            {"type": "udp", "tag": "dns-remote", "server": "1.1.1.2", "detour": "proxy"},
            {"type": "local", "tag": "dns-local"},
        ]
    },
    "outbounds": [{"type": "selector", "tag": "proxy", "outbounds": None}, {"type": "direct", "tag": "direct"}],
    "route": {"final": "proxy"},
}


def _inbound(protocol="vless", **options):
    data = {
        "remark": "r",
        "inbound_tag": "in",
        "protocol": protocol,
        "address": "",
        "port": 443,
        "network": "tcp",
        "tls_config": TLSConfig(tls="tls", sni="vpn.example.com"),
        "transport_config": TCPTransportConfig(),
        "priority": 0,
        "wireguard_public_key": "b" * 43 + "=",
        "wireguard_allowed_ips": ["0.0.0.0/0"],
    }
    return SubscriptionInboundData(**{**data, **options})


def _sing_box(address, template=TEMPLATE, protocol="vless", **options):
    conf = SingBoxConfiguration(json.dumps(template))
    conf.add("r", address, _inbound(protocol, **options), SETTINGS[protocol])
    return json.loads(conf.render())


@pytest.fixture(scope="module")
def certificate():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "vpn.example.com")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("vpn.example.com")]), False)
        .sign(key, hashes.SHA256())
    )
    der, info = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    return {
        "pem": cert.public_bytes(serialization.Encoding.PEM).decode(),
        "hash": hashlib.sha256(cert.public_bytes(der)).hexdigest(),
        "key": base64.b64encode(hashlib.sha256(key.public_key().public_bytes(der, info)).digest()).decode(),
    }


@pytest.mark.parametrize("protocol", [name for name in SETTINGS if name != "vmess"])
@pytest.mark.parametrize("address", ["2001:db8::1", "[2001:db8::1]"])
def test_links_put_ipv6_in_brackets(protocol, address):
    links = StandardLinks()
    links.add("r", address, _inbound(protocol), SETTINGS[protocol])
    url = urlsplit(links.render())
    assert (url.hostname, url.port) == ("2001:db8::1", 443)
    assert url.netloc.endswith("@[2001:db8::1]:443")


@pytest.mark.parametrize("address", ["1.2.3.4", "vpn.example.com"])
def test_links_leave_other_addresses_alone(address):
    links = StandardLinks()
    links.add("r", address, _inbound(), SETTINGS["vless"])
    assert f"@{address}:443?" in links.render()


def test_vmess_link_keeps_the_plain_address():
    links = StandardLinks()
    links.add("r", "2001:db8::1", _inbound("vmess"), SETTINGS["vmess"])
    assert json.loads(base64.b64decode(links.render().removeprefix("vmess://")))["add"] == "2001:db8::1"


def test_wireguard_endpoints_put_ipv6_in_brackets():
    inbound = _inbound("wireguard")
    conf = WireGuardConfiguration()
    conf.add("r", "2001:db8::1", inbound, SETTINGS["wireguard"])
    assert "Endpoint = [2001:db8::1]:443" in conf.configs[0][1]
    outbound = XrayConfiguration()._build_wireguard("2001:db8::1", inbound, SETTINGS["wireguard"])
    assert "'[2001:db8::1]:443'" in str(outbound)


@pytest.mark.parametrize("address", ["vpn.example.com", "1.2.3.4"])
def test_sing_box_gets_a_resolver_that_does_not_need_the_proxy(address):
    # Also with IP servers only: the direct outbound of the template needs it.
    assert _sing_box(address)["route"]["default_domain_resolver"] == "dns-local"


@pytest.mark.parametrize(
    ("change", "resolver"),
    [
        ({"route": {"default_domain_resolver": "mine"}}, "mine"),
        ({"dns": {"servers": [{"tag": "a", "address": "8.8.8.8"}, {"tag": "b", "address": "local"}]}}, None),
        ({"dns": {"servers": [{"type": "local", "tag": "only"}]}}, None),
        ({"dns": {}}, None),
        ({"dns": None, "route": None}, None),
        ({"route": None}, "dns-local"),
        ({"dns": {"servers": [{"type": "fakeip", "tag": "f"}, {"type": "udp", "tag": "u", "server": "8.8.8.8"}]}}, "u"),
    ],
)
def test_resolver_respects_the_template(change, resolver):
    route = _sing_box("vpn.example.com", {**TEMPLATE, **change}).get("route") or {}
    assert route.get("default_domain_resolver") == resolver


def test_pins_become_public_key_hashes(certificate):
    known = certificate_key_pin(certificate["pem"].encode())
    assert known == {certificate["hash"]: certificate["key"]}
    openssl = ":".join(certificate["hash"].upper()[i : i + 2] for i in range(0, 64, 2))
    for pin in (certificate["hash"], openssl, certificate["key"], f"{'0' * 64}, {openssl}"):
        assert public_key_pins(pin, known) == [certificate["key"]]
    for pin in (None, "", "0" * 64, "nonsense"):
        assert public_key_pins(pin, known) == []
    assert certificate_key_pin(b"not a certificate") == {}


def test_core_knows_the_keys_of_their_certificates(certificate):
    lines = certificate["pem"].splitlines()
    known = {certificate["hash"]: certificate["key"]}
    xray = XRayConfig(
        {
            "inbounds": [
                {
                    "tag": "in",
                    "port": 443,
                    "protocol": "trojan",
                    "settings": {"clients": []},
                    "streamSettings": {
                        "network": "tcp",
                        "security": "tls",
                        "tlsSettings": {"certificates": [{"certificate": lines, "key": ["x"]}]},
                    },
                }
            ],
            "outbounds": [{"tag": "direct", "protocol": "freedom"}],
        }
    )
    assert xray.inbounds_by_tag["in"]["key_pins"] == known


@pytest.mark.parametrize("insecure", [True, False])
def test_sing_box_never_skips_a_pin(certificate, insecure):
    def tls(**pins):
        config = TLSConfig(tls="tls", sni="a", allowinsecure=insecure, **pins)
        return _sing_box("1.2.3.4", tls_config=config)["outbounds"][-1]["tls"]

    known = tls(pinned_peer_cert_sha256=certificate["hash"], pinned_public_key_sha256=[certificate["key"]])
    assert known["certificate_public_key_sha256"] == [certificate["key"]]
    unknown = tls(pinned_peer_cert_sha256=certificate["hash"])
    assert "certificate_public_key_sha256" not in unknown
    assert "insecure" not in unknown
    assert tls().get("insecure", False) is insecure


def test_external_link_keeps_a_public_key_pin(certificate):
    _, inbound, _, _ = parse_share_link(
        f"trojan://p@1.2.3.4:443?security=tls&pcs={certificate['key'].replace('+', '%2B')}#r"
    )
    assert inbound.tls_config.pinned_public_key_sha256 == [certificate["key"]]
