"""Unit tests for subscription parsing used by the shared config pool."""

from __future__ import annotations

import base64

from app.agent import net
from app.agent.shared_subs import extract_links, fingerprint, normalize_links

VLESS_A = "vless://11111111-2222-3333-4444-555555555555@a.example.com:443?type=tcp&security=reality#a"
VLESS_A_OTHER_REMARK = "vless://11111111-2222-3333-4444-555555555555@a.example.com:443?type=tcp&security=reality#other"
VLESS_B = "vless://99999999-8888-7777-6666-555555555555@b.example.com:8443?type=ws#b"
HY2_C = "hysteria2://pass@c.example.com:8443?sni=c.example.com#c"


def test_extract_links_reads_plain_text_bodies() -> None:
    body = f"# profile\n{VLESS_A}\n{HY2_C}\nnot a link\n"

    links = extract_links(body)

    assert links == [VLESS_A, HY2_C]


def test_extract_links_decodes_base64_bodies() -> None:
    body = base64.b64encode(f"{VLESS_A}\n{VLESS_B}\n".encode()).decode()

    links = extract_links(body)

    assert set(links) == {VLESS_A, VLESS_B}


def test_extract_links_ignores_unknown_schemes() -> None:
    body = "https://example.com/sub\nssr://abc\n" + VLESS_A

    assert extract_links(body) == [VLESS_A]


def test_normalize_links_deduplicates_identical_endpoints() -> None:
    normalized = normalize_links([VLESS_A, VLESS_A_OTHER_REMARK, VLESS_B])

    assert len(normalized) == 2
    assert all(entry["protocol"] == "vless" for entry in normalized.values())


def test_normalize_links_drops_private_and_loopback_hosts() -> None:
    raw = [
        "vless://11111111-2222-3333-4444-555555555555@127.0.0.1:443#local",
        "vless://11111111-2222-3333-4444-555555555555@10.0.0.5:443#lan",
        "vless://11111111-2222-3333-4444-555555555555@localhost:443#loop",
        "vless://11111111-2222-3333-4444-555555555555@myhost.internal:443#internal",
        VLESS_B,
    ]

    normalized = normalize_links(raw)

    assert next(iter(normalized.values()))["host"] == "b.example.com"
    assert len(normalized) == 1


def test_fingerprint_is_stable_across_remarks() -> None:
    first = fingerprint(VLESS_A)
    second = fingerprint(VLESS_A_OTHER_REMARK)

    assert first == second
    assert first[0] != fingerprint(VLESS_B)[0]


def test_validate_public_url_rejects_ssrf_targets() -> None:
    blocked = [
        "http://127.0.0.1/sub",
        "http://10.1.2.3/sub",
        "http://localhost/sub",
        "file:///etc/passwd",
        "http://user:pass@example.com/sub",
        "http://intranet/sub",
    ]
    for url in blocked:
        try:
            net.validate_public_url(url)
        except net.FetchError:
            continue
        raise AssertionError(f"{url} should have been rejected")

    assert net.validate_public_url("https://raw.githubusercontent.com/owner/repo/main/sub.txt").startswith("https://")
