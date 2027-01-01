import ipaddress
from random import choice
from typing import ClassVar

from pydantic import BaseModel

from app.models.subscription import (
    GRPCTransportConfig,
    SubscriptionInboundData,
    TCPTransportConfig,
    TLSConfig,
    WebSocketTransportConfig,
    XHTTPTransportConfig,
)
from app.templates import render_template_string

from . import BaseSubscription
from .base import SHADOWSOCKS_IETF_METHODS


class ClashConfiguration(BaseSubscription):
    def __init__(
        self,
        clash_template_content: str | None = None,
        user_agent_template_content: str | None = None,
        grpc_user_agent_template_content: str | None = None,
    ):
        super().__init__(
            user_agent_template_content=user_agent_template_content,
            grpc_user_agent_template_content=grpc_user_agent_template_content,
        )
        self.clash_template_content = clash_template_content
        self.data = {
            "proxies": [],
            "proxy-groups": [],
            # Some clients rely on "rules" option and will fail without it.
            "rules": [],
        }

        # Registry for transport config builders
        self.transport_handlers = {
            "http": self._transport_http,
            "h2": self._transport_h2,
            "ws": self._transport_ws,
            "httpupgrade": self._transport_ws,
            "grpc": self._transport_grpc,
            "gun": self._transport_grpc,
            "tcp": self._transport_tcp,
            "raw": self._transport_tcp,
            "xhttp": self._transport_xhttp,
            "splithttp": self._transport_xhttp,
        }

        # Registry for protocol builders
        self.protocol_handlers = {
            "vmess": self._build_vmess,
            "trojan": self._build_trojan,
            "shadowsocks": self._build_shadowsocks,
            "wireguard": self._build_wireguard,
        }

    def render(self):
        # An empty group (`proxies:` -> null) makes Mihomo/Clash reject the whole profile;
        # the built-in DIRECT policy keeps it loadable when the user has no usable host.
        return render_template_string(
            self.clash_template_content,
            {"conf": self.data, "proxy_remarks": self.proxy_remarks or ["DIRECT"]},
        )

    def __str__(self) -> str:
        return self.render()

    def __repr__(self) -> str:
        return self.render()

    def _transport_http(self, config: TCPTransportConfig, path: str, random_user_agent: bool = False):
        """Build HTTP transport config (http-opts: method string, path and every header value are lists)"""
        host = config.host if isinstance(config.host, str) else ""
        request = config.request or {}

        def as_list(value) -> list[str]:
            return [str(item) for item in value] if isinstance(value, list) else [str(value)]

        headers = {name: as_list(value) for name, value in (request.get("headers") or {}).items()}
        if host:
            headers = {k: v for k, v in headers.items() if k.lower() != "host"}
            headers["Host"] = [host]
        if random_user_agent:
            headers = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
            headers["User-Agent"] = [choice(self.user_agent_list)]

        request_path = request.get("path")
        result = {
            "method": request.get("method"),
            "path": [path] if path else (as_list(request_path) if request_path else None),
            "headers": headers,
        }
        return self._normalize_and_remove_none_values(result)

    def _transport_ws(
        self, config: WebSocketTransportConfig, path: str, is_httpupgrade: bool = False, random_user_agent: bool = False
    ):
        """Build WebSocket/HTTPUpgrade transport config"""
        host = config.host if isinstance(config.host, str) else ""

        # Parse early data from path
        max_early_data = None
        early_data_header_name = ""
        if "?ed=" in path:
            path, ed_value = path.split("?ed=")
            (max_early_data,) = ed_value.split("/")
            max_early_data = int(max_early_data)
            early_data_header_name = "Sec-WebSocket-Protocol"

        http_headers = dict(config.http_headers or {})
        if host:
            http_headers = {k: v for k, v in http_headers.items() if k not in ("Host", "host")}
            http_headers["Host"] = host

        result = {
            "path": path,
            "headers": http_headers,
            "v2ray-http-upgrade": is_httpupgrade,
            "v2ray-http-upgrade-fast-open": is_httpupgrade,
            "max-early-data": max_early_data if max_early_data and not is_httpupgrade else None,
            "early-data-header-name": early_data_header_name if max_early_data and not is_httpupgrade else None,
        }
        if random_user_agent:
            result["headers"]["User-Agent"] = choice(self.user_agent_list)

        return self._normalize_and_remove_none_values(result)

    def _transport_grpc(self, config: GRPCTransportConfig, path: str):
        """Build gRPC transport config"""
        path = self.get_grpc_gun(path)
        result = {"grpc-service-name": path}
        return self._normalize_and_remove_none_values(result)

    def _transport_h2(self, config: TCPTransportConfig, path: str):
        """Build HTTP/2 transport config"""
        host = config.host if isinstance(config.host, str) else ""
        result = {
            "path": path,
            "host": [host] if host else None,
        }
        return self._normalize_and_remove_none_values(result)

    def _transport_tcp(self, config: TCPTransportConfig, path: str):
        """Build TCP transport config"""
        host = config.host if isinstance(config.host, str) else ""
        http_headers = config.http_headers or {}
        result = {
            "path": [path] if path else None,
            "headers": {**http_headers, "Host": host} if http_headers else {"Host": host},
        }
        return self._normalize_and_remove_none_values(result)

    def _transport_xhttp(self, config: XHTTPTransportConfig, path: str, random_user_agent: bool = False):
        """Build XHTTP transport config for Clash Meta"""
        host = self._select_host(config.host)
        http_headers = {k: v for k, v in (config.http_headers or {}).items() if k not in ("Host", "host")}

        result = {
            "path": path or "/",
            "host": host,
            "mode": config.mode or "auto",
            "headers": http_headers if http_headers else None,
            "no-grpc-header": config.no_grpc_header,
            "x-padding-bytes": config.x_padding_bytes,
            "x-padding-obfs-mode": config.x_padding_obfs_mode,
            "x-padding-key": config.x_padding_key,
            "x-padding-header": config.x_padding_header,
            "x-padding-placement": config.x_padding_placement,
            "x-padding-method": config.x_padding_method,
            "uplink-http-method": config.uplink_http_method,
            "session-placement": config.session_placement,
            "session-key": config.session_key,
            "seq-placement": config.seq_placement,
            "seq-key": config.seq_key,
            "uplink-data-placement": config.uplink_data_placement,
            "uplink-data-key": config.uplink_data_key,
            "uplink-chunk-size": config.uplink_chunk_size,
            "sc-max-each-post-bytes": config.sc_max_each_post_bytes,
            "sc-min-posts-interval-ms": config.sc_min_posts_interval_ms,
            "reuse-settings": self._mihomo_reuse_settings(config.xmux),
            "download-settings": self._mihomo_download_settings(config.download_settings),
            **self._mihomo_session_id_opts(config.session_id_table, config.session_id_length),
        }

        if random_user_agent:
            headers = result.get("headers") or {}
            user_agents = (
                self.grpc_user_agent_data
                if config.mode in ("stream-one", "stream-up") and not config.no_grpc_header
                else self.user_agent_list
            )
            if user_agents:
                headers["User-Agent"] = choice(user_agents)
                result["headers"] = headers

        return self._normalize_mihomo_xhttp_opts(result)

    # Named tables from Mihomo transport/xhttp/config.go (predefinedTable); any other value is the literal charset.
    _MIHOMO_SESSION_TABLES: ClassVar[dict[str, str]] = {
        "ALPHABET": "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "Alphabet": "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
        "BASE36": "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "Base62": "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
        "HEX": "0123456789ABCDEF",
        "alphabet": "abcdefghijklmnopqrstuvwxyz",
        "base36": "0123456789abcdefghijklmnopqrstuvwxyz",
        "hex": "0123456789abcdef",
        "number": "0123456789",
    }

    @classmethod
    def _mihomo_session_id_opts(cls, table: str | None, length: str | int | None) -> dict:
        """Map sessionIDTable/sessionIDLength to Mihomo's session-table/session-length.

        Mihomo rejects the whole profile when the pair is unusable, so emit the keys only when
        they pass the same checks as Config.GetGenerateSessionID in transport/xhttp/config.go.
        """
        # "" keeps Mihomo's default hex id; "uuid" is a Mihomo-only keyword, not the charset Xray would use.
        if not table or table == "uuid":
            return {}
        length = None if length is None else str(length).strip()

        charset = cls._MIHOMO_SESSION_TABLES.get(table, table)
        if any(ord(char) >= 0x80 for char in charset):
            return {}

        # ParseRange(session-length, "16-32"): "N" or "MIN-MAX", 0 <= MIN <= MAX.
        parts = [part.strip() for part in (length or "16-32").split("-")]
        if not all(part.isascii() and part.isdigit() for part in parts):
            return {}
        parts = [int(part) for part in parts]
        if len(parts) == 1:
            parts = parts * 2
        if len(parts) != 2:
            return {}
        min_length, max_length = parts
        # An absurd length only makes Mihomo overflow or stall while it sizes the id space.
        if min_length <= 0 or max_length < min_length or max_length > 1024:
            return {}

        # roomSize(len(table), min, max) = sum(len(table) ** k) must reach 2 << 30.
        threshold = 2 << 30
        size = len(charset)
        if size == 1:
            room = max_length - min_length + 1
        elif size >= 2 and max_length >= threshold.bit_length():
            room = threshold  # size ** max_length alone is already at least 2 ** 31
        else:
            room = sum(size**k for k in range(min_length, max_length + 1))
        if room < threshold:
            return {}

        return {"session-table": table, "session-length": length or None}

    @staticmethod
    def _select_host(host: list[str] | str) -> str:
        if isinstance(host, str):
            return host
        if host:
            return host[0]
        return ""

    @staticmethod
    def _mihomo_reality_opts(public_key: str, short_id: str | None) -> dict:
        # Mihomo strips the hybrid key share by default, independently of mldsa65Verify.
        return {"public-key": public_key, "short-id": short_id or "", "support-x25519mlkem768": True}

    def _mihomo_download_settings(self, download_settings: SubscriptionInboundData | dict | None) -> dict | None:
        if isinstance(download_settings, SubscriptionInboundData):
            return self._mihomo_download_settings_from_inbound(download_settings)

        if isinstance(download_settings, dict):
            if "streamSettings" in download_settings or "address" in download_settings:
                return self._mihomo_download_settings_from_xray(download_settings)
            return self._normalize_mihomo_xhttp_opts(download_settings)

        return None

    def _mihomo_download_settings_from_xray(self, download_settings: dict) -> dict:
        stream_settings = download_settings.get("streamSettings") or {}
        if not isinstance(stream_settings, dict):
            stream_settings = {}

        xhttp_settings = download_settings.get("xhttpSettings") or stream_settings.get("xhttpSettings") or {}
        if not isinstance(xhttp_settings, dict):
            xhttp_settings = {}

        extra = xhttp_settings.get("extra") or {}
        if not isinstance(extra, dict):
            extra = {}

        security = download_settings.get("security") or stream_settings.get("security")
        tls_settings = download_settings.get(f"{security}Settings") or stream_settings.get(f"{security}Settings") or {}
        if not isinstance(tls_settings, dict):
            tls_settings = {}

        result = {
            "path": xhttp_settings.get("path"),
            "host": xhttp_settings.get("host"),
            "headers": self._mihomo_http_headers(extra.get("headers")),
            "reuse-settings": self._mihomo_reuse_settings(extra.get("xmux")),
            "server": self._clash_server(download_settings.get("address")),
            "port": self._select_port(download_settings.get("port")),
            "tls": True if security and security != "none" else None,
            "alpn": tls_settings.get("alpn"),
            "skip-cert-verify": tls_settings.get("allowInsecure"),
            "servername": tls_settings.get("serverName"),
            "client-fingerprint": self._mihomo_client_fingerprint(tls_settings.get("fingerprint")),
            "reality-opts": self._mihomo_reality_opts(tls_settings["publicKey"], tls_settings.get("shortId"))
            if security == "reality" and tls_settings.get("publicKey")
            else None,
        }

        return self._normalize_mihomo_xhttp_opts(result)

    def _mihomo_download_settings_from_inbound(self, inbound: SubscriptionInboundData) -> dict:
        transport_config = inbound.transport_config
        result = {
            "server": self._clash_server(self._select_address(inbound.address)),
            "port": self._select_port(inbound.port),
        }

        if inbound.network in ("xhttp", "splithttp") and isinstance(transport_config, XHTTPTransportConfig):
            result.update(
                {
                    "path": transport_config.path or "/",
                    "host": self._select_host(transport_config.host),
                    "headers": self._mihomo_http_headers(transport_config.http_headers),
                    "reuse-settings": self._mihomo_reuse_settings(transport_config.xmux),
                }
            )

        self._apply_mihomo_download_tls(result, inbound.tls_config)

        return self._normalize_mihomo_xhttp_opts(result)

    @staticmethod
    def _mihomo_http_headers(headers: dict | None) -> dict | None:
        if not headers:
            return None

        filtered_headers = {k: v for k, v in headers.items() if k not in ("Host", "host")}
        return filtered_headers or None

    @staticmethod
    def _select_address(address: list[str] | str) -> str:
        if isinstance(address, str):
            return address
        if address:
            return address[0]
        return ""

    @staticmethod
    def _clash_server(address):
        # Links need "[2001:db8::1]", but Mihomo joins server and port itself
        # (net.JoinHostPort), so a bracketed value becomes "[[...]]:port" and fails.
        if isinstance(address, str) and len(address) > 1 and address.startswith("[") and address.endswith("]"):
            return address[1:-1]
        return address

    @staticmethod
    def _mihomo_client_fingerprint(fingerprint: str | None) -> str | None:
        # Mihomo's names are in component/tls/utls.go; unknown names silently disable uTLS,
        # and REALITY nodes then refuse to start.
        return {"unsafe": "chrome", "randomizednoalpn": "random"}.get(fingerprint, fingerprint)

    def _apply_mihomo_download_tls(self, node: dict, tls_config: TLSConfig):
        if not tls_config.tls:
            return

        node["tls"] = True
        sni = tls_config.sni if isinstance(tls_config.sni, str) else (tls_config.sni[0] if tls_config.sni else "")
        node["servername"] = sni

        if tls_config.alpn_list:
            node["alpn"] = tls_config.alpn_list

        node["skip-cert-verify"] = tls_config.allowinsecure

        if tls_config.fingerprint:
            node["client-fingerprint"] = self._mihomo_client_fingerprint(tls_config.fingerprint)

        if tls_config.tls == "reality" and tls_config.reality_public_key:
            node["reality-opts"] = self._mihomo_reality_opts(tls_config.reality_public_key, tls_config.reality_short_id)

        self._apply_mihomo_ech(node, tls_config)

    @staticmethod
    def _apply_mihomo_ech(node: dict, tls_config: TLSConfig):
        """Apply Mihomo ECH settings without reusing Xray's incompatible ECH value."""
        if not (tls_config.mihomo_ech_config or tls_config.mihomo_ech_query_server_name):
            return

        node["ech-opts"] = {
            "enable": True,
            **({"config": tls_config.mihomo_ech_config} if tls_config.mihomo_ech_config else {}),
            **(
                {"query-server-name": tls_config.mihomo_ech_query_server_name}
                if tls_config.mihomo_ech_query_server_name
                else {}
            ),
        }

    @staticmethod
    def _mihomo_reuse_settings(xmux: dict | BaseModel | None) -> dict | None:
        """Convert Xray XMUX settings to Mihomo reuse-settings."""
        if not xmux:
            return None

        if isinstance(xmux, BaseModel):
            xmux = xmux.model_dump(by_alias=True, exclude_none=True)

        key_map = {
            "maxConcurrency": "max-concurrency",
            "max_concurrency": "max-concurrency",
            "maxConnections": "max-connections",
            "max_connections": "max-connections",
            "cMaxReuseTimes": "c-max-reuse-times",
            "c_max_reuse_times": "c-max-reuse-times",
            "hMaxRequestTimes": "h-max-request-times",
            "h_max_request_times": "h-max-request-times",
            "hMaxReusableSecs": "h-max-reusable-secs",
            "h_max_reusable_secs": "h-max-reusable-secs",
            "hKeepAlivePeriod": "h-keep-alive-period",
            "h_keep_alive_period": "h-keep-alive-period",
        }
        result = {key_map.get(key, key): value for key, value in xmux.items()}

        return ClashConfiguration._normalize_mihomo_xhttp_opts(result)

    @staticmethod
    def _normalize_mihomo_xhttp_opts(data: dict) -> dict:
        """Remove empty values while preserving explicit False and 0 values supported by Mihomo."""

        def clean_dict(value: dict) -> dict:
            cleaned = {}
            for key, item in value.items():
                if item is None or item == "":
                    continue
                if key == "headers" and isinstance(item, dict):
                    headers = {
                        header_key: header_value
                        for header_key, header_value in item.items()
                        if header_value is not None
                    }
                    if headers:
                        cleaned[key] = headers
                    continue
                if isinstance(item, dict):
                    nested = clean_dict(item)
                    if nested:
                        cleaned[key] = nested
                    continue
                if isinstance(item, BaseModel):
                    item = item.model_dump(by_alias=True, exclude_none=True)
                cleaned[key] = item
            return cleaned

        return clean_dict(data)

    def _apply_tls(self, node: dict, tls_config: TLSConfig, protocol: str):
        """Apply TLS settings to node"""
        if not tls_config.tls:
            return

        node["tls"] = True
        sni = tls_config.sni if isinstance(tls_config.sni, str) else ""

        if protocol in ("trojan", "hysteria"):
            node["sni"] = sni
        else:
            node["servername"] = sni

        if tls_config.alpn_list:
            node["alpn"] = tls_config.alpn_list

        if tls_config.allowinsecure:
            node["skip-cert-verify"] = tls_config.allowinsecure

    def _apply_transport(
        self, node: dict, inbound: SubscriptionInboundData, path: str, random_user_agent: bool = False
    ):
        """Apply transport settings using registry"""
        network = inbound.network

        # Normalize legacy splithttp -> xhttp
        if network == "splithttp":
            network = "xhttp"

        # Normalize network type for clash
        if network in ("http", "h2", "h3"):
            network = "h2"
        elif (
            network in ("tcp", "raw")
            and hasattr(inbound.transport_config, "header_type")
            and inbound.transport_config.header_type == "http"
        ):
            network = "http"

        is_httpupgrade = inbound.network == "httpupgrade"
        if is_httpupgrade:
            network = "ws"

        node["network"] = network

        # Get transport handler
        handler = self.transport_handlers.get(network)
        if not handler:
            node[f"{network}-opts"] = {}
            return

        # Build transport config
        if network == "ws":
            net_opts = handler(inbound.transport_config, path, is_httpupgrade, random_user_agent)
        elif network == "http" or network == "xhttp":
            net_opts = handler(inbound.transport_config, path, random_user_agent)
        else:
            net_opts = handler(inbound.transport_config, path)

        node[f"{network}-opts"] = net_opts

    def _apply_mux(self, node: dict, mux_settings: dict | None):
        """Apply mux settings if present"""
        if not mux_settings or not (clash_mux := mux_settings.get("clash")):
            return
        if not clash_mux.get("enable"):
            return

        clash_mux_config = {
            "enabled": clash_mux.get("enable"),
            "protocol": clash_mux.get("protocol", "smux"),
            "max-connections": clash_mux.get("max_connections"),
            "min-streams": clash_mux.get("min_streams"),
            "max-streams": clash_mux.get("max_streams"),
            "statistic": clash_mux.get("statistic"),
            "only-tcp": clash_mux.get("only_tcp"),
            "padding": clash_mux.get("padding"),
            "brutal-opts": {
                "enabled": True,
                "up": clash_mux["brutal"]["up_mbps"],
                "down": clash_mux["brutal"]["down_mbps"],
            }
            if clash_mux.get("brutal") and clash_mux["brutal"].get("enable")
            else None,
        }
        node["smux"] = self._normalize_and_remove_none_values(clash_mux_config)

    def _build_vmess(self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict) -> dict:
        """Build VMess node"""
        node = {
            "name": remark,
            "type": "vmess",
            "server": address,
            "port": inbound.port,
            "udp": True,
            "uuid": settings["id"],
            "alterId": 0,
            "cipher": "auto",
        }

        self._apply_tls(node, inbound.tls_config, "vmess")
        self._apply_transport(node, inbound, inbound.transport_config.path, inbound.random_user_agent)
        self._apply_mux(node, inbound.mux_settings)

        return node

    def _build_trojan(self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict) -> dict:
        """Build Trojan node"""
        node = {
            "name": remark,
            "type": "trojan",
            "server": address,
            "port": inbound.port,
            "udp": True,
            "password": settings["password"],
        }

        self._apply_tls(node, inbound.tls_config, "trojan")
        self._apply_transport(node, inbound, inbound.transport_config.path, inbound.random_user_agent)
        self._apply_mux(node, inbound.mux_settings)

        return node

    def _build_shadowsocks(self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict) -> dict:
        """Build Shadowsocks node"""
        node = {
            "name": remark,
            "type": "ss",
            "server": address,
            "port": inbound.port,
            "network": inbound.network,
            "udp": True,
            "password": settings["password"],
            "cipher": SHADOWSOCKS_IETF_METHODS.get(inbound.method, inbound.method),
        }
        if (obfs_host := self._shadowsocks_http_obfs_host(inbound)) is not None:
            node["plugin"] = "obfs"
            node["plugin-opts"] = {"mode": "http", "host": obfs_host} if obfs_host else {"mode": "http"}
        return node

    def _build_wireguard(
        self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict
    ) -> dict | None:
        """Build WireGuard node for Clash Premium userspace WireGuard."""
        private_key = settings.get("private_key", "")
        peer_ips = list(settings.get("peer_ips") or [])
        public_key = inbound.wireguard_public_key
        if not private_key or not peer_ips or not public_key:
            return None

        ipv4 = None
        ipv6 = None
        for peer_ip in peer_ips:
            ip = peer_ip.split("/", 1)[0]
            if ":" in ip and not ipv6:
                ipv6 = ip
            elif "." in ip and not ipv4:
                ipv4 = ip

        node = {
            "name": remark,
            "type": "wireguard",
            "server": address,
            "port": self._select_port(inbound.port),
            "ip": ipv4,
            "ipv6": ipv6,
            "private-key": private_key,
            "public-key": public_key,
            "preshared-key": inbound.wireguard_pre_shared_key or None,
            "mtu": inbound.wireguard_mtu,
            "udp": True,
        }

        return self._normalize_and_remove_none_values(node)

    @staticmethod
    def _select_port(port: int | str | list[int] | list[str] | None) -> int | None:
        """Normalize port values from subscription data."""
        if port is None:
            return None
        if isinstance(port, list):
            if not port:
                return None
            port = port[0]
        if isinstance(port, str):
            try:
                return int(port)
            except ValueError:
                return 0
        return port

    def add(self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict):
        # not supported by clash
        if inbound.network in ("kcp", "splithttp", "xhttp"):
            return

        proxy_remark = self._remark_validation(remark)

        # Use registry to build node
        handler = self.protocol_handlers.get(inbound.protocol)
        if not handler:
            return

        node = handler(proxy_remark, self._clash_server(address), inbound, settings)
        if node:
            self.data["proxies"].append(node)
            self.proxy_remarks.append(proxy_remark)


class ClashMetaConfiguration(ClashConfiguration):
    _AMNEZIA_YAML_NAMES: ClassVar[dict[str, str]] = {
        "HeaderProtectionKey": "header-protection-key",
        "ContentPaddingAddition": "content-padding-addition",
        "RekeyAfterTime": "rekey-after-time",
        "RekeyTimeout": "rekey-timeout",
        "RejectAfterTime": "reject-after-time",
        "KeepaliveTimeout": "keepalive-timeout",
        "MaxHandshakeAttempts": "max-handshake-attempts",
        "RandomTrailers": "random-trailers",
        "DisableCookies": "disable-cookies",
    }

    def __init__(
        self,
        clash_template_content: str | None = None,
        user_agent_template_content: str | None = None,
        grpc_user_agent_template_content: str | None = None,
    ):
        super().__init__(
            clash_template_content=clash_template_content,
            user_agent_template_content=user_agent_template_content,
            grpc_user_agent_template_content=grpc_user_agent_template_content,
        )
        # Override protocol handlers to include vless
        self.protocol_handlers = {
            "vmess": self._build_vmess,
            "vless": self._build_vless,
            "trojan": self._build_trojan,
            "shadowsocks": self._build_shadowsocks,
            "hysteria": self._build_hysteria,
            "wireguard": self._build_wireguard,
        }

    def _apply_tls(self, node: dict, tls_config: TLSConfig, protocol: str):
        """Apply TLS settings with Reality support for Clash Meta"""
        if not tls_config.tls:
            return

        # Apply base TLS
        super()._apply_tls(node, tls_config, protocol)

        # Add fingerprint
        if tls_config.fingerprint:
            node["client-fingerprint"] = self._mihomo_client_fingerprint(tls_config.fingerprint)

        # Add Reality opts
        if tls_config.tls == "reality" and tls_config.reality_public_key:
            node["reality-opts"] = self._mihomo_reality_opts(tls_config.reality_public_key, tls_config.reality_short_id)

        self._apply_mihomo_ech(node, tls_config)

    def _build_vless(self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict) -> dict:
        """Build VLESS node (Clash Meta only)"""
        # Handle vless-route if needed (only affects ID)
        id = settings["id"]
        if inbound.vless_route:
            id = self.vless_route(id, inbound.vless_route)

        node = {
            "name": remark,
            "type": "vless",
            "server": address,
            "port": inbound.port,
            "udp": True,
            "uuid": id,
        }
        if inbound.encryption != "none":
            node["encryption"] = inbound.encryption

        if flow := inbound.inbound_flow:
            node["flow"] = flow

        self._apply_tls(node, inbound.tls_config, "vless")
        self._apply_transport(node, inbound, inbound.transport_config.path, inbound.random_user_agent)
        self._apply_mux(node, inbound.mux_settings)

        return node

    def _build_shadowsocks(self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict) -> dict:
        """Build Shadowsocks node with 2022 support"""
        method, password = self.shadowsocks_credentials(inbound, settings["password"])

        node = {
            "name": remark,
            "type": "ss",
            "server": address,
            "port": inbound.port,
            "network": inbound.network,
            "udp": True,
            "method": method,
            "cipher": SHADOWSOCKS_IETF_METHODS.get(method, method),
            "password": password,
        }
        if (obfs_host := self._shadowsocks_http_obfs_host(inbound)) is not None:
            node["plugin"] = "obfs"
            node["plugin-opts"] = {"mode": "http", "host": obfs_host} if obfs_host else {"mode": "http"}
        return node

    def _build_hysteria(self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict) -> dict:
        """Build Hysteria node with Clash Meta support"""
        node = {
            "name": remark,
            "type": "hysteria2",
            "server": address,
            "port": inbound.port,
            "password": settings["auth"],
        }

        obfs_password, quic_params = self._get_hysteria_data_from_finalmask(inbound.finalmask)

        udp_hop = quic_params.get("udpHop") or {}
        node["ports"] = udp_hop.get("ports", "")
        hop_interval = udp_hop.get("interval")
        node["hop-interval"] = self._mihomo_hop_interval(hop_interval)

        if obfs_password:
            node["obfs"] = "salamander"
            node["obfs-password"] = obfs_password
        node["down"] = quic_params.get("brutalDown")
        node["up"] = quic_params.get("brutalUp")

        self._apply_tls(node, inbound.tls_config, "hysteria")
        self._apply_mux(node, inbound.mux_settings)

        return self._normalize_and_remove_none_values(node)

    @staticmethod
    def _mihomo_hop_interval(interval) -> int | None:
        """Seconds as a plain number: a "s" suffix breaks the profile in every Mihomo, a range in older ones (v1.19.21 and before).

        A "min-max" range becomes its lower bound. Anything else is left out, Mihomo then uses its default.
        """
        value = str(interval or "").strip().removesuffix("s").strip()
        low, dash, high = value.partition("-")
        bounds = [low, high] if dash else [low]
        return int(low) if all(bound.isascii() and bound.isdigit() for bound in bounds) else None

    def _build_wireguard(
        self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict
    ) -> dict | None:
        """Build WireGuard node using Clash.Meta's documented fields."""
        private_key = settings.get("private_key", "")
        peer_ips = list(settings.get("peer_ips") or [])
        public_key = inbound.wireguard_public_key
        if not private_key or not peer_ips or not public_key:
            return None

        ipv4 = None
        ipv6 = None
        for peer_ip in peer_ips:
            ip = peer_ip.split("/", 1)[0]
            if ":" in ip and not ipv6:
                ipv6 = ip
            elif "." in ip and not ipv4:
                ipv4 = ip

        node = {
            "name": remark,
            "type": "wireguard",
            "server": address,
            "port": self._select_port(inbound.port),
            "ip": ipv4,
            "ipv6": ipv6,
            "private-key": private_key,
            "public-key": public_key,
            "allowed-ips": inbound.wireguard_allowed_ips or ["0.0.0.0/0", "::/0"],
            "pre-shared-key": inbound.wireguard_pre_shared_key or None,
            "reserved": self._parse_wireguard_reserved(inbound.wireguard_reserved),
            "mtu": inbound.wireguard_mtu,
            "udp": True,
        }

        # WireGuard reads the keepalive as an unsigned 16-bit number
        if inbound.wireguard_keepalive and 0 < inbound.wireguard_keepalive <= 65535:
            node["persistent-keepalive"] = inbound.wireguard_keepalive

        # Mihomo uses "dns" only with remote-dns-resolve, and one bad entry fails the whole profile
        # (dns.ParseNameServer in adapter/outbound/wireguard.go), so pass plain IP addresses only.
        if inbound.wireguard_dns and all(self._is_ip_address(server) for server in inbound.wireguard_dns):
            node["remote-dns-resolve"] = True
            node["dns"] = list(inbound.wireguard_dns)

        node = self._normalize_and_remove_none_values(node)
        if inbound.wireguard_amnezia_profile is not None:
            try:
                node["amnezia-wg-option"] = self._mihomo_amnezia_options(inbound.wireguard_amnezia_profile)
            except ValueError:
                # An invalid numeric directive makes this node unusable.
                return None
        return node

    @classmethod
    def _mihomo_amnezia_options(cls, profile: dict[str, str]) -> dict[str, int | str | bool]:
        # Mihomo selects its v3 implementation even when the core's profile is empty.
        options: dict[str, int | str | bool] = {"version": 3}
        for directive, value in profile.items():
            key = cls._AMNEZIA_YAML_NAMES.get(directive, directive.lower())
            if directive in ("Jc", "Jmin", "Jmax", "S1", "S2", "S3", "S4"):
                options[key] = int(value)
            elif directive in ("RandomTrailers", "DisableCookies"):
                options[key] = value == "on"
            else:
                options[key] = value
        return options

    @staticmethod
    def _is_ip_address(value) -> bool:
        try:
            address = ipaddress.ip_address(value)
        except ValueError, TypeError:
            return False
        # Mihomo turns the entry into a URL, where an IPv6 zone ("%eth0") is an invalid escape.
        return not getattr(address, "scope_id", None)

    @staticmethod
    def _parse_wireguard_reserved(reserved: str | None) -> list[int] | str | None:
        if not reserved:
            return None

        parts = [part.strip() for part in reserved.split(",")]
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            return [int(part) for part in parts]

        return reserved

    def add(self, remark: str, address: str, inbound: SubscriptionInboundData, settings: dict):
        # not supported by clash-meta
        if inbound.network == "kcp":
            return
        if inbound.network in ("splithttp", "xhttp") and inbound.protocol != "vless":
            return

        # QUIC with header not supported
        if (
            inbound.network == "quic"
            and hasattr(inbound.transport_config, "header_type")
            and inbound.transport_config.header_type != "none"
        ):
            return

        proxy_remark = self._remark_validation(remark)

        # Use registry to build node
        handler = self.protocol_handlers.get(inbound.protocol)
        if not handler:
            return

        node = handler(proxy_remark, self._clash_server(address), inbound, settings)
        if node:
            self.data["proxies"].append(node)
            self.proxy_remarks.append(proxy_remark)
