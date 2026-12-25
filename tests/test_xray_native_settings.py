import json

import pytest
from pydantic import ValidationError

from app.core.hosts import _client_finalmask, _normalize_finalmask_link
from app.models.host import FinalMask, XrayMuxSettings, dump_final_mask_for_xray
from app.subscription.xray import XrayConfiguration, _native_multiplex


def test_preserves_custom_template_outbounds():
    template = {
        "outbounds": [
            {
                "protocol": "http",
                "settings": {"servers": [{"address": "host", "port": 443, "users": [{"user": "a", "pass": "b"}]}]},
            },
            {"protocol": "blackhole", "settings": {"response": {"type": "http"}}},
            {
                "protocol": "freedom",
                "settings": {"finalRules": [{"action": "block", "blockDelay": 0}], "proxyProtocol": 2},
            },
            {"protocol": "dns", "settings": {"servers": ["localhost"]}},
        ]
    }
    builder = XrayConfiguration(xray_template_content=json.dumps(template))
    proxy = {"protocol": "freedom", "tag": "proxy"}
    builder.add_config("test", [proxy])
    assert builder.config[0]["outbounds"] == [proxy, *template["outbounds"]]


def test_native_multiplex_defaults_and_limits():
    assert _native_multiplex({"enabled": False}, "tcp") is None
    assert _native_multiplex({"enabled": True, "concurrency": 4}, "tcp")["maxInnerConns"] == 128
    mux = XrayMuxSettings(
        enabled=True, maxInnerConns=0, xudpMaxInnerConns=8, maxReuseTimes=0, xudp_proxy_udp_443="skip"
    )
    data = _native_multiplex(mux.model_dump(by_alias=True, exclude_none=True), "xdrive")
    assert data == {"maxInnerConns": 0, "xudpMaxInnerConns": 8, "maxReuseTimes": 0}
    with pytest.raises(ValidationError):
        XrayMuxSettings(maxInnerConns=-1)


def test_new_finalmask_layers_and_server_projection():
    auth = {"api": "https://example.com", "username": "name", "password": "secret", "allow": [{"uuid": "private"}]}
    mask = {
        "tcp": [
            {"type": "xmc", "settings": {"paddings": [], "yggdrasil": auth}},
            {"type": "proxy-protocol", "settings": {"version": 1}},
        ],
        "udp": [
            {
                "type": "turn",
                "settings": {"servers": [{"server": "turn.example:3478", "username": "user", "password": "pass"}]},
            }
        ],
    }
    assert dump_final_mask_for_xray(FinalMask.model_validate(mask)) == mask
    assert _client_finalmask(mask)["tcp"][0]["settings"]["yggdrasil"] == {"api": auth["api"]}
    assert mask["tcp"][0]["settings"]["yggdrasil"]["password"] == "secret"
    link = json.loads(_normalize_finalmask_link(_client_finalmask(mask)))
    assert link["tcp"][0]["settings"]["noPadding"] is True
    assert "noPadding" not in mask["tcp"][0]["settings"]
    with pytest.raises(ValidationError):
        FinalMask.model_validate({"udp": [{"type": "turn", "settings": {"servers": []}}]})


@pytest.mark.parametrize("protocol", ["vless", "vmess", "trojan"])
def test_generated_subscription(protocol):
    from app.models.subscription import SubscriptionInboundData, TCPTransportConfig, TLSConfig

    host = SubscriptionInboundData(
        remark="test",
        inbound_tag="test",
        protocol=protocol,
        network="tcp",
        address=["example.com"],
        port=[443],
        tls_config=TLSConfig(tls="tls", sni="example.com"),
        transport_config=TCPTransportConfig(),
        mux_settings={"xray": {"enabled": True, "maxInnerConns": 16, "maxReuseTimes": 0}},
    )
    builder = XrayConfiguration(xray_template_content='{"outbounds":[]}')
    builder.add("test", "example.com", host, {"id": "11111111-1111-4111-8111-111111111111", "password": "test"})
    proxy = builder.config[0]["outbounds"][0]
    assert proxy["settings"]["port"] == 443
    assert "mux" not in proxy
    if protocol == "trojan":
        assert "multiplex" not in proxy["settings"]
    else:
        assert proxy["settings"]["multiplex"] == {"maxInnerConns": 16, "maxReuseTimes": 0}
