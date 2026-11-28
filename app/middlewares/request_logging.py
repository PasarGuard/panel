import logging
import ipaddress
from time import perf_counter

from h11 import LocalProtocolError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.utils.performance import request_phases, start_request_phases


def _safe_path_for_log(scope: Scope) -> str:
    # Query strings can carry OAuth codes/state, one-time tickets, or credentials.
    return str(scope.get("path", ""))


def _client_family_for_log(scope: Scope) -> str:
    """Keep only address family in access logs; raw client IPs are not needed there."""
    client = scope.get("client")
    if not client:
        return "unknown"
    try:
        return "IPv4" if ipaddress.ip_address(client[0]).version == 4 else "IPv6"
    except ValueError:
        return "unknown"


class RequestProcessTimeLoggingMiddleware:
    def __init__(self, app: ASGIApp, access_logger: logging.Logger):
        self.app = app
        self.access_logger = access_logger

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start_time = perf_counter()
        start_request_phases()
        status_code = 500
        connection_closed = False

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, connection_closed
            if connection_closed:
                return

            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))

            try:
                await send(message)
            except LocalProtocolError as exc:
                # Connection has already transitioned to MUST_CLOSE.
                if "MUST_CLOSE" in str(exc):
                    connection_closed = True
                    return
                raise

        try:
            await self.app(scope, receive, send_wrapper)
        except LocalProtocolError as exc:
            if "MUST_CLOSE" not in str(exc):
                raise
        finally:
            process_time_ms = (perf_counter() - start_time) * 1000
            path = _safe_path_for_log(scope)
            http_version = scope.get("http_version", "1.1")
            client_addr = _client_family_for_log(scope)
            method = scope.get("method", "-")

            self.access_logger.info(
                '%s - "%s %s HTTP/%s" %d',
                client_addr,
                method,
                path,
                http_version,
                status_code,
                extra={"process_time": f"{process_time_ms:.2f}ms"},
            )
            phases = request_phases()
            if phases:
                self.access_logger.info("request phases: %s", phases)
