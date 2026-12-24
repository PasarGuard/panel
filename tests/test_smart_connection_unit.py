"""Unit tests for the smart-connection scoring, restriction detection and recipe derivation."""

from __future__ import annotations

from app.agent.smart_connection import (
    _build_recipe,
    _grade,
    _scenario,
    canonical_fingerprint,
    detect_restrictions,
    score_probe,
)
from app.models.agent import (
    DeviceInfo,
    NetworkInfo,
    OperatorRestrictions,
    ProtocolProbe,
    SmartTestPayload,
)


def _payload(
    *,
    probes: list[ProtocolProbe] | None = None,
    restrictions: OperatorRestrictions | None = None,
    network: NetworkInfo | None = None,
    packet_loss: float | None = None,
    jitter_ms: float | None = None,
) -> SmartTestPayload:
    return SmartTestPayload(
        network=network or NetworkInfo(isp="MCI", operator="MCI", connection="cellular", country="IR"),
        restrictions=restrictions or OperatorRestrictions(),
        probes=probes or [],
        device=DeviceInfo(platform="android", app="v2rayNG"),
        packet_loss=packet_loss,
        jitter_ms=jitter_ms,
    )


def test_grade_thresholds() -> None:
    assert _grade(100) == "A"
    assert _grade(85) == "A"
    assert _grade(84.9) == "B"
    assert _grade(70) == "B"
    assert _grade(69.9) == "C"
    assert _grade(50) == "C"
    assert _grade(49.9) == "D"
    assert _grade(0) == "D"


def test_detect_restrictions_reads_declared_flags() -> None:
    payload = _payload(
        restrictions=OperatorRestrictions(
            udp_blocked=True,
            tls_blocked=False,
            sni_blocked=True,
            dns_poisoned=False,
            throttling=True,
            captcha=True,
            blocked_ports=[443],
        )
    )

    labels = detect_restrictions(payload)

    assert labels == ["blocked_ports", "sni_blocked", "throttling", "udp_blocked"]


def test_detect_restrictions_infers_from_failed_probes() -> None:
    payload = _payload(
        probes=[
            ProtocolProbe(protocol="hysteria2", transport="udp", ok=False, error="timeout"),
            ProtocolProbe(protocol="vless", transport="ws", ok=False, handshake_ms=900, error="reset"),
            ProtocolProbe(protocol="vless", transport="tcp", ok=True, latency_ms=120),
        ]
    )

    labels = detect_restrictions(payload)

    assert "udp_blocked" in labels
    assert "tls_blocked" in labels


def test_detect_restrictions_flags_bad_quality_metrics() -> None:
    payload = _payload(packet_loss=0.2, jitter_ms=120)

    labels = detect_restrictions(payload)

    assert "packet_loss" in labels
    assert "jitter" in labels


def test_score_probe_prefers_working_transport_under_udp_block() -> None:
    restrictions = {"udp_blocked": True}
    udp = ProtocolProbe(protocol="hysteria2", transport="udp", ok=True, latency_ms=100)
    reality = ProtocolProbe(protocol="vless", transport="reality", ok=True, latency_ms=100)

    assert score_probe(udp, restrictions) < score_probe(reality, restrictions)
    assert score_probe(reality, restrictions) > 80


def test_failed_probe_scores_zero() -> None:
    probe = ProtocolProbe(protocol="vless", transport="tcp", ok=False)

    assert score_probe(probe, {}) == 0


def test_latency_and_loss_lower_the_score() -> None:
    fast = ProtocolProbe(protocol="vless", transport="tcp", ok=True, latency_ms=90)
    slow = ProtocolProbe(protocol="vless", transport="tcp", ok=True, latency_ms=1500, packet_loss=0.2)

    assert score_probe(slow, {}) < score_probe(fast, {})


def test_recipe_derivation_is_deterministic_per_seed() -> None:
    seed = b"salt|cellular|mci|udp_blocked|token"

    first = _build_recipe(seed, attempt=0, protocol="vless", transport="reality", score=92.5)
    again = _build_recipe(seed, attempt=0, protocol="vless", transport="reality", score=92.5)
    other_seed = _build_recipe(b"other", attempt=0, protocol="vless", transport="reality", score=92.5)

    assert first == again
    assert first["extra"]["short_id"] != other_seed["extra"]["short_id"]
    assert first["noise"] is not None
    assert first["alpn"]


def test_recipe_fingerprints_differ_per_seed_and_salt() -> None:
    recipe_a = _build_recipe(b"seed-a", attempt=0, protocol="vless", transport="reality", score=90)
    recipe_b = _build_recipe(b"seed-b", attempt=0, protocol="vless", transport="reality", score=90)

    assert canonical_fingerprint(recipe_a, salt="s") != canonical_fingerprint(recipe_b, salt="s")
    assert canonical_fingerprint(recipe_a, salt="s") != canonical_fingerprint(recipe_a, salt="t")
    assert len(canonical_fingerprint(recipe_a, salt="s")) == 64


def test_collision_attempts_change_the_recipe() -> None:
    seed = b"seed"
    first = _build_recipe(seed, attempt=0, protocol="vless", transport="reality", score=90)
    second = _build_recipe(seed, attempt=1, protocol="vless", transport="reality", score=90)

    assert canonical_fingerprint(first, salt="s") != canonical_fingerprint(second, salt="s")


def test_scenario_groups_network_and_restrictions() -> None:
    payload = _payload()
    labels = ["udp_blocked", "packet_loss"]

    scenario = _scenario(payload, labels)

    assert scenario.startswith("cellular|mci|udp_blocked")
    assert "packet_loss" not in scenario


def test_recipe_attempts_share_one_profile_marker() -> None:
    """Reuse in `_unique_recipe` relies on every attempt of a profile sharing `spider_x`."""
    seed = b"salt|general|profile-token"
    first = _build_recipe(seed, attempt=0, protocol="vless", transport="reality", score=80.0)
    second = _build_recipe(seed, attempt=1, protocol="vless", transport="reality", score=80.0)
    other = _build_recipe(b"salt|general|other-profile", attempt=0, protocol="vless", transport="reality", score=80.0)

    assert first["extra"]["spider_x"] == second["extra"]["spider_x"]
    assert first["extra"]["short_id"] != second["extra"]["short_id"]
    assert other["extra"]["spider_x"] != first["extra"]["spider_x"]
