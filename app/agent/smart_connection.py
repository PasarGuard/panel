"""Smart connection: turn a device test into one unique, best-fit client recipe.

The test runs on the customer's device (landing page or Telegram) and reports what the operator
does to the traffic: latency, TLS handshake, UDP reachability, DNS answers, SNI blocking, loss and
throughput. The engine scores every transport the device probed, applies the operator's
restrictions, and then derives a *unique* recipe fingerprint per customer/scenario, so two
customers never receive the same tuning.
"""

import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime as dt, timedelta as td
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import access
from app.agent.access import AgentActor
from app.db.agent_models import (
    ConfigRecipe,
    SmartConnectionProfile,
    SmartConnectionTest,
)
from app.models.agent import (
    ProtocolProbe,
    RecipeResponse,
    SmartTestPayload,
    SmartTestResponse,
)
from app.models.settings import SmartConnectionSettings
from app.settings import agent_settings
from app.utils.jwt import get_secret_key
from app.utils.logger import get_logger

logger = get_logger("agent-smart-connection")

UDP_TRANSPORTS = {"hysteria2", "hysteria", "tuic", "quic", "wireguard", "udp"}
TLS_TRANSPORTS = {"ws", "grpc", "httpupgrade", "xhttp", "splithttp", "h2", "tls", "reality"}

DEFAULT_PROBES = (
    ("vless", "reality"),
    ("vless", "tcp"),
    ("vless", "ws"),
    ("vless", "xhttp"),
    ("hysteria2", "udp"),
    ("trojan", "tls"),
)

PORT_MAP = {
    "reality": (443, 8443, 2083, 2053, 2096),
    "tcp": (443, 8080, 8880, 2052),
    "ws": (443, 8443, 2087, 2096),
    "grpc": (443, 8443, 2053),
    "xhttp": (443, 8443, 2087),
    "splithttp": (443, 8443, 2087),
    "httpupgrade": (443, 8443, 2087),
    "h2": (443, 8443),
    "udp": (443, 8443, 2096, 36712, 43219),
}

ALPN_CHOICES = {
    "reality": ("h2", "http/1.1"),
    "tcp": ("h2", "http/1.1"),
    "udp": ("h3",),
}

FRAGMENT_LENGTHS = ("100-200", "50-100", "200-300", "10-50")
FRAGMENT_INTERVALS = ("10-20", "5-10", "20-30", "30-50")
NOISE_PACKETS = ("10-20", "20-40", "40-80")
MUX_CONCURRENCY = (8, 16, 32)


class SmartConnectionError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _digest_int(seed_material: bytes, *, attempt: int) -> int:
    return int.from_bytes(hashlib.blake2b(seed_material + attempt.to_bytes(2, "big"), digest_size=8).digest(), "big")


def _pick(options: tuple[Any, ...], value: int) -> Any:
    return options[value % len(options)]


def _probe_penalty(probe: ProtocolProbe, restrictions: dict[str, Any]) -> float:
    """How much the operator's restrictions hurt this transport."""
    penalty = 0.0
    transport = probe.transport.lower()
    protocol = probe.protocol.lower()
    # Probes usually report the transport ("udp", "ws"), but some clients send the protocol name there
    is_udp = transport in UDP_TRANSPORTS or protocol in UDP_TRANSPORTS
    is_tls = transport in TLS_TRANSPORTS or protocol in TLS_TRANSPORTS
    if is_udp and restrictions.get("udp_blocked"):
        penalty += 80
    if is_tls and restrictions.get("tls_blocked"):
        penalty += 45
    if restrictions.get("sni_blocked") and transport not in {"reality"}:
        penalty += 30
    if restrictions.get("dns_poisoned") and transport in {"ws", "grpc", "h2"}:
        penalty += 10
    if restrictions.get("throttling") and transport in {"tcp", "ws"} and not restrictions.get("fragment_hint"):
        penalty += 10
    blocked_ports = set(restrictions.get("blocked_ports") or [])
    if blocked_ports and 443 in blocked_ports and transport not in {"udp"}:
        penalty += 15
    return penalty


def score_probe(probe: ProtocolProbe, restrictions: dict[str, Any]) -> float:
    """0..100 score for one probed transport."""
    if not probe.ok:
        return 0.0
    score = 100.0
    latency = probe.latency_ms or probe.handshake_ms
    if latency is not None:
        if latency > 1200:
            score -= 40
        elif latency > 700:
            score -= 25
        elif latency > 350:
            score -= 12
        elif latency > 150:
            score -= 4
    loss = probe.packet_loss or 0
    if loss >= 0.1:
        score -= 45
    elif loss >= 0.03:
        score -= 22
    elif loss >= 0.01:
        score -= 8
    throughput = probe.throughput_kbps
    if throughput is not None:
        if throughput < 300:
            score -= 30
        elif throughput < 800:
            score -= 15
        elif throughput < 2000:
            score -= 5
    score -= _probe_penalty(probe, restrictions)
    return max(0.0, min(score, 100.0))


def detect_restrictions(payload: SmartTestPayload) -> list[str]:
    declared = payload.restrictions
    labels: set[str] = set()
    if declared.udp_blocked:
        labels.add("udp_blocked")
    if declared.tls_blocked:
        labels.add("tls_blocked")
    if declared.sni_blocked:
        labels.add("sni_blocked")
    if declared.dns_poisoned:
        labels.add("dns_poisoned")
    if declared.throttling:
        labels.add("throttling")
    if declared.blocked_ports:
        labels.add("blocked_ports")

    for probe in payload.probes:
        transport = probe.transport.lower()
        protocol = probe.protocol.lower()
        if (transport in UDP_TRANSPORTS or protocol in UDP_TRANSPORTS) and not probe.ok:
            labels.add("udp_blocked")
        if (
            (transport in TLS_TRANSPORTS or protocol in TLS_TRANSPORTS)
            and not probe.ok
            and (probe.handshake_ms or 0) > 0
        ):
            labels.add("tls_blocked")
    if (payload.packet_loss or 0) >= 0.05:
        labels.add("packet_loss")
    if (payload.jitter_ms or 0) >= 60:
        labels.add("jitter")
    return sorted(labels)


def _scenario(payload: SmartTestPayload, labels: list[str]) -> str:
    network = payload.network
    parts = [
        (network.connection or "unknown").lower()[:16],
        (network.operator or network.isp or "generic").lower().replace(" ", "-")[:24],
        "-".join(label for label in labels if label in {"udp_blocked", "tls_blocked", "sni_blocked"}) or "open",
    ]
    return "|".join(parts)[:64]


def _build_recipe(seed_material: bytes, *, attempt: int, protocol: str, transport: str, score: float) -> dict[str, Any]:
    value = _digest_int(seed_material, attempt=attempt)
    ports = PORT_MAP.get(transport, PORT_MAP["tcp"])
    port = _pick(ports, value)

    alpn_choices = ALPN_CHOICES.get(transport, ("h2", "http/1.1"))
    alpn = _pick(alpn_choices, value >> 8)

    is_udp = transport in UDP_TRANSPORTS or protocol in UDP_TRANSPORTS
    fragment = None
    if not is_udp:
        fragment = {
            "packets": "tlshello",
            "length": _pick(FRAGMENT_LENGTHS, value >> 16),
            "interval": _pick(FRAGMENT_INTERVALS, value >> 24),
        }

    noise = None
    if transport == "reality":
        noise = {
            "type": "rand",
            "packet": _pick(NOISE_PACKETS, value >> 32),
            "delay": _pick(FRAGMENT_INTERVALS, value >> 40),
        }

    mux = {
        "enabled": not is_udp,
        "protocol": "smux",
        "concurrency": _pick(MUX_CONCURRENCY, value >> 48),
        "xudp": "packet-up",
    }

    short_id = hashlib.blake2b(seed_material + bytes([attempt]), digest_size=4).hexdigest()
    return {
        "protocol": protocol,
        "transport": transport,
        "port": int(port),
        "alpn": alpn,
        "fragment": fragment,
        "noise": noise,
        "mux": mux,
        "extra": {
            "short_id": short_id,
            "spider_x": "/" + hashlib.blake2b(seed_material, digest_size=6).hexdigest(),
            "uot": is_udp,
            "attempt": attempt,
        },
        "score": round(score, 2),
    }


def canonical_fingerprint(recipe: dict[str, Any], *, salt: str) -> str:
    canonical = json.dumps(
        {
            "protocol": recipe["protocol"],
            "transport": recipe["transport"],
            "port": recipe["port"],
            "alpn": recipe["alpn"],
            "fragment": recipe["fragment"],
            "noise": recipe["noise"],
            "mux": recipe["mux"],
            "extra": {key: recipe["extra"].get(key) for key in ("short_id", "spider_x")},
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hmac.new(salt.encode(), canonical.encode(), hashlib.sha256).hexdigest()


def _grade(score: float) -> str:
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 50:
        return "C"
    return "D"


def _explain(labels: list[str], recipe: dict[str, Any], score: float) -> list[str]:
    lines: list[str] = [f"امتیاز کلی اتصال شما {round(score)} از ۱۰۰ است."]
    if "udp_blocked" in labels:
        lines.append("شبکه شما UDP را می‌بندد؛ سرویس‌های مبتنی بر QUIC/Hysteria2 کنار گذاشته شدند.")
    if "sni_blocked" in labels:
        lines.append("نام دامنه (SNI) مسدود است؛ REALITY با shortId اختصاصی انتخاب شد.")
    if "tls_blocked" in labels:
        lines.append("دست‌دادن TLS ناقص می‌ماند؛ Fragment روی ClientHello فعال شد.")
    if "dns_poisoned" in labels:
        lines.append("DNS مشکوک به مسمومیت است؛ اتصال با IP مستقیم و بدون وابستگی به DNS توصیه می‌شود.")
    if "packet_loss" in labels or "jitter" in labels:
        mux = recipe.get("mux") or {}
        lines.append(f"افت بسته/جیتر دیده شد؛ mux با concurrency={mux.get('concurrency')} برای پایداری فعال شد.")
    lines.append(
        f"ترکیب پیشنهادی: {recipe['protocol']} + {recipe['transport']} روی پورت {recipe['port']} "
        f"با ALPN {recipe['alpn']}."
    )
    lines.append("این ترکیب مخصوص حساب شماست و با حساب‌های دیگر یکسان نیست.")
    return lines


def _client_snippet(recipe: dict[str, Any]) -> dict[str, Any]:
    return {
        "outbound": {
            "type": recipe["protocol"],
            "transport": recipe["transport"],
            "server_port": recipe["port"],
            "tls": {"alpn": [recipe["alpn"]] if recipe["alpn"] else []},
            "fragment": recipe["fragment"],
            "noise": recipe["noise"],
            "multiplex": recipe["mux"],
            "short_id": (recipe["extra"] or {}).get("short_id"),
        },
        "hint": "این مقادیر را در بخش Fragment/Noise/Mux کلاینت خود وارد کنید.",
    }


async def _has_profile_token(db: AsyncSession, token: str | None) -> bool:
    """Whether ``token`` is a profile token this panel already issued."""
    if not token:
        return False
    row = (
        await db.execute(select(SmartConnectionProfile.id).where(SmartConnectionProfile.session_token == token))
    ).scalar_one_or_none()
    return row is not None


async def _resolve_profile(
    db: AsyncSession,
    payload: SmartTestPayload,
    actor: AgentActor | None,
    *,
    channel: str,
    token_actor: AgentActor | None = None,
) -> SmartConnectionProfile:
    profile: SmartConnectionProfile | None = None
    if payload.token:
        profile = (
            await db.execute(
                select(SmartConnectionProfile).where(SmartConnectionProfile.session_token == payload.token)
            )
        ).scalar_one_or_none()
        if profile is None and token_actor is not None:
            actor = actor or token_actor
    if profile is None and actor is not None:
        query = select(SmartConnectionProfile)
        if actor.user_id is not None:
            query = query.where(SmartConnectionProfile.user_id == actor.user_id)
        elif actor.telegram_id is not None:
            query = query.where(SmartConnectionProfile.telegram_id == actor.telegram_id)
        else:
            query = query.where(SmartConnectionProfile.id.is_(None))
        profile = (await db.execute(query.order_by(SmartConnectionProfile.id.desc()).limit(1))).scalar_one_or_none()

    if profile is None:
        profile = SmartConnectionProfile(
            session_token=secrets.token_urlsafe(24),
            user_id=actor.user_id if actor else None,
            telegram_id=actor.telegram_id if actor else None,
            channel=channel,
        )
        db.add(profile)
        await db.flush()
    return profile


async def _unique_recipe(
    db: AsyncSession,
    *,
    seed_material: bytes,
    salt: str,
    protocol: str,
    transport: str,
    score: float,
    scenario: str,
    name: str,
) -> ConfigRecipe:
    for attempt in range(16):
        candidate = _build_recipe(seed_material, attempt=attempt, protocol=protocol, transport=transport, score=score)
        fingerprint = canonical_fingerprint(candidate, salt=salt)
        existing = (
            await db.execute(select(ConfigRecipe).where(ConfigRecipe.fingerprint == fingerprint))
        ).scalar_one_or_none()
        if existing is not None:
            if (existing.extra or {}).get("spider_x") == (candidate["extra"] or {}).get("spider_x"):
                # Same profile, scenario and salt: this is the recipe the profile already owns, so
                # hand it back instead of burning a new candidate on every test. Without this, the
                # seventeenth test of a profile would exhaust the candidate sequence and answer 409
                # forever, long before the daily quota would ever kick in. ``usage_count`` is bumped
                # by the caller, exactly like for a freshly created recipe.
                return existing
            continue
        recipe = ConfigRecipe(
            fingerprint=fingerprint,
            name=name[:128],
            scenario=scenario,
            protocol=candidate["protocol"],
            transport=candidate["transport"],
            port=candidate["port"],
            alpn=candidate["alpn"],
            fragment=candidate["fragment"],
            noise=candidate["noise"],
            mux=candidate["mux"],
            extra=candidate["extra"],
            score=candidate["score"],
        )
        db.add(recipe)
        await db.flush()
        return recipe
    raise SmartConnectionError("Could not derive a unique recipe, please retry", status_code=409)


async def submit_test(
    db: AsyncSession,
    payload: SmartTestPayload,
    *,
    actor: AgentActor | None = None,
    channel: str = "web",
    settings: SmartConnectionSettings | None = None,
) -> SmartTestResponse:
    if settings is None:
        agent = await agent_settings()
        settings = agent.smart_connection
    if not settings.enabled:
        raise SmartConnectionError("Smart connection is disabled", status_code=403)
    token_actor = await access.resolve_landing_token(db, payload.token) if payload.token else None
    if (
        settings.require_token
        and actor is None
        and token_actor is None
        and not await _has_profile_token(db, payload.token)
    ):
        # A non-empty string is not a token: it has to resolve to a panel user or an issued profile.
        raise SmartConnectionError("A valid subscription token is required", status_code=401)
    if not payload.probes and not payload.network.isp and not payload.network.operator:
        raise SmartConnectionError("Send at least one probe or a network name", status_code=400)

    profile = await _resolve_profile(db, payload, actor, channel=channel, token_actor=token_actor)
    if len(payload.probes) > 24:
        raise SmartConnectionError("Too many probes", status_code=400)

    labels = detect_restrictions(payload)
    restriction_map = payload.restrictions.model_dump()
    restriction_map["fragment_hint"] = "fragment_effective" in labels

    probes = payload.probes or [
        ProtocolProbe(protocol=protocol, transport=transport, ok=True) for protocol, transport in DEFAULT_PROBES
    ]
    scored = [(probe, score_probe(probe, restriction_map)) for probe in probes]
    scored.sort(key=lambda item: item[1], reverse=True)
    best_probe, best_score = scored[0]

    if best_score <= 0:
        # Nothing worked: fall back to the transport that survives the restrictions best
        fallback = ("vless", "reality") if restriction_map.get("udp_blocked") else ("hysteria2", "udp")
        best_probe = ProtocolProbe(protocol=fallback[0], transport=fallback[1], ok=True)
        best_score = 35.0

    day_ago = dt.now(UTC) - td(hours=24)
    tests_today = (
        await db.execute(
            select(func.count(SmartConnectionTest.id)).where(
                SmartConnectionTest.profile_id == profile.id,
                SmartConnectionTest.created_at >= day_ago,
            )
        )
    ).scalar() or 0
    if tests_today >= settings.max_tests_per_day:
        raise SmartConnectionError("Daily smart-connection test limit reached", status_code=429)

    salt = settings.uniqueness_salt or str(await get_secret_key())
    scenario = _scenario(payload, labels)
    seed_material = f"{salt}|{scenario}|{profile.session_token}".encode()

    recipe = await _unique_recipe(
        db,
        seed_material=seed_material,
        salt=salt,
        protocol=best_probe.protocol,
        transport=best_probe.transport,
        score=best_score,
        scenario=scenario,
        name=f"{best_probe.protocol}-{best_probe.transport}",
    )

    alternatives: list[RecipeResponse] = []
    for index, (probe, probe_score) in enumerate(scored[1:4], start=1):
        if probe_score <= 0:
            continue
        alternative = await _unique_recipe(
            db,
            seed_material=seed_material + f"|alt{index}".encode(),
            salt=salt,
            protocol=probe.protocol,
            transport=probe.transport,
            score=probe_score,
            scenario=f"{scenario}|alt{index}",
            name=f"{probe.protocol}-{probe.transport}",
        )
        alternatives.append(RecipeResponse.model_validate(alternative))

    test = SmartConnectionTest(
        profile_id=profile.id,
        score=best_score,
        latency_ms=payload.latency_ms or best_probe.latency_ms,
        jitter_ms=payload.jitter_ms,
        packet_loss=payload.packet_loss if payload.packet_loss is not None else best_probe.packet_loss,
        throughput_kbps=payload.throughput_kbps or best_probe.throughput_kbps,
        probes=[probe.model_dump() for probe in payload.probes],
        ip_hash=None,
        notes=payload.notes,
    )
    db.add(test)

    profile.network = payload.network.model_dump()
    profile.restrictions = restriction_map
    profile.device = payload.device.model_dump()
    profile.score = round(best_score, 2)
    profile.best_transport = best_probe.transport
    profile.last_test_at = dt.now(UTC)
    profile.recommended_recipe_id = recipe.id

    recipe.usage_count += 1
    await db.commit()
    await db.refresh(test)
    await db.refresh(recipe)
    await db.refresh(profile)

    logger.info(
        f"Smart connection test for profile {profile.id}: {best_probe.protocol}/{best_probe.transport} "
        f"score={round(best_score, 1)}"
    )
    return SmartTestResponse(
        profile_token=profile.session_token,
        test_id=test.id,
        score=round(best_score, 2),
        grade=_grade(best_score),
        best_transport=best_probe.transport,
        recommended=RecipeResponse.model_validate(recipe),
        alternatives=alternatives,
        explanation=_explain(labels, _recipe_dict(recipe), best_score),
        client_snippet=_client_snippet(_recipe_dict(recipe)),
        restrictions_detected=labels,
    )


def _recipe_dict(recipe: ConfigRecipe) -> dict[str, Any]:
    return {
        "protocol": recipe.protocol,
        "transport": recipe.transport,
        "port": recipe.port,
        "alpn": recipe.alpn,
        "fragment": recipe.fragment,
        "noise": recipe.noise,
        "mux": recipe.mux,
        "extra": recipe.extra or {},
        "score": recipe.score,
    }


async def list_profiles(db: AsyncSession, *, limit: int = 50) -> list[SmartConnectionProfile]:
    return list(
        (
            await db.execute(
                select(SmartConnectionProfile).order_by(SmartConnectionProfile.id.desc()).limit(min(limit, 200))
            )
        )
        .scalars()
        .all()
    )


async def latest_test(db: AsyncSession, profile_id: int) -> SmartConnectionTest | None:
    return (
        await db.execute(
            select(SmartConnectionTest)
            .where(SmartConnectionTest.profile_id == profile_id)
            .order_by(SmartConnectionTest.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def recipe_for_profile(db: AsyncSession, profile: SmartConnectionProfile) -> ConfigRecipe | None:
    if profile.recommended_recipe_id is None:
        return None
    return (
        await db.execute(select(ConfigRecipe).where(ConfigRecipe.id == profile.recommended_recipe_id))
    ).scalar_one_or_none()
