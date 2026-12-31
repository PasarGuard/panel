from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db.models import UserStatus
from app.models.settings import ConfigFormat, HeaderPlacement
from app.operation import OperatorType
from app.operation.subscription import SubscriptionOperation
from app.subscription import config_cache
from app.subscription.base import dumps_compact, dumps_compact_bytes
from app.subscription.share import generate_subscription


@pytest.mark.parametrize("count", [0, 1, 128, 129, 257])
def test_json_bytes_match_the_existing_encoder(count):
    nodes = [
        {"name": f"Москва 🌍 {index}", "tls": True, "rate": 1e-07, "notes": 'line\n"quote"'} for index in range(count)
    ]
    for config in (nodes, {"log": {"disabled": False}, "outbounds": nodes, "endpoints": [], "备注": "سلام"}):
        assert dumps_compact_bytes(config) == dumps_compact(config).encode("utf-8")


@pytest.mark.parametrize(
    "client_type",
    [ConfigFormat.xray, ConfigFormat.sing_box, ConfigFormat.clash, ConfigFormat.clash_meta, ConfigFormat.outline],
)
async def test_http_config_uses_cached_bytes_and_preserves_wire_output(monkeypatch, client_type):
    templates = {
        "USER_AGENT_TEMPLATE": "",
        "GRPC_USER_AGENT_TEMPLATE": "",
        "XRAY_SUBSCRIPTION_TEMPLATE": '{"outbounds":[]}',
        "SINGBOX_SUBSCRIPTION_TEMPLATE": '{"outbounds":[]}',
        "CLASH_SUBSCRIPTION_TEMPLATE": "port: 7890\n{{ conf | yaml }}\n# Привет 🌍\n",
    }
    settings = SimpleNamespace(
        custom_variables=[], external_links=["trojan://secret@example.net:443#Москва🌍"], randomize_order=False
    )
    monkeypatch.setattr("app.operation.subscription.subscription_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr("app.subscription.share.subscription_settings", AsyncMock(return_value=settings))
    get_templates = AsyncMock(return_value=templates)
    monkeypatch.setattr("app.subscription.share.subscription_client_templates", get_templates)
    monkeypatch.setattr("app.subscription.share.subscription_xray_templates", AsyncMock(return_value={}))
    monkeypatch.setattr("app.subscription.share.get_effective_custom_variables", lambda *_: [])
    monkeypatch.setattr("app.subscription.share.setup_format_variables", lambda *_: {})
    monkeypatch.setattr("app.subscription.share.host_manager", SimpleNamespace(get_hosts=AsyncMock(return_value={})))
    user = SimpleNamespace(id=1, status=UserStatus.active, inbounds=[], proxy_settings=SimpleNamespace(dict=dict))
    op = SubscriptionOperation(OperatorType.API)

    config_cache.clear_sub_config_cache()
    try:
        plain = await generate_subscription(user, client_type.value, as_base64=False)
        assert isinstance(plain, str)
        body, media_type = await op.fetch_config(user, client_type)
        assert isinstance(body, bytes)
        assert body == plain.encode("utf-8")
        repeated, _ = await op.fetch_config(user, client_type)
        assert repeated is body
        assert get_templates.await_count == 2

        headers = {"cache-control": "no-store", "profile-title": "base64:aGVsbG8="}
        response = op._config_response(body, media_type, headers, HeaderPlacement.header, client_type)
        assert response.body is body
        if client_type in (ConfigFormat.clash, ConfigFormat.clash_meta):
            comment = b"#profile-title: base64:aGVsbG8="
            for placement, expected in (
                (HeaderPlacement.body_start, b"\n".join((comment, body))),
                (HeaderPlacement.body_end, b"\n".join((body, comment))),
            ):
                response = op._config_response(body, media_type, headers, placement, client_type)
                assert response.body == expected
                assert response.headers["cache-control"] == "no-store"
                assert "profile-title" not in response.headers
                assert int(response.headers["content-length"]) == len(expected)
    finally:
        config_cache.clear_sub_config_cache()
