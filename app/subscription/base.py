import base64
import hashlib
import json
import re
from collections.abc import Iterable
from enum import Enum
from io import BytesIO
from random import choice
from typing import Any, Literal
from urllib.parse import quote, urlencode

from app.models.subscription import SubscriptionInboundData, XHTTPTransportConfig

from .share_links import SHARE_LINK_ERRORS, parse_share_link

SHADOWSOCKS_IETF_METHODS = {
    "chacha20-poly1305": "chacha20-ietf-poly1305",
    "xchacha20-poly1305": "xchacha20-ietf-poly1305",
}


def normalize_and_remove_none_values(data: dict) -> dict:
    """
    Clean dictionary by removing None, empty strings, and 0 values.
    Converts Enum values and recursively cleans nested dictionaries and lists.

    Args:
        data: Input dictionary to clean

    Returns:
        Cleaned dictionary with empty values removed
    """
    if not isinstance(data, dict):
        return data

    def clean_list(lst: list) -> list:
        new_list = []
        for item in lst:
            if item not in (None, ""):
                if isinstance(item, dict):
                    if cleaned_dict := clean_dict(item):
                        new_list.append(cleaned_dict)
                elif isinstance(item, list):
                    new_list.append(clean_list(item))
                elif isinstance(item, Enum):
                    new_list.append(item.value)
                else:
                    new_list.append(item)
        return new_list

    def clean_dict(d: dict) -> dict:
        new_dict = {}
        for k, v in d.items():
            if v not in (None, "", 0, []):
                if isinstance(v, dict):
                    if cleaned_dict := clean_dict(v):
                        new_dict[k] = cleaned_dict
                elif isinstance(v, list):
                    new_dict[k] = clean_list(v)
                elif isinstance(v, Enum):
                    new_dict[k] = v.value
                else:
                    new_dict[k] = v
        return new_dict

    return clean_dict(data)


def dumps_compact(obj: Any) -> str:
    """JSON for clients: no pretty-print whitespace."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


_JSON_BATCH_SIZE = 128


def _write_json_array(output: BytesIO, items: list) -> None:
    if len(items) <= _JSON_BATCH_SIZE:
        output.write(dumps_compact(items).encode("utf-8"))
        return

    output.write(b"[")
    for offset in range(0, len(items), _JSON_BATCH_SIZE):
        if offset:
            output.write(b",")
        # Keep the existing JSON encoder and strip only the outer brackets of each batch.
        batch = dumps_compact(items[offset : offset + _JSON_BATCH_SIZE]).encode("utf-8")
        with memoryview(batch)[1:-1] as contents:
            output.write(contents)
    output.write(b"]")


def dumps_compact_bytes(obj: list | dict[str, Any]) -> bytes:
    """Serialize a subscription document without joining its large arrays as text."""
    if isinstance(obj, list) and len(obj) <= _JSON_BATCH_SIZE:
        return dumps_compact(obj).encode("utf-8")
    if isinstance(obj, dict) and not any(
        isinstance(value, list) and len(value) > _JSON_BATCH_SIZE for value in obj.values()
    ):
        return dumps_compact(obj).encode("utf-8")

    with BytesIO() as output:
        if isinstance(obj, list):
            _write_json_array(output, obj)
        else:
            output.write(b"{")
            for index, (key, value) in enumerate(obj.items()):
                if index:
                    output.write(b",")
                output.write(dumps_compact(key).encode("utf-8"))
                output.write(b":")
                if isinstance(value, list):
                    _write_json_array(output, value)
                else:
                    output.write(dumps_compact(value).encode("utf-8"))
            output.write(b"}")
        return output.getvalue()


def uri_host(address: str) -> str:
    """The address as the host of a URI, where an IPv6 address needs brackets."""
    return f"[{address}]" if ":" in address and not address.startswith("[") else address


class BaseSubscription:
    def __init__(
        self,
        user_agent_template_content: str | None = None,
        grpc_user_agent_template_content: str | None = None,
    ):
        self.proxy_remarks = []
        user_agent_data = json.loads(user_agent_template_content) if user_agent_template_content else {}
        if "list" in user_agent_data and isinstance(user_agent_data["list"], list):
            self.user_agent_list = user_agent_data["list"]
        else:
            self.user_agent_list = []

        grpc_user_agent_data = json.loads(grpc_user_agent_template_content) if grpc_user_agent_template_content else {}

        if "list" in grpc_user_agent_data and isinstance(grpc_user_agent_data["list"], list):
            self.grpc_user_agent_data = grpc_user_agent_data["list"]
        else:
            self.grpc_user_agent_data = []

        del user_agent_data, grpc_user_agent_data

    @staticmethod
    def _select_port(port: int | str | list[int]) -> int:
        """Select a random port if multiple are provided"""
        if isinstance(port, list):
            return choice(port) if port else 0
        if isinstance(port, str):
            ports = port.split(",")
            return int(choice(ports))
        return port

    @staticmethod
    def _parse_wireguard_reserved(reserved: str | None) -> list[int] | None:
        """Parse WireGuard reserved bytes from common persisted string formats."""
        if not reserved:
            return None

        raw = reserved.strip()
        if not raw:
            return None

        if raw.startswith("[") and raw.endswith("]"):
            raw = raw[1:-1]

        values: list[int] = []
        for part in raw.split(","):
            piece = part.strip()
            if not piece:
                continue
            try:
                values.append(int(piece))
            except ValueError:
                return None

        return values or None

    def _xhttp_extra(self, config: XHTTPTransportConfig) -> dict:
        extra = {
            "scMaxEachPostBytes": config.sc_max_each_post_bytes,
            "scMinPostsIntervalMs": config.sc_min_posts_interval_ms,
            "xPaddingBytes": config.x_padding_bytes,
            "xPaddingObfsMode": config.x_padding_obfs_mode,
            "xPaddingKey": config.x_padding_key,
            "xPaddingHeader": config.x_padding_header,
            "xPaddingPlacement": config.x_padding_placement,
            "xPaddingMethod": config.x_padding_method,
            "uplinkHTTPMethod": config.uplink_http_method,
            "sessionIDPlacement": config.session_placement,
            "sessionIDKey": config.session_key,
            "sessionIDTable": config.session_id_table,
            "sessionIDLength": config.session_id_length,
            "seqPlacement": config.seq_placement,
            "seqKey": config.seq_key,
            "uplinkDataPlacement": config.uplink_data_placement,
            "uplinkDataKey": config.uplink_data_key,
            "uplinkChunkSize": config.uplink_chunk_size,
            "noGRPCHeader": config.no_grpc_header,
            "xmux": config.xmux,
            "headers": dict(config.http_headers) if config.http_headers else {},
        }

        if config.random_user_agent:
            if config.mode in ("stream-one", "stream-up") and not config.no_grpc_header:
                extra["headers"]["User-Agent"] = choice(self.grpc_user_agent_data)
            else:
                extra["headers"]["User-Agent"] = choice(self.user_agent_list)

        return extra

    def add_share_links(self, links: Iterable[str]):
        """Add each vmess, vless, trojan or shadowsocks share link in ``links`` through ``add``, like a host.

        A link of another scheme or transport, one that does not parse, and one with xHTTP extra
        (only the Xray JSON format carries it) are skipped.
        """
        for link in links:
            try:
                parsed = parse_share_link(link)
                if parsed is None:
                    continue
                remark, inbound, settings, xhttp_extra = parsed
                if xhttp_extra:
                    continue
                self.add(remark=remark, address=inbound.address, inbound=inbound, settings=settings)
            except SHARE_LINK_ERRORS:
                continue

    def _remark_validation(self, remark):
        if remark not in self.proxy_remarks:
            return remark
        c = 2
        while True:
            new = f"{remark} ({c})"
            if new not in self.proxy_remarks:
                return new
            c += 1

    @staticmethod
    def _normalize_and_remove_none_values(data: dict) -> dict:
        return normalize_and_remove_none_values(data)

    def snake_to_camel(self, snake_str):
        return re.sub(r"_([a-z])", lambda match: match.group(1).upper(), snake_str)

    @staticmethod
    def get_grpc_gun(path: str) -> str:
        """Extract gRPC gun service name from path"""
        if not path.startswith("/"):
            return path

        servicename = path.rsplit("/", 1)[0]
        streamname = path.rsplit("/", 1)[1].split("|")[0]

        if streamname == "Tun":
            return servicename[1:]

        return f"{servicename}/{streamname}"

    @staticmethod
    def get_grpc_multi(path: str) -> str:
        """Extract gRPC multi service name from path"""
        if not path.startswith("/") or "|" not in path.rsplit("/", 1)[1]:
            # Already a client-side service name, such as one read from a share link
            return path

        servicename = path.rsplit("/", 1)[0]
        streamname = path.rsplit("/", 1)[1].split("|")[1]

        return f"{servicename}/{streamname}"

    @staticmethod
    def ensure_base64_password(password: str, method: str) -> str:
        """
        Ensure password is base64 encoded with correct length for the method:
        - aes-128-gcm: 16 bytes key (22 chars in base64)
        - aes-256-gcm and chacha20-poly1305: 32 bytes key (44 chars in base64)
        """
        try:
            # Check if it's already a valid base64 string
            decoded_bytes = base64.b64decode(password)
            # Check if length is appropriate
            if ("aes-128-gcm" in method and len(decoded_bytes) == 16) or (
                ("aes-256-gcm" in method or "chacha20-poly1305" in method) and len(decoded_bytes) == 32
            ):
                # Already correct length
                return password
        except Exception:
            # Not a valid base64 string
            pass

        # Hash the password to get a consistent byte array
        hash_bytes = hashlib.sha256(password.encode("utf-8")).digest()

        if "aes-128-gcm" in method:
            key_bytes = hash_bytes[:16]  # First 16 bytes for AES-128
        else:
            key_bytes = hash_bytes[:32]  # First 32 bytes for AES-256 or ChaCha20

        return base64.b64encode(key_bytes).decode("ascii")

    @staticmethod
    def password_to_2022(inbound_password: str, user_password: str, method: str) -> str:
        """
        Convert a password to the format required for 2022-blake3 methods,
        ensuring correct key length.
        """
        base64_string = BaseSubscription.ensure_base64_password(user_password, method)
        return f"{inbound_password}:{base64_string}"

    @staticmethod
    def shadowsocks_credentials(inbound: SubscriptionInboundData, user_password: str) -> tuple[str, str]:
        password = user_password
        if inbound.is_2022:
            password = BaseSubscription.password_to_2022(inbound.password, user_password, inbound.method)
        return inbound.method, password

    @staticmethod
    def vless_route(uuid: str, route: str) -> str:
        """
        Replace a third part of a UUID with a custom value.

        Args:
            uuid: The UUID as a string or uuid.UUID object
            route: The value to replace the third part

        Returns:
            The modified UUID as a string with vless route

        Example:
            >>> original = "c90cff8e-d651-414e-8e83-1a187622d957"
            >>> result = vless_route(original, "9999")
            >>> print(result)
            "c90cff8e-d651-9999-8e83-1a187622d957"
        """

        parts = uuid.split("-")
        parts[2] = route
        return "-".join(parts)

    def _get_hysteria_data_from_finalmask(self, finalmask: dict | None) -> tuple[Any | Literal[""], Any | dict]:
        """Extract Hysteria obfuscation password and QUIC parameters from finalmask"""

        if finalmask is None:
            finalmask = {}
        obfs_password = ""
        # A core config may hold explicit nulls, so read optional sections with "or"
        quic_params: dict = finalmask.get("quicParams") or {}
        if udp := finalmask.get("udp"):
            for i in udp:
                if i.get("type") == "salamander":
                    obfs_password = (i.get("settings") or {}).get("password")
                    break

        return obfs_password, quic_params

    @staticmethod
    def _shadowsocks_http_obfs_host(inbound: SubscriptionInboundData) -> str | None:
        """Return the HTTP obfuscation host for Shadowsocks TCP inbounds."""
        transport = inbound.transport_config
        if inbound.network not in ("tcp", "raw") or getattr(transport, "header_type", "none") != "http":
            return None

        host = transport.host
        if isinstance(host, list):
            host = host[0] if host else ""
        return host or ""

    def _build_wireguard_components(
        self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict
    ) -> dict | None:
        private_key = settings.get("private_key", "")
        peer_ips = list(settings.get("peer_ips") or [])
        public_key = inbound.wireguard_public_key
        if not private_key or not peer_ips or not public_key:
            return None

        validated_remark = self._remark_validation(remark)
        self.proxy_remarks.append(validated_remark)

        payload = {
            "publickey": public_key,
            "address": ",".join(peer_ips),
        }

        if inbound.wireguard_mtu:
            payload["mtu"] = inbound.wireguard_mtu
        if inbound.wireguard_allowed_ips:
            payload["allowedips"] = ",".join(inbound.wireguard_allowed_ips)
        if inbound.wireguard_keepalive:
            payload["keepalive"] = inbound.wireguard_keepalive
        if inbound.wireguard_reserved:
            payload["reserved"] = inbound.wireguard_reserved
        if inbound.wireguard_dns:
            payload["dns"] = ",".join(inbound.wireguard_dns)
        if inbound.wireguard_pre_shared_key:
            payload["presharedkey"] = inbound.wireguard_pre_shared_key
        if inbound.finalmask_link:
            payload["fm"] = inbound.finalmask_link

        payload = self._normalize_and_remove_none_values(payload)
        uri_payload = dict(payload)

        return {
            "remark": validated_remark,
            "private_key": private_key,
            "peer_ips": peer_ips,
            "payload": payload,
            "uri": (
                f"wireguard://{quote(private_key, safe='')}@{uri_host(address)}:{inbound.port}/"
                f"?{urlencode(uri_payload, quote_via=quote)}#{quote(validated_remark)}"
            ),
        }
