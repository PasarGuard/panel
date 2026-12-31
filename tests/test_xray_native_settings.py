import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.core.hosts import (
    _client_finalmask,
    _normalize_finalmask_link,
    _prepare_subscription_inbound_data,
    core_manager,
)
from app.core.xray import XRayConfig
from app.models.host import BaseHost, FinalMask, XrayMuxSettings, dump_final_mask_for_xray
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
    legacy = XrayMuxSettings.model_validate({"enabled": True, "concurrency": 4, "xudpConcurrency": 7})
    assert _native_multiplex(legacy.model_dump(by_alias=True), "tcp") == {
        "maxInnerConns": 128,
        "xudpMaxInnerConns": 7,
        "xudpProxyUDP443": "reject",
    }
    assert "concurrency" not in legacy.model_dump()
    assert XrayMuxSettings.model_validate({"maxInnerConns": 0, "concurrency": 5}).max_inner_conns == 0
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


@pytest.mark.parametrize("side", ["tcp", "udp"])
def test_tsudoku_settings(side):
    settings = {"password": "11111111-1111-4111-8111-111111111111", "paddingRate": 0.25, "lowEntropy": False}
    mask = {side: [{"type": "tsudoku", "settings": settings}]}
    assert dump_final_mask_for_xray(FinalMask.model_validate(mask)) == mask
    with pytest.raises(ValidationError):
        FinalMask.model_validate({side: [{"type": "sudoku", "settings": settings}]})
    for invalid in ({"password": "bad"}, {"paddingRate": 1.1}, {"paddingRate": -1}, {"paddingMin": 1}):
        with pytest.raises(ValidationError):
            FinalMask.model_validate({side: [{"type": "tsudoku", "settings": {**settings, **invalid}}]})


def transport_output(monkeypatch, network, settings, overrides=None):
    inbound = {"network": network, "protocol": "vless", "port": 443}
    getattr(XRayConfig, f"_handle_{network}_settings")(None, settings, inbound)
    monkeypatch.setattr(core_manager, "get_inbound_by_tag", AsyncMock(return_value=inbound))
    host = BaseHost(
        remark="test", priority=1, inbound_tag="test", address={"example.org"}, transport_settings=overrides
    )
    data = asyncio.run(_prepare_subscription_inbound_data(host))
    return XrayConfiguration()._apply_transport(network, data, "")


def test_kcp_overrides_and_limits(monkeypatch):
    defaults = transport_output(monkeypatch, "kcp", {})
    assert defaults["cwndMultiplier"] == 1
    assert defaults["maxSendingWindow"] == 2097152
    assert not {"readBufferSize", "writeBufferSize", "congestion"}.intersection(defaults)
    inbound = {"mtu": 1500, "cwndMultiplier": 3, "maxSendingWindow": 65536}
    result = transport_output(monkeypatch, "kcp", inbound, {"kcp_settings": {"max_sending_window": 1500}})
    assert result["cwndMultiplier"] == 3 and result["maxSendingWindow"] == 1500
    for invalid in ({"cwnd_multiplier": 0}, {"max_sending_window": 1499}):
        with pytest.raises(ValidationError):
            transport_output(monkeypatch, "kcp", inbound, {"kcp_settings": invalid})


@pytest.mark.parametrize(
    "drive",
    [
        {
            "service": "db",
            "endpoint": "mysql://example.org/db/table",
            "db": {"autoCreateTable": False},
            "secrets": ["u", "p"],
        },
        {
            "service": "s3",
            "endpoint": "https://example.org/bucket",
            "s3": {"prefix": "objects"},
            "secrets": ["id", "key"],
        },
    ],
)
def test_storage_subscription_round_trip(monkeypatch, drive):
    assert transport_output(monkeypatch, "xdrive", drive) == drive
