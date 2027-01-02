import base64

import pytest

from app.subscription.base64_links import Base64LinkBuilder
from app.subscription.share import _build_subscription_config, inject_body_placement


@pytest.mark.parametrize("remainder", [0, 1, 2])
def test_base64_link_builder_preserves_padding_and_separators_across_batches(remainder):
    links = ["x" * (24 * 1024 + remainder), "", "سلام🌍" * 8000, "last", ""]
    builder = Base64LinkBuilder()
    assert builder.build() == ""
    for index, link in enumerate(links, start=1):
        builder.append(link)
        expected = base64.b64encode("\n".join(links[:index]).encode()).decode()
        assert builder.build() == expected
        assert builder.build() == expected
    builder.clear()
    builder.append("reused")
    assert builder.build() == "cmV1c2Vk"


def test_base64_link_builder_round_trips_russian_text():
    links = ["vless://a#" + "Привет" * 2500, "ss://b#Москва"]
    builder = Base64LinkBuilder()
    for link in links:
        builder.append(link)

    encoded = builder.build()
    assert encoded.isascii()
    assert base64.b64decode(encoded, validate=True).decode("utf-8") == "\n".join(links)


@pytest.mark.parametrize("format_name", ["links", "links_telegram"])
@pytest.mark.parametrize("as_base64", [False, True])
def test_link_factory_preserves_output_and_body_placement(format_name, as_base64):
    renderer = _build_subscription_config(
        format_name, {"USER_AGENT_TEMPLATE": "", "GRPC_USER_AGENT_TEMPLATE": ""}, as_base64=as_base64
    )
    assert renderer is not None
    renderer.add_link("vless://a#سلام")
    renderer.add_share_links(iter(["ss://b#🌍", "trojan://c"]))
    expected = "vless://a#سلام\nss://b#🌍\ntrojan://c"
    rendered = renderer.render()
    assert rendered == (base64.b64encode(expected.encode()).decode() if as_base64 else expected)

    for placement, body in (("body_start", f"# title\n{expected}"), ("body_end", f"{expected}\n# title")):
        result = inject_body_placement(rendered, ["# title"], placement, as_base64)
        assert result == (base64.b64encode(body.encode()).decode() if as_base64 else body)
