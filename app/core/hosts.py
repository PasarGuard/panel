import json
from asyncio import Lock
from copy import deepcopy

import nats
from aiocache import cached
from nats.js.client import JetStreamContext
from nats.js.errors import KeyWrongLastSequenceError
from nats.js.kv import KeyValue
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import on_shutdown, on_startup
from app.core.manager import core_manager
from app.db import GetDB
from app.db.crud.host import get_hosts, upsert_inbounds
from app.db.models import ProxyHost, ProxyHostSecurity
from app.models.host import (
    BaseHost,
    FinalMask,
    HostResponse,
    TransportSettings,
    WireGuardHostOverrides,
    dump_final_mask_for_xray,
)
from app.models.subscription import (
    GRPCTransportConfig,
    KCPTransportConfig,
    MasqueTransportConfig,
    QUICTransportConfig,
    SubscriptionInboundData,
    TCPTransportConfig,
    TLSConfig,
    WebSocketTransportConfig,
    XDriveTransportConfig,
    XHTTPTransportConfig,
)
from app.nats import is_multi_worker, is_nats_enabled
from app.nats.client import setup_nats_kv
from app.nats.kv_cas import is_kv_miss
from app.nats.message import MessageTopic
from app.nats.router import SnapshotNotWritten, router
from app.subscription.base import normalize_and_remove_none_values
from app.subscription.config_cache import clear_sub_config_cache
from app.utils.crypto import public_key_pins
from app.utils.logger import get_logger
from config import runtime_settings
from role import Role

logger = get_logger("host-manager")


def _mtproto_unserved_reason(
    link_type: str, inbound_config: dict, link_domains: list[str], addresses: list[str]
) -> str:
    """Why the core no longer serves an MTProto host's link type ("" when it does); saving refuses these."""
    if link_type == "web":
        vhosts = {str(vhost.get("host") or "").strip().lower() for vhost in inbound_config.get("web_vhosts") or []}
        if not any(address.strip().lower() in vhosts for address in addresses):
            return "no WEB vhost of the core matches its address"
        return ""
    if not inbound_config.get("native", True):
        return "the core has no native listener"
    if link_type == "auto":
        return ""
    if not (inbound_config.get("modes") or {}).get(link_type):
        return f'mode "{link_type}" is off in the core'
    if link_type == "tls" and not link_domains:
        return "none of its SNI values is a fake TLS domain of the core"
    return ""


def _string_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = value.keys()
    try:
        return [str(item) for item in value]
    except TypeError:
        return [str(value)]


# Finalmask layer types that only the server applies. Xray v26.10.21 added "filter" for tcp and udp
# masks (allowed and blocked source IPs): older clients reject the whole config, and the lists are the admin's.
_SERVER_ONLY_FINALMASK_TYPES = frozenset({"filter"})


def _is_server_only_finalmask_layer(layer) -> bool:
    if not isinstance(layer, dict):
        return False
    layer_type = layer.get("type")
    return isinstance(layer_type, str) and layer_type.strip().lower() in _SERVER_ONLY_FINALMASK_TYPES


def _client_finalmask(finalmask):
    """Return an inbound finalmask without its server-only layers, for client configs.

    Drop server-only ``tcp`` and ``udp`` layers, and a list that ends up empty. Everything else
    is kept in order. When nothing usable is left, return None (no finalmask). A finalmask
    without server-only layers is returned unchanged. The input is never mutated.
    """
    if not isinstance(finalmask, dict):
        return finalmask

    result = None
    for key in ("tcp", "udp"):
        layers = finalmask.get(key)
        if not isinstance(layers, list):
            continue
        kept = [layer for layer in layers if not _is_server_only_finalmask_layer(layer)]
        # Server authorization and login data must never be copied into a client subscription.
        changed = len(kept) != len(layers)
        for i, layer in enumerate(kept):
            if not isinstance(layer, dict) or layer.get("type") != "xmc":
                continue
            settings = layer.get("settings")
            if isinstance(settings, dict) and isinstance(settings.get("yggdrasil"), dict):
                client = {"api": settings["yggdrasil"].get("api")}
                kept[i] = {**layer, "settings": {**settings, "yggdrasil": client}}
                changed = True
        if not changed:
            continue
        if result is None:
            result = dict(finalmask)
        if kept:
            result[key] = kept
        else:
            del result[key]

    if result is None:
        return finalmask
    if not any(value not in (None, "", [], {}) for value in result.values()):
        return None
    return result


def _normalize_finalmask_link(final_mask_settings: FinalMask | dict | str | None) -> str | None:
    if not final_mask_settings:
        return None
    fms = None
    if isinstance(final_mask_settings, (FinalMask, dict)):
        fms = dump_final_mask_for_xray(final_mask_settings)
    elif isinstance(final_mask_settings, str):
        try:
            fms = json.loads(final_mask_settings)
        except Exception:
            return final_mask_settings
        if isinstance(fms, dict):
            fms = dump_final_mask_for_xray(fms)

    if isinstance(fms, dict):
        # Empty paddings explicitly disables the XMC preset, unlike an absent list.
        for layer in fms.get("tcp") or []:
            if isinstance(layer, dict) and layer.get("type") == "xmc":
                settings = layer.get("settings")
                if isinstance(settings, dict) and settings.get("paddings") == []:
                    settings["noPadding"] = True
        fms = normalize_and_remove_none_values(fms)

    if fms:
        return json.dumps(fms, separators=(",", ":"))
    return None


async def _prepare_subscription_inbound_data(
    host: BaseHost,
    down_settings: SubscriptionInboundData | None = None,
    omit_download_settings: bool = False,
) -> SubscriptionInboundData:
    """Merge host overrides with inbound defaults for subscription generation.

    Return reusable TLS and transport settings, retaining address and port
    candidates for selection on each request. ``down_settings`` supplies a
    prepared download host for an xHTTP host with xHTTP settings.
    ``omit_download_settings`` serves the host without download settings, not
    even the inbound's, for a host whose own download host is unusable. For MASQUE,
    absent or empty host DNS settings fall back to inbound DNS; entries are
    stripped and blank entries removed. Explicit host HTTP headers, including
    an empty mapping, override inbound headers for MASQUE and xHTTP.

    Raises:
        TypeError: The host's inbound tag does not resolve in the core manager.
        ValueError: A port cannot be parsed or merged settings fail model validation.
    """
    # Get inbound configuration
    inbound_config = await core_manager.get_inbound_by_tag(host.inbound_tag)
    protocol = inbound_config["protocol"]

    ts = host.transport_settings
    if isinstance(ts, dict):
        ts = TransportSettings.model_validate(ts) if ts else None

    network = inbound_config.get("network", "tcp")
    path = host.path or inbound_config.get("path", "")
    masque_remote_dns = []
    if protocol == "masque":
        host_dns = ts.masque_settings.remote_dns if ts and ts.masque_settings else None
        masque_remote_dns = [dns.strip() for dns in _string_list(host_dns) if dns.strip()]
        if not masque_remote_dns:
            masque_remote_dns = [dns.strip() for dns in _string_list(inbound_config.get("remote_dns")) if dns.strip()]

    # The host FinalMask model only accepts client mask types; the inbound finalmask is the server's config
    final_mask_settings = (
        host.final_mask_settings if host.final_mask_settings else _client_finalmask(inbound_config.get("finalmask"))
    )
    if isinstance(final_mask_settings, FinalMask):
        # Dump with aliases once, so builders and the NATS KV copy see Xray field names
        final_mask_settings = final_mask_settings.model_dump(by_alias=True, exclude_none=True, mode="json")
    finalmask_link = _normalize_finalmask_link(final_mask_settings)

    if protocol == "wireguard":
        wg_over: WireGuardHostOverrides | None = host.wireguard_overrides
        if wg_over is None:
            wg_over = WireGuardHostOverrides()

        default_allowed = ["0.0.0.0/0", "::/0"]
        allowed_ips = (
            list(wg_over.allowed_ips)
            if wg_over.allowed_ips is not None and len(wg_over.allowed_ips) > 0
            else list(default_allowed)
        )

        keepalive = None
        if wg_over.keepalive_seconds is not None:
            keepalive = wg_over.keepalive_seconds if wg_over.keepalive_seconds > 0 else None

        reserved = wg_over.reserved.strip() if wg_over.reserved else inbound_config.get("reserved")

        dns = list(wg_over.dns) if wg_over.dns else None

        return SubscriptionInboundData(
            remark=host.remark,
            inbound_tag=host.inbound_tag,
            protocol=protocol,
            address=list(host.address) if host.address else ["{SERVER_IP}"],
            port=[host.port] if host.port else [inbound_config.get("listen_port")],
            network=network,
            tls_config=TLSConfig(),
            transport_config=TCPTransportConfig(path="", host=[]),
            mux_settings=None,
            wireguard_public_key=inbound_config.get("public_key", ""),
            wireguard_pre_shared_key=inbound_config.get("pre_shared_key", None),
            wireguard_local_address=inbound_config.get("address", []) or [],
            wireguard_allowed_ips=allowed_ips,
            wireguard_keepalive=keepalive,
            wireguard_mtu=wg_over.mtu if wg_over.mtu is not None else inbound_config.get("mtu"),
            wireguard_reserved=reserved,
            wireguard_dns=dns,
            fragment_settings=host.fragment_settings.model_dump() if host.fragment_settings else None,
            finalmask=final_mask_settings,
            finalmask_link=finalmask_link,
            priority=host.priority,
            status=list(host.status) if host.status else None,
            subscription_templates=host.subscription_templates.model_dump(exclude_none=True)
            if host.subscription_templates
            else None,
        )

    if protocol == "mtproto":
        listen_port = inbound_config.get("listen_port") or inbound_config.get("port")
        link_type = ts.mtproto_settings.link_type if ts and ts.mtproto_settings else "auto"
        tls_domain = str(inbound_config.get("tls_domain") or "")
        # A host SNI the core no longer serves as a fake TLS domain would give a dead link
        core_domains = {domain.lower() for domain in inbound_config.get("tls_domains") or []}
        link_domains = _string_list(host.sni) if host.sni else [tls_domain]
        link_domains = [domain for domain in link_domains if domain and domain.lower() in core_domains]
        if reason := _mtproto_unserved_reason(link_type, inbound_config, link_domains, _string_list(host.address)):
            logger.warning(f'MTProto host "{host.id}" gives no link: {reason}')
        return SubscriptionInboundData(
            remark=host.remark,
            inbound_tag=host.inbound_tag,
            protocol=protocol,
            address=list(host.address) if host.address else ["{SERVER_IP}"],
            port=[host.port] if host.port else [listen_port],
            network="tcp",
            tls_config=TLSConfig(),
            transport_config=TCPTransportConfig(path="", host=[]),
            mux_settings=None,
            mtproto_modes=dict(inbound_config.get("modes") or {}),
            mtproto_tls_domain=tls_domain,
            mtproto_link_type=link_type,
            mtproto_link_domains=link_domains,
            mtproto_native=bool(inbound_config.get("native", True)),
            mtproto_web_vhosts=list(inbound_config.get("web_vhosts") or []),
            priority=host.priority,
            status=list(host.status) if host.status else None,
            subscription_templates=host.subscription_templates.model_dump(exclude_none=True)
            if host.subscription_templates
            else None,
        )

    sni_list = _string_list(host.sni) if host.sni else _string_list(inbound_config.get("sni", []))
    host_list = _string_list(host.host) if host.host else _string_list(inbound_config.get("host", []))
    address_list = _string_list(host.address) if host.address else []

    # Get Reality fields from inbound if applicable
    reality_pbk = inbound_config.get("pbk", "")
    reality_sid = inbound_config.get("sid", "")
    reality_sids = inbound_config.get("sids", [])
    mldsa65_verify = inbound_config.get("mldsa65Verify")
    reality_spx = inbound_config.get("spx") or ""  # Convert None to empty string

    # Merge TLS settings: host overrides inbound defaults
    tls_value = None if host.security == ProxyHostSecurity.inbound_default else host.security.value
    if tls_value is None:
        tls_value = inbound_config.get("tls", "none")

    pinned_peer_cert_sha256 = (
        host.pinned_peer_cert_sha256 if host.pinned_peer_cert_sha256 else inbound_config.get("pinnedPeerCertSha256", "")
    )
    verify_peer_cert_by_name = _string_list(host.verify_peer_cert_by_name) if host.verify_peer_cert_by_name else []
    ech = host.ech
    xray_ech = ech.xray if ech else None
    mihomo_ech = ech.mihomo if ech else None
    sing_box_ech = ech.sing_box if ech else None
    ech_query_strategy = (xray_ech.query_strategy if xray_ech else None) or inbound_config.get("echForceQuery")
    alpn_list = [alpn.value for alpn in host.alpn] if host.alpn else inbound_config.get("alpn", [])
    fp = host.fingerprint.value if host.fingerprint.value not in ("none", "") else inbound_config.get("fp")
    fp = fp or ("chrome" if tls_value == "reality" else "")

    ais = host.allowinsecure if host.allowinsecure is not None else inbound_config.get("allowinsecure", False)

    # Create TLS config once with merged data
    tls_config = TLSConfig(
        tls=tls_value if tls_value != "none" else None,
        sni=sni_list,
        fingerprint=fp,
        allowinsecure=ais,
        pinned_peer_cert_sha256=pinned_peer_cert_sha256,
        pinned_public_key_sha256=public_key_pins(pinned_peer_cert_sha256, inbound_config.get("key_pins", {})),
        verify_peer_cert_by_name=verify_peer_cert_by_name,
        alpn_list=alpn_list,
        ech_config_list=xray_ech.config_list if xray_ech else None,
        ech_query_strategy=ech_query_strategy,
        mihomo_ech_config=mihomo_ech.config if mihomo_ech else None,
        mihomo_ech_query_server_name=mihomo_ech.query_server_name if mihomo_ech else None,
        sing_box_ech_config=sing_box_ech.config if sing_box_ech else None,
        sing_box_ech_query_server_name=sing_box_ech.query_server_name if sing_box_ech else None,
        reality_public_key=reality_pbk,
        reality_short_id=reality_sid,
        reality_short_ids=reality_sids,
        reality_spx=reality_spx,
        mldsa65_verify=mldsa65_verify,
        cipher_suites=host.cipher_suites,
    )

    # Merge port: host overrides inbound (store as list for random selection)
    if host.port:
        # Host port is always an int
        port_list = [host.port]
    else:
        # Inbound port can be int or comma-separated string like "8080,8443,9090"
        inbound_port = inbound_config.get("port")
        if inbound_port:
            if isinstance(inbound_port, int):
                port_list = [inbound_port]
            elif isinstance(inbound_port, str):
                # Parse comma-separated string
                port_list = [int(p.strip()) for p in inbound_port.split(",") if p.strip()]
            else:
                port_list = []
        else:
            port_list = []

    # Get shadowsocks specific fields from inbound
    is_2022 = inbound_config.get("is_2022", False)
    ss_method = inbound_config.get("method", "")
    ss_password = inbound_config.get("password", "")

    # Get VLESS encryption from inbound
    encryption = inbound_config.get("encryption", "none")

    # Get flow from inbound for subscription generation.
    inbound_flow = inbound_config.get("flow", "")
    if inbound_flow == "none":
        inbound_flow = ""

    # Network comes from inbound, NOT from checking which transport exists on host!
    # Host can have ALL transport configs, inbound determines which one is used

    # Get header_type from inbound (will be used for QUIC, TCP)
    inbound_header_type = inbound_config.get("header_type", "none")

    # Create transport config based on network type from inbound
    # Always create the config, merge host settings with inbound defaults (host overrides inbound)
    if network in ("xhttp", "splithttp"):
        xs = ts.xhttp_settings if ts else None
        mode = inbound_config.get("mode", "")
        if xs:
            if xs.mode is None:
                mode = inbound_config.get("mode", "")
            else:
                mode = xs.mode.value
        transport_config = XHTTPTransportConfig(
            path=path,
            host=host_list,
            mode=mode,
            no_grpc_header=xs.no_grpc_header
            if xs and xs.no_grpc_header is not None
            else inbound_config.get("no_grpc_header"),
            sc_max_each_post_bytes=(
                xs.sc_max_each_post_bytes
                if xs and xs.sc_max_each_post_bytes is not None
                else inbound_config.get("sc_max_each_post_bytes")
            ),
            sc_min_posts_interval_ms=(
                xs.sc_min_posts_interval_ms
                if xs and xs.sc_min_posts_interval_ms is not None
                else inbound_config.get("sc_min_posts_interval_ms")
            ),
            x_padding_bytes=xs.x_padding_bytes
            if xs and xs.x_padding_bytes is not None
            else inbound_config.get("x_padding_bytes"),
            x_padding_obfs_mode=(
                xs.x_padding_obfs_mode
                if xs and xs.x_padding_obfs_mode is not None
                else inbound_config.get("x_padding_obfs_mode")
            ),
            x_padding_key=xs.x_padding_key
            if xs and xs.x_padding_key is not None
            else inbound_config.get("x_padding_key"),
            x_padding_header=(
                xs.x_padding_header
                if xs and xs.x_padding_header is not None
                else inbound_config.get("x_padding_header")
            ),
            x_padding_placement=(
                xs.x_padding_placement
                if xs and xs.x_padding_placement is not None
                else inbound_config.get("x_padding_placement")
            ),
            x_padding_method=(
                xs.x_padding_method
                if xs and xs.x_padding_method is not None
                else inbound_config.get("x_padding_method")
            ),
            uplink_http_method=(
                xs.uplink_http_method
                if xs and xs.uplink_http_method is not None
                else inbound_config.get("uplink_http_method")
            ),
            session_placement=(
                xs.session_placement
                if xs and xs.session_placement is not None
                else inbound_config.get("session_placement")
            ),
            session_key=xs.session_key if xs and xs.session_key is not None else inbound_config.get("session_key"),
            session_id_table=(
                xs.session_id_table
                if xs and xs.session_id_table is not None
                else inbound_config.get("session_id_table")
            ),
            session_id_length=(
                xs.session_id_length
                if xs and xs.session_id_length is not None
                else inbound_config.get("session_id_length")
            ),
            seq_placement=(
                xs.seq_placement if xs and xs.seq_placement is not None else inbound_config.get("seq_placement")
            ),
            seq_key=xs.seq_key if xs and xs.seq_key is not None else inbound_config.get("seq_key"),
            uplink_data_placement=(
                xs.uplink_data_placement
                if xs and xs.uplink_data_placement is not None
                else inbound_config.get("uplink_data_placement")
            ),
            uplink_data_key=(
                xs.uplink_data_key if xs and xs.uplink_data_key is not None else inbound_config.get("uplink_data_key")
            ),
            uplink_chunk_size=(
                xs.uplink_chunk_size
                if xs and xs.uplink_chunk_size is not None
                else inbound_config.get("uplink_chunk_size")
            ),
            xmux=xs.xmux.model_dump(by_alias=True, exclude_none=True) if xs and xs.xmux else inbound_config.get("xmux"),
            download_settings=None
            if omit_download_settings
            else (down_settings if xs and down_settings else inbound_config.get("download_settings")),
            http_headers=host.http_headers if host.http_headers is not None else inbound_config.get("http_headers"),
            random_user_agent=host.random_user_agent,
        )
    elif network in ("grpc", "gun"):
        gs = ts.grpc_settings if ts else None
        transport_config = GRPCTransportConfig(
            path=path,
            host=host_list,
            multi_mode=gs.multi_mode if gs else False,
            idle_timeout=gs.idle_timeout if gs else None,
            health_check_timeout=gs.health_check_timeout if gs else None,
            permit_without_stream=gs.permit_without_stream if gs else False,
            initial_windows_size=gs.initial_windows_size if gs else None,
            http_headers=host.http_headers,
            random_user_agent=host.random_user_agent,
        )
    elif network == "kcp":
        ks = ts.kcp_settings if ts else None
        inbound_mtu = inbound_config.get("mtu")
        inbound_tti = inbound_config.get("tti")
        inbound_uplink_capacity = inbound_config.get("uplink_capacity")
        inbound_downlink_capacity = inbound_config.get("downlink_capacity")
        inbound_congestion = inbound_config.get("congestion")
        inbound_read_buffer_size = inbound_config.get("read_buffer_size")
        inbound_write_buffer_size = inbound_config.get("write_buffer_size")
        transport_config = KCPTransportConfig(
            path="",
            host=[],
            mtu=ks.mtu if ks and ks.mtu is not None else inbound_mtu,
            tti=ks.tti if ks and ks.tti is not None else inbound_tti,
            uplink_capacity=ks.uplink_capacity if ks and ks.uplink_capacity is not None else inbound_uplink_capacity,
            downlink_capacity=ks.downlink_capacity
            if ks and ks.downlink_capacity is not None
            else inbound_downlink_capacity,
            congestion=ks.congestion
            if ks and ks.congestion is not None
            else (inbound_congestion if inbound_congestion is not None else False),
            read_buffer_size=ks.read_buffer_size
            if ks and ks.read_buffer_size is not None
            else inbound_read_buffer_size,
            write_buffer_size=ks.write_buffer_size
            if ks and ks.write_buffer_size is not None
            else inbound_write_buffer_size,
        )
    elif network == "quic":
        qs = ts.quic_settings if ts else None
        transport_config = QUICTransportConfig(
            path=path,
            host=host_list,
            header_type=qs.header if qs else inbound_header_type,
        )
    elif network == "xdrive":
        xs = ts.xdrive_settings if ts else None
        transport_config = XDriveTransportConfig(
            remote_folder=inbound_config.get("xdrive_remote_folder"),
            service=inbound_config.get("xdrive_service"),
            secrets=inbound_config.get("xdrive_secrets"),
            segment_bytes=inbound_config.get("xdrive_segment_bytes"),
            flush_interval_ms=inbound_config.get("xdrive_flush_interval_ms"),
            poll_interval_ms=inbound_config.get("xdrive_poll_interval_ms"),
            max_poll_interval_ms=inbound_config.get("xdrive_max_poll_interval_ms"),
            session_ttl_seconds=inbound_config.get("xdrive_session_ttl_seconds"),
            concurrency=inbound_config.get("xdrive_concurrency"),
            eager_window_ms=inbound_config.get("xdrive_eager_window_ms"),
            hole_timeout_ms=inbound_config.get("xdrive_hole_timeout_ms"),
            template=inbound_config.get("xdrive_template"),
            s3=inbound_config.get("xdrive_s3"),
            xmux=xs.xmux.model_dump(by_alias=True, exclude_none=True)
            if xs and xs.xmux
            else inbound_config.get("xdrive_xmux"),
        )
    elif network in ("ws", "websocket", "httpupgrade"):
        ws = ts.websocket_settings if ts else None
        transport_config = WebSocketTransportConfig(
            path=path,
            host=host_list,
            heartbeat_period=ws.heartbeatPeriod if ws else None,
            http_headers=host.http_headers,
            random_user_agent=host.random_user_agent,
        )
    elif network in ("tcp", "raw", "http", "h2"):
        # TCP/HTTP/H2 all use TCP transport
        tcps = ts.tcp_settings if ts else None
        header_type = inbound_header_type
        if tcps:
            if tcps.header == "":
                header_type = inbound_header_type
            else:
                header_type = tcps.header

        transport_config = TCPTransportConfig(
            path=path,
            host=host_list,
            header_type=header_type,
            request=tcps.request.model_dump(by_alias=True, exclude_none=True) if tcps and tcps.request else None,
            response=tcps.response.model_dump(by_alias=True, exclude_none=True) if tcps and tcps.response else None,
            http_headers=host.http_headers,
            random_user_agent=host.random_user_agent,
        )
    elif network == "masque":
        ms = ts.masque_settings if ts else None
        transport_config = MasqueTransportConfig(
            path=path,
            host=host_list,
            http_headers=host.http_headers if host.http_headers is not None else inbound_config.get("http_headers"),
            xmux=ms.xmux.model_dump(by_alias=True, exclude_none=True) if ms and ms.xmux else None,
        )
    else:
        # Unknown network type, default to TCP
        transport_config = TCPTransportConfig(
            path=path,
            host=host_list,
            header_type=inbound_header_type,
            http_headers=host.http_headers,
            random_user_agent=host.random_user_agent,
        )

    return SubscriptionInboundData(
        remark=host.remark,
        inbound_tag=host.inbound_tag,
        protocol=protocol,
        masque_remote_dns=masque_remote_dns,
        address=address_list,
        port=port_list,  # Store the LIST for random selection!
        network=network,
        tls_config=tls_config,
        transport_config=transport_config,
        mux_settings=host.mux_settings.model_dump(by_alias=True, exclude_none=True) if host.mux_settings else None,
        is_2022=is_2022,
        method=ss_method,
        password=ss_password,
        encryption=encryption,
        vless_route=host.vless_route,
        inbound_flow=inbound_flow,
        random_user_agent=host.random_user_agent,
        use_sni_as_host=host.use_sni_as_host,
        fragment_settings=host.fragment_settings.model_dump() if host.fragment_settings else None,
        finalmask=final_mask_settings,
        finalmask_link=finalmask_link,
        priority=host.priority,
        status=list(host.status) if host.status else None,
        subscription_templates=host.subscription_templates.model_dump(exclude_none=True)
        if host.subscription_templates
        else None,
    )


def _describe(exc: Exception) -> str:
    """Error for the log; a validation error names its fields but not the rejected values."""
    if isinstance(exc, ValidationError):
        fields = {".".join(map(str, error["loc"])) for error in exc.errors(include_input=False)}
        return f"invalid {', '.join(sorted(fields))}"
    return repr(exc)


class HostManager:
    # Workers load this snapshot of prepared hosts at startup and after messages. Bump the key when a release changes
    # what unchanged hosts prepare to, so NATS installs rebuild instead of serving the old data.
    # v3: the inbound finalmask no longer carries server-only "filter" layers ("state_v2" is taken by PR #1020).
    # v4: a disabled, deleted or unserved xHTTP download host is no longer embedded in its parent.
    # v5: a disabled xHTTP download host can still supply settings to its parent.
    # v6: rebuild shared inbound metadata using stable core ID precedence.
    # v8: rebuild prepared hosts after removing legacy Xray fragment and noise output.
    # v9: rebuild prepared hosts with the default method for classic Shadowsocks.
    # v10: rebuild prepared hosts for legacy Shadowsocks inbounds.
    # v11: rebuild prepared hosts with native multiplex and client-only FinalMask projection.
    STATE_CACHE_KEY = "state_v11"
    LEGACY_STATE_CACHE_KEYS = ("state_v8", "state_v9", "state_v10")
    KV_BUCKET_NAME = "host_manager_state"
    RESYNC_ATTEMPTS = 3

    def __init__(self):
        self._hosts = {}
        # Bumped on every change of _hosts, so a rebuild can tell a change landed while it read the database
        self._generation = 0
        self._lock = Lock()
        # Held from reading hosts in the database until they are applied and published
        self._write_lock = Lock()
        self._nats_enabled = is_nats_enabled()
        self._multi_worker = is_multi_worker()
        self._nc: nats.NATS | None = None
        self._js: JetStreamContext | None = None
        self._kv: KeyValue | None = None
        self._logger = get_logger("host-manager")
        self._add_hosts_impl = (
            self._add_hosts_nats if (self._nats_enabled and self._multi_worker) else self._add_hosts_local
        )
        self._remove_host_impl = (
            self._remove_host_nats if (self._nats_enabled and self._multi_worker) else self._remove_host_local
        )

    async def _snapshot_state(self) -> dict[int, dict]:
        async with self._lock:
            return dict(self._hosts)

    @staticmethod
    def _serialize_state(state: dict) -> bytes:
        # Serialize state to JSON using Pydantic model_dump
        serializable_state = {
            str(host_id): (host_data.model_dump() if isinstance(host_data, SubscriptionInboundData) else host_data)
            for host_id, host_data in state.items()
        }
        return json.dumps(serializable_state).encode("utf-8")

    async def _persist_state(self):
        if not self._kv:
            return
        state_bytes = self._serialize_state(await self._snapshot_state())
        try:
            # Keep evidence of rollback writes until the replacement snapshot is stored.
            await self._kv.put(self.STATE_CACHE_KEY, state_bytes)
            # Force older versions to load current hosts from the database on rollback.
            for key in self.LEGACY_STATE_CACHE_KEYS:
                await self._kv.delete(key)
        except Exception as exc:
            self._logger.warning(f"Failed to persist host state to NATS KV: {exc}")

    async def _state_revision(self) -> int | None:
        """Revision of the KV snapshot (0 when there is none); None without KV or when it cannot be read."""
        if not self._kv:
            return None
        try:
            entry = await self._kv.get(self.STATE_CACHE_KEY)
            return entry.revision or 0
        except Exception as exc:
            if is_kv_miss(exc):
                return 0
            self._logger.warning(f"Failed to read host state revision from NATS KV: {exc}")
            return None

    async def _persist_state_if_unchanged(self, state: dict, revision: int) -> bool:
        """Write the snapshot only if nobody wrote one after ``revision`` was read."""
        try:
            if revision == 0:
                await self._kv.create(self.STATE_CACHE_KEY, self._serialize_state(state))
            else:
                await self._kv.update(self.STATE_CACHE_KEY, self._serialize_state(state), last=revision)
            return True
        except KeyWrongLastSequenceError as exc:
            self._logger.debug(f"Host state snapshot changed meanwhile, not overwriting it: {exc!r}")
            return False
        except Exception as exc:
            raise SnapshotNotWritten("host snapshot") from exc

    async def _load_state_from_cache(self, *, check_legacy: bool = False) -> bool:
        if not self._kv:
            return False

        try:
            entry = await self._kv.get(self.STATE_CACHE_KEY)
            if not entry or not entry.value:
                return False

            if check_legacy:
                # JetStream revisions are ordered across keys in the same bucket.
                for key in self.LEGACY_STATE_CACHE_KEYS:
                    try:
                        legacy_entry = await self._kv.get(key)
                    except Exception as exc:
                        if is_kv_miss(exc):
                            continue
                        raise
                    if legacy_entry and (legacy_entry.revision or 0) > (entry.revision or 0):
                        return False

            value = entry.value
            # Deserialize state using JSON
            try:
                cached_state = json.loads(value.decode("utf-8"))
            except json.JSONDecodeError, UnicodeDecodeError:
                self._logger.warning("Failed to decode HostManager state as JSON, ignoring...")
                return False

            # Convert dict values back to SubscriptionInboundData models
            converted_state = {}
            for host_id_str, host_data in cached_state.items():
                try:
                    host_id = int(host_id_str)
                    if isinstance(host_data, dict):
                        converted_state[host_id] = SubscriptionInboundData.model_validate(host_data)
                    else:
                        converted_state[host_id] = host_data
                except ValueError, TypeError:
                    self._logger.warning(f"Failed to convert host data for host ID {host_id_str}: {host_data}")
                    continue

            async with self._lock:
                self._hosts = converted_state
                self._generation += 1
            await self._reset_cache()
            return True
        except Exception as exc:
            if is_kv_miss(exc):
                self._logger.debug("Host manager state cache is empty")
                return False
            self._logger.error(f"Error loading host state from cache: {exc}")
            return False

    async def _reload_from_cache(self):
        loaded = await self._load_state_from_cache()
        if loaded:
            self._logger.debug("HostManager state reloaded from JetStream KV cache")

    async def _handle_host_message(self, data: dict):
        """Handle incoming host messages from router."""
        action = data.get("action")
        if action == "remove":
            host_id = data.get("host_id")
            if host_id:
                await self._remove_host_local(host_id)
            else:
                await self._reload_from_cache()
        elif action == "add":
            host_entry = data.get("host")
            if host_entry:
                await self._add_prepared_hosts_local([(host_entry["id"], host_entry["data"])])
            else:
                await self._reload_from_cache()
        else:
            await self._reload_from_cache()

    async def _publish(self, message: dict):
        """Publish host update message via global router."""
        await router.publish(MessageTopic.HOST, message)

    async def _read_hosts_from_db(self) -> dict:
        async with GetDB() as db:
            db_hosts = await get_hosts(db)
            inbounds_list = await core_manager.get_inbounds()
            hosts = {}
            for host in db_hosts:
                result = await self._prepare_host_entry(db, HostResponse.from_stored(host), inbounds_list)
                if result:
                    hosts[result[0]] = result[1]
        return hosts

    async def resync_from_db(self):
        """Replace every host with the database state, without broadcasting it."""
        for attempt in range(self.RESYNC_ATTEMPTS):
            # Both are taken before the database is read: a change committed after the read shows up
            # as a newer generation (made on this worker) or a newer KV revision (made on any worker)
            revision = await self._state_revision()
            generation = self._generation
            hosts = await self._read_hosts_from_db()

            async with self._lock:
                raced = self._generation != generation
                # The last attempt applies the read anyway: the change it may miss comes back as a message
                if not raced or attempt == self.RESYNC_ATTEMPTS - 1:
                    self._hosts = hosts
                    await self._reset_cache()
            if raced:
                continue
            # A snapshot write made during the outage may be lost too; a starting worker loads it.
            # Not written over a newer snapshot, which may hold a change this read missed.
            if revision is None:
                if self._kv:
                    raise SnapshotNotWritten("host snapshot revision is unreadable")
                return
            if await self._persist_state_if_unchanged(hosts, revision):
                return
        raise SnapshotNotWritten("hosts kept changing while they were reloaded")

    async def setup(self, db: AsyncSession):
        # Register handler with global router
        router.register_handler(MessageTopic.HOST, self._handle_host_message)
        router.register_resync_handler(MessageTopic.HOST, self.resync_from_db)

        # Initialize NATS if enabled
        if self._nats_enabled:
            self._nc, self._js, self._kv = await setup_nats_kv(self.KV_BUCKET_NAME)

        if await self._load_state_from_cache(check_legacy=True):
            # The snapshot outlives a restart, also one after the database was restored or edited
            try:
                await self.resync_from_db()
            except SnapshotNotWritten as exc:
                self._logger.warning(f"Hosts were loaded from the database, but not written to NATS KV: {exc}")
            return

        db_hosts = await get_hosts(db)
        await self.add_hosts(db, db_hosts)

    async def setup_local(self, db: AsyncSession):
        db_hosts = await get_hosts(db)
        await self._add_hosts_local(db, db_hosts)

    async def _reset_cache(self):
        await self.get_hosts.cache.clear()
        clear_sub_config_cache()

    async def _prepare_host_entry(
        self, db: AsyncSession, host: BaseHost, inbounds_list: list[str]
    ) -> tuple[int, SubscriptionInboundData] | None:
        if host.is_disabled or (host.inbound_tag not in inbounds_list):
            return None
        if invalid := getattr(host, "invalid_settings", None):
            # Without them the host would be served with settings nobody chose
            self._logger.error(f'Skipping host "{host.id}", its stored settings are invalid: {", ".join(invalid)}')
            return None

        # Handle downstream for xhttp. A disabled host can still supply download settings,
        # although it is not served as a standalone host. Without an existing, served download host,
        # clients use this host both ways: the inbound's own downloadSettings only apply to hosts without one.
        downstream_data = None
        has_download_host = False
        if (
            host.transport_settings
            and host.transport_settings.xhttp_settings
            and (ds_host := host.transport_settings.xhttp_settings.download_settings)
        ):
            has_download_host = True
            downstream = next(iter(await self._read_hosts(db, [ds_host])), None)
            if downstream is None or downstream.inbound_tag not in inbounds_list:
                self._logger.warning(
                    f'Download host "{ds_host}" of host "{host.id}" is missing or its inbound is gone, '
                    "serving the host without it"
                )
            else:
                try:
                    downstream_base = HostResponse.from_stored(downstream)
                    if downstream_base.invalid_settings:
                        raise ValueError(f"invalid stored settings {', '.join(downstream_base.invalid_settings)}")
                    downstream_data = await _prepare_subscription_inbound_data(downstream_base)
                except Exception as exc:
                    self._logger.warning(
                        f'Download host "{ds_host}" of host "{host.id}" is invalid, serving the host without it: {_describe(exc)}'
                    )

        try:
            subscription_data = await _prepare_subscription_inbound_data(
                host, downstream_data, omit_download_settings=has_download_host and downstream_data is None
            )
        except Exception as exc:
            # One broken host must not abort a full refresh or the startup rebuild
            self._logger.error(
                f'Skipping host "{host.id}", its subscription settings cannot be prepared: {_describe(exc)}'
            )
            return None

        # Return subscription data directly
        return host.id, subscription_data

    async def add_host(self, db: AsyncSession, host: BaseHost):
        await self.add_hosts(db, [host])

    @staticmethod
    async def _read_hosts(db: AsyncSession, host_ids: list[int]) -> list[ProxyHost]:
        """Read hosts from the database, also when the session already holds older copies of them."""
        stmt = select(ProxyHost).where(ProxyHost.id.in_(host_ids)).execution_options(populate_existing=True)
        return list((await db.execute(stmt)).scalars())

    async def add_hosts(self, db: AsyncSession, hosts: list[BaseHost]):
        """Serve these hosts as the database holds them now, which may be newer than what the caller read."""
        host_ids = list(dict.fromkeys(host.id for host in hosts))
        # Nobody waits for the lock with an open transaction: it would keep a connection and an old snapshot
        await db.commit()
        async with self._write_lock:
            current = {host.id: host for host in await self._read_hosts(db, host_ids)}
            await self._add_hosts_impl(db, [current[host_id] for host_id in host_ids if host_id in current])
            for host_id in host_ids:
                if host_id not in current:
                    await self._remove_host_impl(host_id)

    async def _add_prepared_hosts_local(self, prepared_hosts: list[tuple[int, SubscriptionInboundData | dict]]):
        async with self._lock:
            for host_id, host_data in prepared_hosts:
                self._hosts.pop(host_id, None)
                # Ensure we store SubscriptionInboundData models, not dicts
                if isinstance(host_data, dict):
                    self._hosts[host_id] = SubscriptionInboundData.model_validate(host_data)
                else:
                    self._hosts[host_id] = host_data
            self._generation += 1
            await self._reset_cache()

    async def _prepare_host_updates(
        self, db: AsyncSession, hosts: list[BaseHost]
    ) -> tuple[list[tuple[int, SubscriptionInboundData]], list[int]]:
        serialized_hosts = [HostResponse.from_stored(host) for host in hosts]
        inbounds_list = await core_manager.get_inbounds()
        await upsert_inbounds(db, inbounds_list)
        await db.commit()

        prepared_hosts = []
        hosts_to_remove = []
        for host in serialized_hosts:
            result = await self._prepare_host_entry(db, host, inbounds_list)
            if result:
                prepared_hosts.append(result)
            else:
                hosts_to_remove.append(host.id)
        return prepared_hosts, hosts_to_remove

    async def _apply_host_updates(
        self, prepared_hosts: list[tuple[int, SubscriptionInboundData]], hosts_to_remove: list[int]
    ):
        await self._add_prepared_hosts_local(prepared_hosts)

        async with self._lock:
            for host_id in hosts_to_remove:
                self._hosts.pop(host_id, None)
            self._generation += 1
            await self._reset_cache()

        await self._persist_state()

    async def _add_hosts_local(self, db: AsyncSession, hosts: list[BaseHost]):
        prepared_hosts, hosts_to_remove = await self._prepare_host_updates(db, hosts)
        await self._apply_host_updates(prepared_hosts, hosts_to_remove)

    async def _add_hosts_nats(self, db: AsyncSession, hosts: list[BaseHost]):
        prepared_hosts, hosts_to_remove = await self._prepare_host_updates(db, hosts)

        # Publish messages - all workers will process via listener
        for host_id, host_data in prepared_hosts:
            # Convert model to dict for JSON serialization
            serialized_data = host_data.model_dump()
            await self._publish({"action": "add", "host": {"id": host_id, "data": serialized_data}})
        for host_id in hosts_to_remove:
            await self._publish({"action": "remove", "host_id": host_id})

        # Keep local state in sync immediately, while still broadcasting via NATS.
        await self._apply_host_updates(prepared_hosts, hosts_to_remove)
        await self._reset_cache()

    async def remove_host(self, id: int):
        async with self._write_lock:
            await self._remove_host_impl(id)

    async def _remove_host_local(self, id: int):
        async with self._lock:
            self._hosts.pop(id, None)
            self._generation += 1
            await self._reset_cache()
        await self._persist_state()

    async def _remove_host_nats(self, id: int):
        await self._publish({"action": "remove", "host_id": id})
        await self._remove_host_local(id)

    @cached(ttl=10)
    async def get_hosts(self) -> dict[int, SubscriptionInboundData]:
        async with self._lock:
            # Return hosts sorted by priority (accessing from subscription_data model)
            sorted_hosts = dict(sorted(self._hosts.items(), key=lambda x: x[1].priority))
            return deepcopy(sorted_hosts)


host_manager: HostManager = HostManager()


@on_startup
async def initialize_hosts():
    if runtime_settings.role == Role.NODE:
        return
    async with GetDB() as db:
        await host_manager.setup(db)


@on_shutdown
async def shutdown_hosts():
    if runtime_settings.role == Role.NODE:
        return
    # Close NATS connection
    if host_manager._nc:
        await host_manager._nc.close()
