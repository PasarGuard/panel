"""Hysteria2 port hopping is checked when a host is saved. A host that is already stored stays served."""

import pytest
from pydantic import ValidationError

from app.models.host import BaseHost, CreateHost


def _host(model=CreateHost, **udp_hop):
    return model(remark="hy2", priority=0, final_mask_settings={"quicParams": {"udpHop": udp_hop}})


def _saved(**udp_hop) -> dict:
    return _host(**udp_hop).model_dump(mode="json")["final_mask_settings"]["quicParams"]["udpHop"]


@pytest.mark.parametrize(
    ("ports", "expected"),
    [
        ("443", "443"),
        ("20000-50000", "20000-50000"),
        ("11,13,15-17", "11,13,15-17"),
        (" 11, 13 , 15 - 17,", "11,13,15-17"),
    ],
)
def test_hop_ports_are_accepted_and_normalized(ports, expected):
    assert _saved(ports=ports, interval="30") == {"ports": expected, "interval": "30"}


@pytest.mark.parametrize("ports", ["abc", "0", "70000", "20010-20000", "-10", "10-", "1-2-3", "443;444", "۴۴۳"])
def test_invalid_hop_ports_are_refused(ports):
    with pytest.raises(ValidationError, match="Port hopping ports"):
        _host(ports=ports)


@pytest.mark.parametrize(
    ("interval", "expected"), [(30, "30"), ("30", "30"), ("5-10", "5-10"), ("10s", "10"), (" 5 - 10s ", "5-10")]
)
def test_hop_interval_is_accepted_and_normalized(interval, expected):
    assert _saved(ports="443", interval=interval) == {"ports": "443", "interval": expected}


@pytest.mark.parametrize("interval", ["abc", "-10", "10-", 0, "3", "1-60", "10-5", "1.5", "5m", "2147483648", "۳۰"])
def test_invalid_hop_interval_is_refused(interval):
    with pytest.raises(ValidationError, match="Port hopping interval"):
        _host(ports="443", interval=interval)


@pytest.mark.parametrize("blank", ["", " ", None])
def test_blank_hop_fields_are_left_out(blank):
    assert _saved(ports=blank, interval=blank) == {}


def test_a_stored_host_with_invalid_hop_values_can_still_be_read():
    host = _host(BaseHost, ports="abc", interval="-10")

    assert host.final_mask_settings.quic_params.udp_hop.ports == "abc"
