from __future__ import annotations

import base64
import json
import os
from copy import deepcopy
from ipaddress import ip_interface
from pathlib import PosixPath

import commentjson
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from app.models.core import CoreType
from app.models.protocol import ProxyProtocol
from app.utils.crypto import (
    get_cert_SANs,
    get_wireguard_public_key,
    get_x25519_public_key,
    validate_mldsa65_seed,
    validate_mldsa65_verify,
    validate_wireguard_key,
)
from config import server_settings

# TLS certificates are small text files. Reading a device or a special file would hang the event loop
# or exhaust memory, and /proc, /sys expose process state rather than certificates.
MAX_TLS_FILE_SIZE = 1024 * 1024
BLOCKED_TLS_FILE_PREFIXES = ("/proc", "/sys", "/dev")


def _allowed_tls_dirs() -> list[str]:
    return [os.path.realpath(d.strip()) for d in server_settings.tls_files_allowed_dirs.split(",") if d.strip()]


def _is_within(path: str, directory: str) -> bool:
    try:
        return os.path.commonpath([path, directory]) == directory
    except ValueError:
        # Different drives (Windows) or a mix of absolute and relative paths.
        return False


def _is_outside_allowed_tls_dirs(path: str) -> bool:
    """True when TLS_FILES_ALLOWED_DIRS is set and the resolved path is not inside any of its directories.

    Only resolves the path and never opens or stats the file, so a missing and an existing file get the
    same answer.
    """
    allowed_dirs = _allowed_tls_dirs()
    if not allowed_dirs:
        return False
    if os.path.splitdrive(path)[0][:2] in ("\\\\", "//"):
        # UNC path (Windows): resolving it would already connect to the remote host.
        return True
    real_path = os.path.realpath(path)
    return not any(_is_within(real_path, directory) for directory in allowed_dirs)


def tls_files_in_config(config) -> frozenset[str]:
    """Every certificateFile and keyFile a stored config names."""
    if isinstance(config, dict):
        own = {config[key] for key in ("certificateFile", "keyFile") if isinstance(config.get(key), str)}
        return frozenset(own).union(*map(tls_files_in_config, config.values()))
    if isinstance(config, list):
        return frozenset().union(*map(tls_files_in_config, config))
    return frozenset()


def _read_tls_file(path: str, *, private_key: bool = False, strict: bool = True) -> bytes:
    """Read a certificate/key file referenced by a core config.

    The content of keyFile is copied into the config sent to nodes, so it must come from a directory meant
    for TLS material rather than from anywhere the panel process can read. With strict=True (a config sent
    through the API) only files inside TLS_FILES_ALLOWED_DIRS are read, and that is checked before the file
    system is touched. strict=False is for configs already saved
    in the database (startup, NATS, migration): the directory is not enforced there, so an upgrade does not
    drop working cores. Both modes read only regular files outside /proc, /sys, /dev, up to
    MAX_TLS_FILE_SIZE, and a key file must parse as an unencrypted PEM private key.
    Errors never echo the file content.
    """
    if strict and _is_outside_allowed_tls_dirs(path):
        raise ValueError(
            f"{path} is outside the directories allowed for TLS files ({server_settings.tls_files_allowed_dirs}). "
            "Move the file into one of them or add its directory to TLS_FILES_ALLOWED_DIRS in the panel .env"
        )
    real_path = os.path.realpath(path)
    if any(_is_within(real_path, prefix) for prefix in BLOCKED_TLS_FILE_PREFIXES) or not os.path.isfile(real_path):
        raise ValueError(f"{path} is not a regular certificate file")
    if os.path.getsize(real_path) > MAX_TLS_FILE_SIZE:
        raise ValueError(f"{path} is too large for a certificate file")
    with open(real_path, "rb") as file:
        content = file.read(MAX_TLS_FILE_SIZE + 1)
    if private_key:
        try:
            load_pem_private_key(content, password=None)
        except ValueError, TypeError:
            raise ValueError(f"{path} is not an unencrypted PEM private key") from None
    return content


DEFAULT_CLASSIC_SHADOWSOCKS_METHOD = "chacha20-ietf-poly1305"


def _protocols_from_inbounds_by_tag(inbounds_by_tag: dict[str, dict]) -> frozenset[ProxyProtocol]:
    return frozenset(
        protocol
        for inbound in inbounds_by_tag.values()
        if (protocol := ProxyProtocol.from_value(inbound["protocol"])) is not None
    )


def xray_wireguard_allocatable_addresses(tag: str, addresses) -> list[str]:
    """Client subnets of an Xray WireGuard inbound's settings.address.

    An empty result means the inbound is not managed by PasarGuard. Raises
    ValueError for an address value Xray would reject. The core parser and the
    WireGuard allocation pools share this rule so they agree on managed inbounds.
    """
    if addresses is None or addresses == []:
        # Xray treats a missing/null address as its built-in default interface
        # addresses. An empty list also provides no pool for client allocation.
        return []
    if not isinstance(addresses, list):
        raise ValueError(f"{tag} managed WireGuard inbound needs address CIDRs for client allocation")  # noqa: TRY004
    allocatable_addresses = []
    for address in addresses:
        try:
            iface = ip_interface(address)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{tag} WireGuard address must contain valid IP addresses or CIDRs") from exc
        if not isinstance(address, str):
            raise ValueError(f"{tag} WireGuard address must contain valid IP addresses or CIDRs")  # noqa: TRY004
        # Xray accepts either a bare IP or a CIDR here. PasarGuard can only
        # manage peers when an address supplies a subnet with room to allocate
        # client IPs; valid host addresses and /32-/128 routes remain unmanaged.
        if "/" in address and iface.network.num_addresses >= 4:
            allocatable_addresses.append(str(iface))
    return allocatable_addresses


class XRayConfig(dict):
    def __init__(
        self,
        config: dict | str | PosixPath | None = None,
        exclude_inbound_tags: set[str] | None = None,
        fallbacks_inbound_tags: set[str] | None = None,
        skip_validation: bool = False,
        *,
        strict_tls_paths: bool = True,
        known_tls_files: frozenset[str] = frozenset(),
    ):
        """Initialize the XRay config.

        strict_tls_paths=True (the default, for configs sent through the API) refuses certificateFile/keyFile
        outside TLS_FILES_ALLOWED_DIRS. Callers loading a config already saved in the database pass False:
        such files are read anyway and listed in tls_files_outside_allowed_dirs for a warning.
        known_tls_files are paths the saved version of this core already uses: they stay allowed, so an edit of
        something else is not refused.
        """
        if config is None:
            config = {}
        if isinstance(config, str):
            # considering string as json
            config = commentjson.loads(config)

        if isinstance(config, dict):
            config = deepcopy(config)

        super().__init__(config)

        if exclude_inbound_tags is None:
            exclude_inbound_tags = set()
        if fallbacks_inbound_tags is None:
            fallbacks_inbound_tags = set()

        self._type = CoreType.xray
        exclude_inbound_tags.update(fallbacks_inbound_tags)
        self.exclude_inbound_tags = exclude_inbound_tags
        self.fallbacks_inbound_tags = set(fallbacks_inbound_tags)

        self._inbounds = []
        self._inbounds_by_tag = {}
        self._fallbacks_inbound = []
        self._processed_tls_sans: dict[int, list[str]] = {}
        self._strict_tls_paths = strict_tls_paths
        self._known_tls_files = known_tls_files
        self.tls_files_outside_allowed_dirs: list[str] = []
        self._protocols: frozenset[ProxyProtocol] = frozenset()

        # Registery pattern for network handlers, making it easy to add support for new network types in the future
        self.network_handlers = {
            "tcp": self._handle_tcp_raw_settings,
            "raw": self._handle_tcp_raw_settings,
            "ws": self._handle_ws_settings,
            "grpc": self._handle_grpc_settings,
            "gun": self._handle_grpc_settings,
            "quic": self._handle_quic_settings,
            "httpupgrade": self._handle_httpupgrade_settings,
            "splithttp": self._handle_xhttp_settings,
            "xhttp": self._handle_xhttp_settings,
            "xdrive": self._handle_xdrive_settings,
            "kcp": self._handle_kcp_settings,
            "http": self._handle_http_settings,
            "h2": self._handle_http_settings,
            "h3": self._handle_http_settings,
            "masque": self._handle_masque_settings,
        }
        self._collect_fallback_inbounds(fallbacks_inbound_tags)

        if skip_validation:
            return

        self._validate()
        self._resolve_inbounds()

    def _collect_fallback_inbounds(self, explicit_fallback_tags: set[str]):
        """Collect fallback parent inbounds.

        Supports manual fallback tag selection while also auto-detecting any
        inbound that defines `settings.fallbacks`.
        """
        fallback_tags = set(explicit_fallback_tags or set())
        for inbound in self.get("inbounds", []):
            if inbound.get("settings", {}).get("fallbacks", []):
                fallback_tags.add(inbound.get("tag", ""))

        for tag in fallback_tags:
            if not tag:
                continue
            inbound = self.get_inbound(tag)
            if inbound:
                self._fallbacks_inbound.append(inbound)

    def _validate(self):
        """Validate the config."""
        if not self.get("inbounds"):
            raise ValueError("config doesn't have inbounds")

        if not self.get("outbounds"):
            raise ValueError("config doesn't have outbounds")

        for inbound in self["inbounds"]:
            if not inbound.get("tag"):
                raise ValueError("all inbounds must have a unique tag")
            if "," in inbound.get("tag"):
                raise ValueError("character «,» is not allowed in inbound tag")
            if "<=>" in inbound.get("tag"):
                raise ValueError("character «<=>» is not allowed in inbound tag")
        for outbound in self["outbounds"]:
            if not outbound.get("tag"):
                raise ValueError("all outbounds must have a unique tag")

    def _find_fallback_inbound(self, inbound: dict) -> list:
        """Find fallback inbounds for an inbound."""
        fallback_inbounds = []
        for fallback in self._fallbacks_inbound:
            for fallback_settings in fallback.get("settings", {}).get("fallbacks", []):
                if fallback_settings.get("dest", "") == inbound.get("listen") or fallback_settings.get(
                    "dest", ""
                ) == inbound.get("port", 0):
                    fallback_inbounds.append(fallback)
        return fallback_inbounds

    def _create_base_settings(self, inbound: dict) -> dict:
        """Create base settings for an inbound."""
        settings = {
            "tag": inbound["tag"],
            "protocol": inbound["protocol"],
            "port": None,
            "network": "tcp",
            "tls": "none",
            "sni": [],
            "host": [],
            "path": "",
            "header_type": "",
            "is_fallback": False,
            "fallbacks": [],
            "finalmask": None,
        }
        return settings

    @staticmethod
    def _is_unix_socket(inbound: dict) -> bool:
        """Return True if the inbound listens on a Unix domain socket instead of a TCP/UDP port."""
        listen = inbound.get("listen", "")
        return isinstance(listen, str) and (listen.startswith(("/", "@")))

    def _handle_port_settings(self, inbound: dict, settings: dict):
        """Handle port settings for an inbound."""
        port_found = True
        try:
            settings["port"] = inbound["port"]
        except KeyError:
            port_found = False

        is_unix_socket = self._is_unix_socket(inbound)

        if self._fallbacks_inbound and "<=>" not in inbound["tag"]:
            if inbound.get("settings", {}).get("fallbacks", []):
                if not port_found and not is_unix_socket:
                    raise ValueError(f"{settings['tag']} inbound doesn't have port")
                return
            fallbacks = self._find_fallback_inbound(inbound)
            if fallbacks:
                settings["is_fallback"] = True
                settings["fallbacks"] = fallbacks
                return

        if not port_found and not is_unix_socket:
            raise ValueError(f"{settings['tag']} inbound doesn't have port")

    def _read_tls_file(self, path: str, *, private_key: bool = False) -> bytes:
        if not self._strict_tls_paths and _is_outside_allowed_tls_dirs(path):
            self.tls_files_outside_allowed_dirs.append(path)
        strict = self._strict_tls_paths and path not in self._known_tls_files
        return _read_tls_file(path, private_key=private_key, strict=strict)

    def _handle_tls_settings(self, tls_settings: dict, settings: dict, inbound_tag: str):
        """Handle TLS security settings."""
        # Skip inbound ALPN in subscriptions. Inheriting h2 can break WebSockets behind a CDN.
        settings["tls"] = "tls"
        settings["pinnedPeerCertSha256"] = tls_settings.get("pinnedPeerCertSha256", "")
        settings["fp"] = tls_settings.get("fingerprint", "chrome")
        if sni := tls_settings.get("serverName"):
            settings["sni"].append(str(sni))
        # The same real tlsSettings object can arrive from several passes (the parent and its fallback children).
        # Do not read the files again: reuse the SANs collected on the first pass.
        cache_key = id(tls_settings)
        if cache_key in self._processed_tls_sans:
            settings["sni"].extend(self._processed_tls_sans[cache_key])
            return tls_settings
        processed_sans: list[str] = []
        for certificate in tls_settings.get("certificates", []):
            serve_on_node = certificate.pop("serveOnNode", False)
            if serve_on_node:
                # prevent error on parse by xray core
                continue
            if certificate.get("certificateFile", None):
                cert = self._read_tls_file(certificate["certificateFile"])
                cert_sans = get_cert_SANs(cert)
                settings["sni"].extend(cert_sans)
                processed_sans.extend(cert_sans)

                if certificate.get("keyFile", None):
                    key = self._read_tls_file(certificate["keyFile"], private_key=True)
                else:
                    raise ValueError(f"{inbound_tag} inbound doesn't keyFile in tlsSettings")

                certificate["certificate"] = [line.decode() for line in cert.splitlines()]
                certificate["key"] = [line.decode() for line in key.splitlines()]

                del certificate["certificateFile"]
                del certificate["keyFile"]

            elif certificate.get("certificate", None):
                cert = certificate["certificate"]
                if isinstance(cert, list):
                    cert = "\n".join(cert)
                if isinstance(cert, str):
                    cert = cert.encode()
                cert_sans = get_cert_SANs(cert)
                settings["sni"].extend(cert_sans)
                processed_sans.extend(cert_sans)

        self._processed_tls_sans[cache_key] = processed_sans
        return tls_settings

    def _handle_reality_settings(self, tls_settings: dict, settings: dict, inbound_tag: str):
        """Handle Reality security settings."""
        settings["fp"] = tls_settings.get("fingerprint", "chrome")
        settings["tls"] = "reality"
        settings["sni"] = [str(sni) for sni in (tls_settings.get("serverNames") or [])]

        pvk = tls_settings.get("privateKey")
        if not pvk:
            raise ValueError(f"You need to provide privateKey in realitySettings of {inbound_tag}")

        settings["pbk"] = get_x25519_public_key(pvk)
        if not settings.get("pbk"):
            raise ValueError(f"You need to provide publicKey in realitySettings of {inbound_tag}")

        try:
            settings["sids"] = tls_settings.get("shortIds")
            settings["sids"][0]  # check if there is any shortIds
        except IndexError, TypeError:
            raise ValueError(f"You need to define at least one shortID in realitySettings of {inbound_tag}")
        try:
            settings["spx"] = tls_settings.get("spiderX", "")
        except Exception:
            settings["spx"] = ""

        mldsa65_seed = tls_settings.get("mldsa65Seed")
        mldsa65_verify = tls_settings.get("mldsa65Verify")
        seed_set = isinstance(mldsa65_seed, str) and bool(mldsa65_seed.strip())
        verify_set = isinstance(mldsa65_verify, str) and bool(mldsa65_verify.strip())

        if seed_set or verify_set:
            # Client pqv without a matching server seed causes silent REALITY auth failure.
            if verify_set and not seed_set:
                raise ValueError(
                    f"mldsa65Verify is set without mldsa65Seed in realitySettings of {inbound_tag}. "
                    "Set both (matching pair) or clear both."
                )
            if seed_set:
                validate_mldsa65_seed(mldsa65_seed)
            if verify_set:
                settings["mldsa65Verify"] = validate_mldsa65_verify(mldsa65_verify)
            else:
                # Seed-only is valid (server signs; clients without pqv still connect).
                settings["mldsa65Verify"] = None
        else:
            settings["mldsa65Verify"] = None

    def _handle_network_settings(self, net: str, net_settings: dict, settings: dict, inbound_tag: str):
        """Handle network-specific settings."""
        handler = self.network_handlers.get(net, self._handle_default_network_settings)
        handler(net_settings, settings, inbound_tag)

    def _handle_tcp_raw_settings(self, net_settings: dict, settings: dict, inbound_tag: str):
        """Handle TCP and RAW network settings."""
        header = net_settings.get("header", {})
        request = header.get("request", {})
        path = request.get("path")
        host = request.get("headers", {}).get("Host")

        settings["header_type"] = header.get("type", "none")

        if isinstance(path, str) or isinstance(host, str):
            raise TypeError(
                f"Settings of {inbound_tag} for path and host must be list, not str\n"
                "https://xtls.github.io/en/config/transports/raw.html#httpheaderobject"
            )

        if path and isinstance(path, list):
            settings["path"] = path[0]

        if host and isinstance(host, list):
            settings["host"] = host

    def _handle_ws_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Handle WebSocket network settings."""
        path = net_settings.get("path", "")
        host = net_settings.get("host", "") or net_settings.get("headers", {}).get("Host")

        settings["header_type"] = ""

        if isinstance(path, list) or isinstance(host, list):
            raise TypeError(
                "Settings for path and host must be str, not list\n"
                "https://xtls.github.io/en/config/transports/websocket.html#websocketobject"
            )

        if isinstance(path, str):
            settings["path"] = path

        if isinstance(host, str):
            settings["host"] = [host]

    def _handle_grpc_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Handle gRPC network settings."""
        settings["header_type"] = ""
        settings["path"] = net_settings.get("serviceName", "")
        host = net_settings.get("authority", "")
        settings["host"] = [host]

    def _handle_quic_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Handle QUIC network settings."""
        settings["header_type"] = net_settings.get("header", {}).get("type", "")
        settings["path"] = net_settings.get("key", "")
        settings["host"] = [net_settings.get("security", "")]

    def _handle_httpupgrade_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Handle HTTP Upgrade network settings."""
        settings["path"] = net_settings.get("path", "")
        host = net_settings.get("host", "")
        settings["host"] = [host]

    def _handle_xhttp_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Handle XHTTP network settings."""
        extra = net_settings.get("extra")
        has_extra = isinstance(extra, dict)
        if not has_extra:
            extra = {}

        def get_xhttp_value(key: str):
            if has_extra:
                return extra.get(key)
            return net_settings.get(key)

        settings["path"] = net_settings.get("path", "")
        host = net_settings.get("host", "")
        settings["host"] = [host]
        settings["mode"] = net_settings.get("mode", "auto")
        settings["no_grpc_header"] = get_xhttp_value("noGRPCHeader")
        settings["sc_max_each_post_bytes"] = get_xhttp_value("scMaxEachPostBytes")
        settings["sc_min_posts_interval_ms"] = get_xhttp_value("scMinPostsIntervalMs")
        settings["x_padding_bytes"] = get_xhttp_value("xPaddingBytes")
        settings["x_padding_obfs_mode"] = get_xhttp_value("xPaddingObfsMode")
        settings["x_padding_key"] = get_xhttp_value("xPaddingKey")
        settings["x_padding_header"] = get_xhttp_value("xPaddingHeader")
        settings["x_padding_placement"] = get_xhttp_value("xPaddingPlacement")
        settings["x_padding_method"] = get_xhttp_value("xPaddingMethod")
        settings["uplink_http_method"] = get_xhttp_value("uplinkHTTPMethod")
        session_id_placement = get_xhttp_value("sessionIDPlacement")
        settings["session_placement"] = (
            session_id_placement if session_id_placement else get_xhttp_value("sessionPlacement")
        )
        session_id_key = get_xhttp_value("sessionIDKey")
        settings["session_key"] = session_id_key if session_id_key else get_xhttp_value("sessionKey")
        settings["session_id_table"] = get_xhttp_value("sessionIDTable")
        settings["session_id_length"] = get_xhttp_value("sessionIDLength")
        settings["seq_placement"] = get_xhttp_value("seqPlacement")
        settings["seq_key"] = get_xhttp_value("seqKey")
        settings["uplink_data_placement"] = get_xhttp_value("uplinkDataPlacement")
        settings["uplink_data_key"] = get_xhttp_value("uplinkDataKey")
        settings["uplink_chunk_size"] = get_xhttp_value("uplinkChunkSize")
        settings["xmux"] = get_xhttp_value("xmux")
        settings["download_settings"] = get_xhttp_value("downloadSettings")

        headers = get_xhttp_value("headers")
        if isinstance(headers, dict):
            settings["http_headers"] = {k: v for k, v in headers.items() if isinstance(k, str) and isinstance(v, str)}

    def _handle_kcp_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Handle KCP network settings."""
        settings["mtu"] = net_settings.get("mtu")
        settings["tti"] = net_settings.get("tti")
        settings["uplink_capacity"] = net_settings.get("uplinkCapacity")
        settings["downlink_capacity"] = net_settings.get("downlinkCapacity")
        settings["congestion"] = net_settings.get("congestion")
        settings["read_buffer_size"] = net_settings.get("readBufferSize")
        settings["write_buffer_size"] = net_settings.get("writeBufferSize")

    def _handle_http_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Handle HTTP network settings."""
        settings["host"] = net_settings.get("host") or net_settings.get("Host", "")
        settings["path"] = net_settings.get("path", "")

    def _handle_masque_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Copy MASQUE path, host, and headers into the supplied metadata.

        Wrap a nonempty host string in a list. Copy headers only when they are
        a dictionary, retaining only entries whose keys and values are strings.
        """
        settings["path"] = net_settings.get("path", "")
        host = net_settings.get("host", "")
        settings["host"] = [host] if isinstance(host, str) and host else host
        headers = net_settings.get("headers")
        if isinstance(headers, dict):
            settings["http_headers"] = {
                key: value for key, value in headers.items() if isinstance(key, str) and isinstance(value, str)
            }

    def _handle_default_network_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Handle default network settings."""
        settings["path"] = net_settings.get("path", "")
        host = net_settings.get("host", {}) or net_settings.get("Host", {})
        if host and isinstance(host, str):
            settings["host"] = host
        elif host and isinstance(host, list):
            settings["host"] = host[0]

    def _handle_xdrive_settings(self, net_settings: dict, settings: dict, inbound_tag: str = ""):
        """Normalize XDrive settings for the subscription model."""
        settings["xdrive_remote_folder"] = net_settings.get("remoteFolder")
        settings["xdrive_service"] = net_settings.get("service")
        settings["xdrive_secrets"] = net_settings.get("secrets")
        settings["xdrive_segment_bytes"] = net_settings.get("segmentBytes")
        settings["xdrive_flush_interval_ms"] = net_settings.get("flushIntervalMs")
        settings["xdrive_poll_interval_ms"] = net_settings.get("pollIntervalMs")
        settings["xdrive_max_poll_interval_ms"] = net_settings.get("maxPollIntervalMs")
        settings["xdrive_session_ttl_seconds"] = net_settings.get("sessionTtlSeconds")
        settings["xdrive_concurrency"] = net_settings.get("concurrency")
        settings["xdrive_eager_window_ms"] = net_settings.get("eagerWindowMs")
        settings["xdrive_hole_timeout_ms"] = net_settings.get("holeTimeoutMs")
        settings["xdrive_template"] = net_settings.get("template")
        settings["xdrive_s3"] = net_settings.get("s3")
        settings["xdrive_xmux"] = net_settings.get("xmux")

    @staticmethod
    def _hysteria_finalmask_from_stream(stream: dict, net_settings: dict) -> dict | None:
        """Normalize Hysteria Salamander masks into finalmask for client generation."""
        finalmask = stream.get("finalmask") or stream.get("finalMask")
        if isinstance(finalmask, dict):
            finalmask = deepcopy(finalmask)
        else:
            finalmask = {}

        udpmasks = None
        if isinstance(net_settings, dict):
            udpmasks = net_settings.get("udpmasks")
        if not isinstance(udpmasks, list):
            udpmasks = stream.get("udpmasks")

        if isinstance(udpmasks, list) and udpmasks and not finalmask.get("udp"):
            finalmask["udp"] = deepcopy(udpmasks)

        return finalmask or None

    def _handle_shadowsocks_settings(self, inbound_settings: dict, settings: dict):
        """Handle shadowsocks special settings."""
        method = inbound_settings.get("method")
        if method is not None and not isinstance(method, str):
            raise ValueError("Shadowsocks method must be a string")
        method = method or DEFAULT_CLASSIC_SHADOWSOCKS_METHOD
        if not method.startswith("2022-blake3"):
            method = method.lower()
            aliases = {
                "aead_aes_128_gcm": "aes-128-gcm",
                "aead_aes_256_gcm": "aes-256-gcm",
                "aead_chacha20_poly1305": "chacha20-ietf-poly1305",
                "aead_xchacha20_poly1305": "xchacha20-poly1305",
            }
            method = aliases.get(method, method)
            if method not in {
                "aes-128-gcm",
                "aes-256-gcm",
                "chacha20-poly1305",
                "chacha20-ietf-poly1305",
                "xchacha20-poly1305",
                "xchacha20-ietf-poly1305",
            }:
                # Legacy classic inbounds could carry placeholders such as "none" and "plain"
                # because the actual cipher was selected per user.
                method = DEFAULT_CLASSIC_SHADOWSOCKS_METHOD
        settings["method"] = method
        if settings["method"] == "2022-blake3-chacha20-poly1305":
            raise ValueError("only 2022-blake3-aes-*-gcm methods are supported")
        if settings["method"].startswith("2022-blake3"):
            settings["is_2022"] = True
            password = inbound_settings.get("password", "")

            # Validate if password is a valid base64 string
            try:
                base64.b64decode(password, validate=True)
                settings["password"] = password
            except Exception:
                raise ValueError("Shadowsocks password must be a valid base64 string")
        else:
            settings["is_2022"] = False
        settings["header_type"] = "none"

    def _resolve_inbounds(self):
        """Resolve all inbounds and their settings."""
        for inbound in self["inbounds"]:
            self._read_inbound(inbound)
        self._protocols = _protocols_from_inbounds_by_tag(self._inbounds_by_tag)

    def _read_wireguard_inbound(self, inbound: dict) -> dict | None:
        """Expose Xray's peer-based inbound using the shared subscription metadata."""
        tag = inbound["tag"]
        config = inbound.get("settings") or {}

        allocatable_addresses = xray_wireguard_allocatable_addresses(tag, config.get("address"))
        if not allocatable_addresses:
            return None

        secret = config.get("secretKey", "")
        if not isinstance(secret, str):
            raise TypeError(f"{tag} WireGuard secretKey must be a string")
        # Xray accepts hexadecimal and standard/URL-safe base64 keys. Keep the
        # original config intact; subscriptions use standard padded base64.
        try:
            if len(secret) == 64:
                secret = base64.b64encode(bytes.fromhex(secret)).decode("ascii")
            secret = validate_wireguard_key(secret.replace("-", "+").replace("_", "/"), "secretKey")
        except ValueError as exc:
            raise ValueError(f"{tag} WireGuard has an invalid secretKey") from exc

        port = inbound.get("port")
        if isinstance(port, str) and port.isascii() and port.isdecimal():
            port = int(port)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError(f"{tag} WireGuard inbound needs a single port between 1 and 65535")

        mtu = config.get("mtu")
        if mtu is None:
            mtu = 1420
        elif type(mtu) is not int or not 576 <= mtu <= 9000:
            raise ValueError(f"{tag} WireGuard mtu must be an integer between 576 and 9000")

        reserved = config.get("reserved")
        if isinstance(reserved, str):
            try:
                reserved = list(base64.b64decode(reserved, validate=True))
            except ValueError as exc:
                raise ValueError(f"{tag} WireGuard reserved must be empty or three bytes") from exc
        if reserved is not None and (
            not isinstance(reserved, list)
            or len(reserved) not in (0, 3)
            or any(type(value) is not int or not 0 <= value <= 255 for value in reserved)
        ):
            raise ValueError(f"{tag} WireGuard reserved must be empty or three bytes")
        stream = inbound.get("streamSettings") or {}
        return {
            **self._create_base_settings(inbound),
            "network": "udp",
            "port": port,
            "listen_port": port,
            "address": allocatable_addresses,
            "private_key": secret,
            "public_key": get_wireguard_public_key(secret),
            "pre_shared_key": "",
            "mtu": mtu,
            "reserved": ",".join(map(str, reserved)) if reserved else None,
            "finalmask": deepcopy(stream.get("finalmask") or stream.get("finalMask")),
        }

    def _read_inbound(self, inbound: dict):
        """Register supported inbound metadata and normalize the inbound in place.

        Ignore excluded tags, unsupported protocols, and unmanaged WireGuard
        inbounds. MASQUE preserves its users without adding a clients list;
        its nonempty DNS settings take precedence over DNS in ``masqueSettings``.
        For MASQUE inbounds, a ``masqueSettings`` mapping selects the MASQUE
        transport regardless of the stream's method or network. Fallback
        inbounds are also registered.

        Raises:
            KeyError: The inbound has no protocol or tag.
            ValueError: Required settings are missing or protocol, key, or
                certificate validation fails.
            TypeError: Transport or WireGuard settings have invalid types.
            OSError: A TLS certificate or key file cannot be read.
        """
        if inbound["protocol"] not in ("vmess", "vless", "trojan", "shadowsocks", "hysteria", "masque", "wireguard"):
            return

        if inbound["tag"] in self.exclude_inbound_tags:
            return

        if inbound["protocol"] == "wireguard":
            # Only inbounds that declare client subnets in settings.address are managed.
            # Xray also accepts bare interface IPs, which do not provide an allocation pool.
            if "address" not in (inbound.get("settings") or {}):
                return
            settings = self._read_wireguard_inbound(inbound)
            if settings is None:
                return
            self._inbounds.append(inbound["tag"])
            self._inbounds_by_tag[inbound["tag"]] = settings
            return

        if not inbound.get("settings"):
            inbound["settings"] = {}
        # MASQUE uses settings.users (email/pass) rather than settings.clients.
        if inbound["protocol"] != "masque" and not inbound["settings"].get("clients"):
            inbound["settings"]["clients"] = []

        settings = self._create_base_settings(inbound)
        self._handle_port_settings(inbound, settings)

        if inbound["protocol"] == "vless":
            settings["flow"] = inbound.get("settings").get("flow", "")
            vless_decryption = inbound.get("settings").get("decryption", "none")
            vless_encryption = inbound.get("settings").get("encryption", "none")
            if vless_decryption != "none" and vless_encryption in ("", "none", None):
                raise ValueError(f"'encryption' key must be provided in {inbound['tag']} inbound")
            settings["encryption"] = vless_encryption

        if inbound["protocol"] == "shadowsocks":
            self._handle_shadowsocks_settings(inbound["settings"], settings)
            # The config is a deep copy. Send the same cipher that subscriptions advertise.
            if not settings["is_2022"]:
                inbound["settings"]["method"] = settings["method"]

        if inbound["protocol"] == "masque":
            settings["remote_dns"] = inbound["settings"].get("remoteDNS") or inbound["settings"].get("remote_dns")

        if stream := inbound.get("streamSettings"):
            method = stream.get("method")
            net = method if method else stream.get("network", "tcp")
            net_settings = stream.get(f"{net}Settings", {})
            # MASQUE uses its own settings object while `method` selects its
            # HTTP/2 or HTTP/3 mode.
            if inbound["protocol"] == "masque" and isinstance(stream.get("masqueSettings"), dict):
                net = "masque"
                net_settings = stream["masqueSettings"]
                if not settings.get("remote_dns"):
                    settings["remote_dns"] = net_settings.get("remoteDNS") or net_settings.get("remote_dns")
            security = stream.get("security")
            tls_settings = stream.get(f"{security}Settings")

            if inbound["protocol"] == "hysteria" and security != "tls":
                raise ValueError(f"{inbound['tag']} hysteria inbound requires TLS")

            if settings["is_fallback"] is True:
                for fallback in settings["fallbacks"]:
                    fallback_tag = f"{inbound['tag']}<=>{fallback['tag']}"  # Fake inbound tag
                    if fallback_tag in self._inbounds_by_tag:
                        continue
                    try:
                        fallback_port = fallback["port"]
                    except KeyError:
                        raise ValueError("fallbacks inbound doesn't have port")
                    fallback_security = fallback.get("streamSettings", {}).get("security")
                    fallback_tls_settings = fallback.get("streamSettings", {}).get(f"{fallback_security}Settings", {})
                    fallback_inbound = self._make_fallback_inbound(
                        deepcopy(inbound), fallback_security, fallback_tls_settings, fallback_tag, fallback_port
                    )
                    self._read_inbound(fallback_inbound)

            settings["network"] = net

            if security == "tls":
                stream["tlsSettings"] = self._handle_tls_settings(tls_settings, settings, inbound["tag"])
            elif security == "reality":
                self._handle_reality_settings(tls_settings, settings, inbound["tag"])

            self._handle_network_settings(net, net_settings, settings, inbound["tag"])

            finalmask = stream.get("finalmask") or stream.get("finalMask")
            if net == "hysteria":
                finalmask = self._hysteria_finalmask_from_stream(stream, net_settings)
            if finalmask is not None:
                settings["finalmask"] = finalmask

        if inbound["tag"] not in self._inbounds:
            self._inbounds.append(inbound["tag"])
            self._inbounds_by_tag[inbound["tag"]] = settings

    def _make_fallback_inbound(
        self,
        inbound: dict,
        security: str,
        tls_settings: dict,
        inbound_tag: str,
        port: int | str,
    ):
        """Make a fallback inbound."""
        fallback_inbound = {
            **inbound,
            "port": port,
            "tag": inbound_tag,
        }
        fallback_inbound["streamSettings"]["security"] = security
        fallback_inbound["streamSettings"][f"{security}Settings"] = tls_settings
        return fallback_inbound

    def get_inbound(self, tag) -> dict:
        """Get an inbound by tag."""
        for inbound in self["inbounds"]:
            if inbound["tag"] == tag:
                return inbound

    def to_str(self, **json_kwargs) -> str:
        """Convert the config to a JSON string."""
        return json.dumps(self, **json_kwargs)

    @property
    def has_classic_shadowsocks(self) -> bool:
        return any(
            inbound["protocol"] == "shadowsocks" and not inbound["is_2022"]
            for inbound in self._inbounds_by_tag.values()
        )

    @property
    def inbounds_by_tag(self) -> dict:
        """Get inbounds by tag."""
        return self._inbounds_by_tag

    @property
    def inbounds(self) -> list[str]:
        """Get inbounds by tag."""
        return self._inbounds

    @property
    def protocols(self) -> frozenset[ProxyProtocol]:
        return self._protocols

    @property
    def type(self) -> str:
        return self._type

    def to_json(self) -> dict:
        """Convert the config to a JSON-serializable dictionary."""
        return {
            "type": self.type,
            "config": dict(self),
            "exclude_inbound_tags": list(self.exclude_inbound_tags),
            "fallbacks_inbound_tags": list(self.fallbacks_inbound_tags),
            "inbounds": self.inbounds,
            "inbounds_by_tag": self.inbounds_by_tag,
        }

    @classmethod
    def from_json(cls, data: dict) -> XRayConfig:
        """Reconstruct the config from a dictionary."""
        fallback_tags = data.get("fallbacks_inbound_tags")
        if fallback_tags is None:
            fallback_tags = []

        instance = cls(
            config=data.get("config", {}),
            exclude_inbound_tags=set(data.get("exclude_inbound_tags", [])),
            fallbacks_inbound_tags=set(fallback_tags),
            skip_validation=True,
        )
        if "inbounds" in data:
            instance._inbounds = data["inbounds"]
        if "inbounds_by_tag" in data:
            instance._inbounds_by_tag = data["inbounds_by_tag"]
        instance._protocols = _protocols_from_inbounds_by_tag(instance._inbounds_by_tag)
        return instance

    def copy(self):
        """Copy the config."""
        return deepcopy(self)
