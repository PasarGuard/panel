from __future__ import annotations

import time
from contextvars import ContextVar

from opentelemetry import metrics, trace

_meter = metrics.get_meter("pasarguard")
_phase_duration = _meter.create_histogram("pasarguard.phase.duration", unit="ms")
_request_duration = _meter.create_histogram("pasarguard.http.duration", unit="ms")
skipped_usage_jobs = _meter.create_counter("pasarguard.usage.skipped")
_phases: ContextVar[dict[str, float] | None] = ContextVar("request_performance_phases", default=None)


def start_request_phases() -> None:
    _phases.set({})


def record_phase(name: str, duration_ms: float) -> None:
    _phase_duration.record(duration_ms, {"phase": name})
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attribute(f"pasarguard.{name}.ms", round(duration_ms, 2))
    phases = _phases.get()
    if phases is not None:
        phases[name] = round(duration_ms, 2)


def record_http_duration(route: str, status: int, duration_ms: float) -> None:
    # Only route templates are allowed here. Never use raw URLs or query strings.
    _request_duration.record(duration_ms, {"http.route": route, "http.response.status_code": status})


def request_phases() -> dict[str, float]:
    return dict(_phases.get() or {})


class phase:
    def __init__(self, name: str):
        self.name = name
        self.started = 0.0

    def __enter__(self):
        self.started = time.perf_counter()
        return self

    def __exit__(self, *_exc):
        record_phase(self.name, (time.perf_counter() - self.started) * 1000)
        return False
