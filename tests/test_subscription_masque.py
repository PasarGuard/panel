import json

import pytest

from app.models.proxy import ProxyTable
from app.models.subscription import MasqueTransportConfig, SubscriptionInboundData, TLSConfig
from app.subscription.share import process_host
from app.subscription.xray import XrayConfiguration


@pytest.mark.parametrize(("explicit_user", "expected_user"), [(None, "42"), ("other-login", "other-login")])
async def test_masque_subscription_serializes_the_login(explicit_user, expected_user):
    host = SubscriptionInboundData(
        remark="MASQUE",
        inbound_tag="masque-in",
        protocol="masque",
        network="masque",
        address=["edge.example.com"],
        port=[443],
        tls_config=TLSConfig(tls="tls"),
        transport_config=MasqueTransportConfig(path="/masque"),
    )
    proxies = ProxyTable.model_validate({"masque": {"password": "masque-password"}}).dict()
    proxies["_user_id"] = 42
    inbound, settings = await process_host(host, {}, ["masque-in"], proxies)
    if explicit_user is not None:
        settings["user"] = explicit_user

    config = XrayConfiguration(xray_template_content='{"outbounds":[]}')
    config.add(host.remark, inbound.address, inbound, settings)

    outbound = json.loads(config.render())[0]["outbounds"][0]
    credentials = outbound["streamSettings"]["masqueSettings"]
    assert (credentials.get("user"), credentials["pass"]) == (expected_user, "masque-password")
