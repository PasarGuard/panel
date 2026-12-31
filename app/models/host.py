import re
from copy import deepcopy
from enum import Enum
from ipaddress import ip_address, ip_network
from string import Formatter
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

from app.db.models import ProxyHostALPN, ProxyHostFingerprint, ProxyHostSecurity, UserStatus
from app.utils.helpers import MAX_FORMAT_SPEC_NUMBER, has_oversized_format_spec

from .validators import ListValidator, StringArrayValidator


class XHttpModes(str, Enum):
    auto = "auto"
    packet_up = "packet-up"
    stream_up = "stream-up"
    stream_one = "stream-one"


class MultiplexProtocol(str, Enum):
    smux = "smux"
    yamux = "yamux"
    h2mux = "h2mux"


class XUDP(str, Enum):
    reject = "reject"
    allow = "allow"
    skip = "skip"


class ECHQueryStrategy(str, Enum):
    none = "none"
    half = "half"
    full = "full"


class XrayECHSettings(BaseModel):
    """Xray-specific ECH settings."""

    config_list: str | None = Field(default=None)
    query_strategy: ECHQueryStrategy | None = Field(default=None)


class ClientECHSettings(BaseModel):
    """ECH settings shared by Mihomo and sing-box clients."""

    config: str | None = Field(default=None)
    query_server_name: str | None = Field(default=None, max_length=255)


class ECHSettings(BaseModel):
    """Per-client ECH settings stored together on a host."""

    xray: XrayECHSettings | None = Field(default=None)
    mihomo: ClientECHSettings | None = Field(default=None)
    sing_box: ClientECHSettings | None = Field(default=None)


class SingBoxFragmentSettings(BaseModel):
    fragment: bool = Field(default=False)
    fragment_fallback_delay: str = Field("", pattern=r"^$|^\d+ms$")
    record_fragment: bool = Field(default=False)


class FragmentSettings(BaseModel):
    sing_box: SingBoxFragmentSettings | None = Field(default=None)


class FinalMaskBaseModel(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True, use_enum_values=True)


class FinalMaskFragmentSettings(FinalMaskBaseModel):
    packets: str | None = Field(default=None, pattern=r"^$|^(:?tlshello|[\d-]{1,16})$")
    lengths: list[str | int] | None = Field(default=None)
    delays: list[str | int] | None = Field(default=None)
    max_split: str | int | None = Field(default=None, alias="maxSplit")

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_fields(cls, value):
        if not isinstance(value, dict):
            return value

        value = {**value}

        length = value.pop("length", None)
        existing_lengths = value.get("lengths")
        if length is not None and (not isinstance(existing_lengths, list) or len(existing_lengths) == 0):
            value["lengths"] = [length]

        # FinalMask uses "delay"/"delays"; older UI used Freedom-style "interval"
        delay = value.pop("delay", None)
        interval = value.pop("interval", None)
        legacy_delay = delay if delay not in (None, "") else interval
        existing_delays = value.get("delays")
        if legacy_delay not in (None, "") and (not isinstance(existing_delays, list) or len(existing_delays) == 0):
            value["delays"] = [legacy_delay]

        return value


class FinalMaskTcpType(str, Enum):
    header_custom = "header-custom"
    fragment = "fragment"
    tsudoku = "tsudoku"
    xmc = "xmc"
    proxy_protocol = "proxy-protocol"


class FinalMaskUdpType(str, Enum):
    header_custom = "header-custom"
    mkcp_legacy = "mkcp-legacy"
    noise = "noise"
    salamander = "salamander"
    tsudoku = "tsudoku"
    xdns = "xdns"
    turn = "turn"
    xicmp = "xicmp"
    realm = "realm"
    udphop = "udphop"

    # Legacy aliases
    header_dns = "header-dns"
    header_dtls = "header-dtls"
    header_srtp = "header-srtp"
    header_utp = "header-utp"
    header_wechat = "header-wechat"
    header_wireguard = "header-wireguard"
    mkcp_original = "mkcp-original"
    mkcp_aes128gcm = "mkcp-aes128gcm"


class FinalMaskQuicCongestion(str, Enum):
    reno = "reno"
    bbr = "bbr"
    brutal = "brutal"
    force_brutal = "force-brutal"


class FinalMaskNoiseItem(FinalMaskBaseModel):
    """Packet camouflage item used by FinalMask. Unlike Freedom noise, this has no apply_to."""

    type: str | None = Field(default=None, pattern=r"^$|^(:?array|str|base64|hex)$")
    packet: str | list[int] | None = Field(default=None)
    delay: str | int | None = Field(default=None)
    rand: int | str | None = Field(default=None)
    rand_range: str | None = Field(default=None, alias="randRange", pattern=r"^\d{1,16}(-\d{1,16})?$")


class FinalMaskNoiseMaskItem(FinalMaskNoiseItem):
    """Packet item of the UDP noise mask. Unlike header-custom items, it also accepts exp, a packet template."""

    type: str | None = Field(default=None, pattern=r"^$|^(:?array|str|base64|hex|exp)$")

    @model_validator(mode="after")
    def validate_exp_packet(self):
        """Xray parses an exp packet as a template string and rejects a missing or blank one."""
        if self.type == "exp" and not (isinstance(self.packet, str) and self.packet.strip()):
            raise ValueError("exp noise needs a non-empty packet template string")
        return self


def _numeric_string_to_int(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdecimal():
            return int(text)
    return value


def _parse_int_range(value: str, *, maximum: int) -> tuple[int, int]:
    parts = value.split("-")
    if len(parts) > 2 or not all(part.isdecimal() for part in parts):
        raise ValueError(f"'{value}' is not an integer or a range like 5-10")
    low, high = int(parts[0]), int(parts[-1])
    if low > high:
        raise ValueError(f"'{value}' has a lower bound above the upper bound")
    if high > maximum:
        raise ValueError(f"'{value}' is above the maximum of {maximum}")
    return low, high


class FinalMaskHeaderCustomItemBase(FinalMaskBaseModel):
    type: str | None = Field(default=None, pattern=r"^$|^(?:array|str|base64|hex)$")
    packet: str | list[int] | None = Field(default=None)
    rand: int | None = Field(default=None, ge=0, le=2_147_483_647)
    rand_range: str | None = Field(default=None, alias="randRange", pattern=r"^\d{1,16}(-\d{1,16})?$")

    @field_validator("rand", mode="before")
    @classmethod
    def normalize_rand(cls, value):
        return _numeric_string_to_int(value)

    @field_validator("rand_range")
    @classmethod
    def check_rand_range(cls, value: str | None):
        """Xray converts both bounds of randRange to a byte."""
        if value is not None:
            _parse_int_range(value, maximum=255)
        return value


class FinalMaskUdpHeaderCustomItem(FinalMaskHeaderCustomItemBase):
    @model_validator(mode="before")
    @classmethod
    def drop_delay(cls, value):
        """Xray's UDP header-custom item has no delay field."""
        if isinstance(value, dict) and "delay" in value:
            return {key: item for key, item in value.items() if key != "delay"}
        return value


class FinalMaskTcpHeaderCustomItem(FinalMaskHeaderCustomItemBase):
    delay: int | str | None = Field(default=None)

    @field_validator("delay", mode="before")
    @classmethod
    def normalize_delay(cls, value):
        return _numeric_string_to_int(value)

    @field_validator("delay")
    @classmethod
    def check_delay(cls, value: int | str | None):
        """A string delay is a range such as "5-10"; Xray cannot parse anything else."""
        if isinstance(value, str):
            _parse_int_range(value, maximum=2_147_483_647)
        return value


class FinalMaskTcpHeaderCustomSettings(FinalMaskBaseModel):
    clients: list[list[FinalMaskTcpHeaderCustomItem]] | None = Field(default=None)
    servers: list[list[FinalMaskTcpHeaderCustomItem]] | None = Field(default=None)
    errors: list[list[FinalMaskTcpHeaderCustomItem]] | None = Field(default=None)


class FinalMaskUdpHeaderCustomSettings(FinalMaskBaseModel):
    client: list[FinalMaskUdpHeaderCustomItem] | None = Field(default=None)
    server: list[FinalMaskUdpHeaderCustomItem] | None = Field(default=None)


class FinalMaskPasswordSettings(FinalMaskBaseModel):
    password: str | None = Field(default=None)


class FinalMaskTsudokuSettings(FinalMaskBaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(pattern=r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
    padding_rate: float | None = Field(None, alias="paddingRate", ge=0, le=1)
    low_entropy: bool | None = Field(None, alias="lowEntropy")


class FinalMaskXmcProfile(FinalMaskBaseModel):
    username: str
    uuid: str
    textures_value: str = Field(alias="texturesValue")
    textures_signature: str = Field(alias="texturesSignature")


class FinalMaskProxyProtocolSettings(FinalMaskBaseModel):
    version: Literal[1, 2] = 2


class FinalMaskTurnServer(FinalMaskBaseModel):
    server: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)

    @field_validator("server")
    @classmethod
    def validate_turn_address(cls, value: str):
        from urllib.parse import parse_qs, urlsplit

        address, _, query = value.strip().partition("?")
        if address.lower().startswith("turn:"):
            address = address[5:].removeprefix("//")
        if (
            not address
            or "/" in address
            or "@" in address
            or any(t.lower() != "udp" for t in parse_qs(query, keep_blank_values=True).get("transport", []))
        ):
            raise ValueError("Expected a UDP TURN server address")
        try:
            ip_address(address)
        except ValueError:
            parsed = urlsplit("//" + address)
            if not parsed.hostname or parsed.port == 0:
                raise ValueError("Invalid TURN host or port")
        return value


class FinalMaskTurnSettings(FinalMaskBaseModel):
    servers: list[FinalMaskTurnServer] = Field(min_length=1)
    timeout: int | None = None
    lifetime: int | None = None
    idle: int | None = None
    no_channel_bind: bool | None = Field(None, alias="noChannelBind")


class FinalMaskXmcPadding(FinalMaskBaseModel):
    direction: Literal["c2s", "s2c"]
    length: str = Field(pattern=r"^\d+(-\d+)?$")
    delay: str | None = Field(None, pattern=r"^\d+(-\d+)?$")


class FinalMaskYggdrasil(FinalMaskBaseModel):
    api: str = Field(pattern=r"^https?://[^/?#\s]+(/[^?#\s]*)?$")
    username: str | None = None
    password: str | None = None
    player: str | None = None

    @model_validator(mode="after")
    def check_credentials(self):
        if bool(self.username) != bool(self.password):
            raise ValueError("Yggdrasil requires username and password together")
        return self


class FinalMaskXmcSettings(FinalMaskBaseModel):
    paddings: list[FinalMaskXmcPadding] | None = None
    no_padding: bool | None = Field(None, alias="noPadding")
    protocol_version: int | None = Field(None, alias="protocolVersion", ge=0)
    data_channel: str | None = Field(None, alias="dataChannel")
    padding_channel: str | None = Field(None, alias="paddingChannel")
    yggdrasil: FinalMaskYggdrasil | None = None

    @model_validator(mode="after")
    def check_padding(self):
        if self.no_padding and self.paddings:
            raise ValueError("noPadding conflicts with a nonempty XMC padding schedule")
        return self

    hostname: str | None = Field(default=None)
    password: str | None = Field(default=None)
    profiles: list[FinalMaskXmcProfile] | None = Field(default=None)
    usernames: list[str] | None = Field(default=None)


class FinalMaskDomainSettings(FinalMaskBaseModel):
    domain: str | None = Field(default=None)


class FinalMaskXdnsDomain(FinalMaskBaseModel):
    alphabet: str | None = None

    @field_validator("alphabet")
    @classmethod
    def validate_alphabet(cls, value: str | None):
        if value and (len(value) != 32 or not value.isascii() or not value.isalnum() or len(set(value.lower())) != 32):
            raise ValueError("XDNS alphabet must contain 32 unique case-insensitive ASCII letters or digits")
        return value

    names: list[str] = Field(default_factory=list)
    len_limit: int | None = Field(default=None, alias="lenLimit")
    label_limit: int | None = Field(default=None, alias="labelLimit")
    types: list[int] | None = Field(default=None)
    edns0: int | None = Field(default=None)

    @model_serializer(mode="wrap")
    def omit_unset_options(self, handler):
        return {key: value for key, value in handler(self).items() if value is not None}


class FinalMaskXdnsResolver(FinalMaskBaseModel):
    addrs: list[str] = Field(default_factory=list)
    worker: int | None = Field(default=None, ge=0)
    tls_config: dict[str, Any] | None = Field(default=None, alias="tlsConfig")
    quic_config: dict[str, Any] | None = Field(default=None, alias="quicConfig")

    @model_validator(mode="after")
    def ensure_doh_tls_config(self):
        # Xray's DoH resolver requires a non-nil tlsConfig, including when its
        # defaults are desired. An empty object enables the default fingerprint.
        if any(addr.startswith("https://") for addr in self.addrs) and self.tls_config is None:
            self.tls_config = {}
        return self


class FinalMaskXdnsSettings(FinalMaskBaseModel):
    domains: list[FinalMaskXdnsDomain] | None = Field(default=None)
    resolvers: list[FinalMaskXdnsResolver] | None = Field(default=None)
    extra_poll: int | None = Field(default=None, alias="extraPoll", ge=0, le=3)

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_lists(cls, value):
        if not isinstance(value, dict):
            return value
        result = {**value}
        for key, member in (("domains", "names"), ("resolvers", "addrs")):
            if isinstance(result.get(key), list):
                result[key] = [{member: [item]} if isinstance(item, str) else item for item in result[key]]
        return result


class FinalMaskXicmpSettings(FinalMaskBaseModel):
    dgram: bool | None = Field(default=None)
    ips: list[str] | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def remove_obsolete_fields(cls, value):
        if not isinstance(value, dict):
            return value
        return {key: item for key, item in value.items() if key not in ("listenIp", "listen_ip", "id")}

    @field_validator("ips")
    @classmethod
    def validate_ips(cls, value):
        if value is not None:
            for ip in value:
                ip_address(ip)
        return value


class FinalMaskSalamanderSettings(FinalMaskPasswordSettings):
    packet_size: Any | None = Field(default=None, alias="packetSize")


class FinalMaskRealmSettings(FinalMaskBaseModel):
    url: str | None = Field(default=None)
    stun_servers: list[str] | None = Field(default=None, alias="stunServers")
    tls_config: dict[str, Any] | None = Field(default=None, alias="tlsConfig")


class FinalMaskUdpHopSettings(FinalMaskBaseModel):
    mode: str = Field(
        pattern=r"^(?i:intervalLocal|intervalRemote|perConnRemote)(,(?i:intervalLocal|intervalRemote|perConnRemote))*$",
    )
    interval: str | None = Field(default=None, pattern=r"^[0-9]{1,16}(-[0-9]{1,16})?$")
    remote_ips: list[str] | None = Field(default=None, alias="remoteIPs")
    remote_ports: str | None = Field(
        default=None, alias="remotePorts", pattern=r"^[0-9]{1,5}(-[0-9]{1,5})?(,[0-9]{1,5}(-[0-9]{1,5})?)*$"
    )

    @field_validator("mode", "interval", mode="before")
    @classmethod
    def empty_str_to_none(cls, value):
        """Strip form input, turn blanks into None and integers into strings."""
        if isinstance(value, int):
            return str(value)
        if isinstance(value, str):
            value = value.strip()
        return value or None

    @field_validator("interval")
    @classmethod
    def interval_in_xray_range(cls, value: str | None):
        """Xray refuses an udphop interval below 5 seconds and reads each bound as int32, so larger ones wrap."""
        if value is None:
            return value
        bounds = [int(bound) for bound in value.split("-")]
        if min(bounds) < 5:
            raise ValueError("interval must be at least 5 seconds")
        if max(bounds) > 2_147_483_647:
            raise ValueError("interval must be at most 2147483647 seconds")
        return value

    @field_validator("remote_ips", mode="before")
    @classmethod
    def normalize_remote_ips(cls, value):
        """Normalize IPs and CIDRs the way WireGuard allowed_ips are normalized."""
        if value in (None, "", []):
            return None
        if not isinstance(value, list):
            return value
        # Non-string items are left for the list[str] check, so they fail as 422 instead of being dropped
        normalized = [
            str(ip_network(ip.strip(), strict=False)) if isinstance(ip, str) else ip
            for ip in value
            if not isinstance(ip, str) or ip.strip()
        ]
        return normalized or None

    @field_validator("remote_ports", mode="before")
    @classmethod
    def normalize_remote_ports(cls, value):
        """Xray's PortList takes a "a-b,c" string or a single number, never a JSON array."""
        if isinstance(value, list):
            value = ",".join(str(port) for port in value)
        if isinstance(value, int):
            return str(value)
        if isinstance(value, str):
            return ",".join(part.strip() for part in value.split(",") if part.strip()) or None
        return value

    @field_validator("remote_ports")
    @classmethod
    def remote_ports_in_range(cls, value: str | None):
        """Ports must be 1-65535 and ranges ascending: Xray expands a reversed range to no ports."""
        for part in (value or "").split(","):
            if not part:
                continue
            bounds = [int(port) for port in part.split("-")]
            if any(not 1 <= port <= 65535 for port in bounds) or bounds != sorted(bounds):
                raise ValueError("remotePorts must be ports or ascending ranges between 1 and 65535")
        return value


class FinalMaskMkcpLegacySettings(FinalMaskBaseModel):
    header: str | None = Field(default=None)
    value: str | None = Field(default=None)


class FinalMaskNoiseSettings(FinalMaskBaseModel):
    reset: str | int | None = Field(default=None)
    noise: list[FinalMaskNoiseMaskItem] | None = Field(default=None)


class FinalMaskUdpHop(FinalMaskBaseModel):
    ports: str | None = Field(default=None)
    interval: str | int | None = Field(default=None)


class FinalMaskQuicParams(FinalMaskBaseModel):
    congestion: FinalMaskQuicCongestion | None = Field(default=None)
    debug: bool | None = Field(default=None)
    bbr_profile: str | None = Field(default=None, alias="bbrProfile")
    brutal_up: str | int | float | None = Field(default=None, alias="brutalUp")
    brutal_down: str | int | float | None = Field(default=None, alias="brutalDown")
    udp_hop: FinalMaskUdpHop | None = Field(default=None, alias="udpHop")
    init_stream_receive_window: int | None = Field(default=None, alias="initStreamReceiveWindow")
    max_stream_receive_window: int | None = Field(default=None, alias="maxStreamReceiveWindow")
    init_connection_receive_window: int | None = Field(default=None, alias="initConnectionReceiveWindow")
    max_connection_receive_window: int | None = Field(default=None, alias="maxConnectionReceiveWindow")
    max_idle_timeout: int | None = Field(default=None, alias="maxIdleTimeout")
    keep_alive_period: int | None = Field(default=None, alias="keepAlivePeriod")
    disable_path_mtu_discovery: bool | None = Field(default=None, alias="disablePathMTUDiscovery")
    max_incoming_streams: int | None = Field(default=None, alias="maxIncomingStreams")


FinalMaskTcpSettings = (
    FinalMaskProxyProtocolSettings
    | FinalMaskTcpHeaderCustomSettings
    | FinalMaskFragmentSettings
    | FinalMaskTsudokuSettings
    | FinalMaskXmcSettings
    | dict[str, Any]
)
FinalMaskUdpSettings = (
    FinalMaskTurnSettings
    | FinalMaskUdpHeaderCustomSettings
    | FinalMaskPasswordSettings
    | FinalMaskTsudokuSettings
    | FinalMaskDomainSettings
    | FinalMaskXdnsSettings
    | FinalMaskXicmpSettings
    | FinalMaskNoiseSettings
    | FinalMaskSalamanderSettings
    | FinalMaskRealmSettings
    | FinalMaskUdpHopSettings
    | FinalMaskMkcpLegacySettings
    | dict[str, Any]
)


FINAL_MASK_TCP_SETTINGS_MODELS = {
    FinalMaskTcpType.proxy_protocol: FinalMaskProxyProtocolSettings,
    FinalMaskTcpType.header_custom: FinalMaskTcpHeaderCustomSettings,
    FinalMaskTcpType.fragment: FinalMaskFragmentSettings,
    FinalMaskTcpType.tsudoku: FinalMaskTsudokuSettings,
    FinalMaskTcpType.xmc: FinalMaskXmcSettings,
}

FINAL_MASK_UDP_SETTINGS_MODELS = {
    FinalMaskUdpType.turn: FinalMaskTurnSettings,
    FinalMaskUdpType.header_custom: FinalMaskUdpHeaderCustomSettings,
    FinalMaskUdpType.mkcp_legacy: FinalMaskMkcpLegacySettings,
    FinalMaskUdpType.header_dns: FinalMaskDomainSettings,
    FinalMaskUdpType.header_dtls: FinalMaskPasswordSettings,
    FinalMaskUdpType.header_srtp: FinalMaskPasswordSettings,
    FinalMaskUdpType.header_utp: FinalMaskPasswordSettings,
    FinalMaskUdpType.header_wechat: FinalMaskPasswordSettings,
    FinalMaskUdpType.header_wireguard: FinalMaskPasswordSettings,
    FinalMaskUdpType.mkcp_original: FinalMaskPasswordSettings,
    FinalMaskUdpType.mkcp_aes128gcm: FinalMaskPasswordSettings,
    FinalMaskUdpType.noise: FinalMaskNoiseSettings,
    FinalMaskUdpType.salamander: FinalMaskSalamanderSettings,
    FinalMaskUdpType.tsudoku: FinalMaskTsudokuSettings,
    FinalMaskUdpType.xdns: FinalMaskXdnsSettings,
    FinalMaskUdpType.xicmp: FinalMaskXicmpSettings,
    FinalMaskUdpType.realm: FinalMaskRealmSettings,
    FinalMaskUdpType.udphop: FinalMaskUdpHopSettings,
}


def _dispatch_final_mask_settings(
    value: Any,
    type_enum: type[Enum],
    settings_models: dict[Enum, type[BaseModel]],
):
    if not isinstance(value, dict):
        return value

    settings = value.get("settings")
    if value.get("type") == "tsudoku" and not isinstance(settings, dict):
        raise ValueError("Tsudoku requires settings with a UUID password")
    if not isinstance(settings, dict):
        return value

    layer_type = value.get("type")
    if layer_type is None:
        return value

    try:
        layer_type = type_enum(layer_type)
    except ValueError:
        return value

    value = {**value}
    settings_model = settings_models.get(layer_type)
    if settings_model is not None:
        value["settings"] = settings_model.model_validate(settings)
    return value


class FinalMaskTcpLayer(FinalMaskBaseModel):
    type: FinalMaskTcpType
    settings: FinalMaskTcpSettings = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def parse_settings(cls, value):
        return _dispatch_final_mask_settings(value, FinalMaskTcpType, FINAL_MASK_TCP_SETTINGS_MODELS)


class FinalMaskUdpLayer(FinalMaskBaseModel):
    type: FinalMaskUdpType
    settings: FinalMaskUdpSettings = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def parse_settings(cls, value):
        return _dispatch_final_mask_settings(value, FinalMaskUdpType, FINAL_MASK_UDP_SETTINGS_MODELS)


class FinalMask(FinalMaskBaseModel):
    tcp: list[FinalMaskTcpLayer] | None = Field(default=None)
    udp: list[FinalMaskUdpLayer] | None = Field(default=None)
    quic_params: FinalMaskQuicParams | None = Field(default=None, alias="quicParams")

    @model_validator(mode="after")
    def validate_udphop_layer(self):
        """Xray applies UDP layers last to first and allows one dialing layer."""
        layers = self.udp or []
        types = [layer.type for layer in layers]
        if FinalMaskUdpType.turn in types:
            if types[-1] != "turn" or types.count("turn") != 1 or {"xicmp", "udphop"}.intersection(types):
                raise ValueError("TURN must be the only dialing layer and the last UDP layer")
            if not getattr(layers[-1].settings, "servers", None):
                raise ValueError("TURN requires at least one server")
        if FinalMaskUdpType.udphop not in types:
            return self
        if FinalMaskUdpType.xicmp in types:
            raise ValueError("udphop cannot be combined with xicmp")
        if types[-1] != FinalMaskUdpType.udphop or types.count(FinalMaskUdpType.udphop) > 1:
            raise ValueError("udphop must be the last UDP layer and appear once")
        if not getattr(layers[-1].settings, "mode", None):
            raise ValueError("udphop needs settings with a mode")
        return self


def dump_final_mask_for_xray(final_mask: FinalMask | dict[str, Any]) -> dict[str, Any]:
    """Serialize FinalMask with fragment keys understood by stable and newer Xray cores."""
    try:
        validated = final_mask if isinstance(final_mask, FinalMask) else FinalMask.model_validate(final_mask)
    except ValidationError:
        result = deepcopy(final_mask)
    else:
        result = validated.model_dump(exclude_none=True, by_alias=True, mode="json")

    tcp_layers = result.get("tcp")
    if not isinstance(tcp_layers, list):
        return result

    for layer in tcp_layers:
        if not isinstance(layer, dict) or layer.get("type") != FinalMaskTcpType.fragment.value:
            continue
        settings = layer.get("settings")
        if not isinstance(settings, dict):
            continue

        # Xray v26.3.27 reads the singular fields. Development builds added the
        # plural lists later, so emitting both lets each schema consume its own keys.
        lengths = settings.get("lengths")
        if settings.get("length") in (None, "") and isinstance(lengths, list) and lengths:
            settings["length"] = lengths[0]
        delays = settings.get("delays")
        if settings.get("delay") in (None, "") and isinstance(delays, list) and delays:
            settings["delay"] = delays[0]

    return result


class XMuxSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    max_concurrency: str | None = Field(None, pattern=r"^\d{1,16}(-\d{1,16})?$", alias="maxConcurrency")
    max_connections: str | None = Field(None, pattern=r"^\d{1,16}(-\d{1,16})?$", alias="maxConnections")
    c_max_reuse_times: str | None = Field(None, pattern=r"^\d{1,16}(-\d{1,16})?$", alias="cMaxReuseTimes")
    h_max_reusable_secs: str | None = Field(None, pattern=r"^\d{1,16}(-\d{1,16})?$", alias="hMaxReusableSecs")
    h_max_request_times: str | None = Field(None, pattern=r"^\d{1,16}(-\d{1,16})?$", alias="hMaxRequestTimes")
    h_keep_alive_period: int | None = Field(None, alias="hKeepAlivePeriod")

    @field_validator(
        "max_concurrency",
        "max_connections",
        "c_max_reuse_times",
        "h_max_reusable_secs",
        "h_max_request_times",
        mode="before",
    )
    @classmethod
    def normalize_numeric_or_range_fields(cls, value):
        if isinstance(value, int):
            return str(value)
        return value


class XHttpSettings(BaseModel):
    mode: XHttpModes | None = Field(default=None)
    no_grpc_header: bool | None = Field(default=None)
    x_padding_bytes: str | None = Field(default=None, pattern=r"^\d{1,16}(-\d{1,16})?$")
    x_padding_obfs_mode: bool | None = Field(default=None)
    x_padding_key: str | None = Field(default=None)
    x_padding_header: str | None = Field(default=None)
    x_padding_placement: str | None = Field(default=None, pattern=r"^$|^(cookie|header|query|queryInHeader)$")
    x_padding_method: str | None = Field(default=None, pattern=r"^$|^(repeat-x|tokenish)$")
    uplink_http_method: str | None = Field(default=None)
    session_placement: str | None = Field(default=None, pattern=r"^$|^(path|cookie|header|query)$")
    session_key: str | None = Field(default=None)
    session_id_table: str | None = Field(default=None, pattern=r"^[\x20-\x7E]*$")
    session_id_length: str | None = Field(default=None, pattern=r"^\d{1,16}(-\d{1,16})?$")
    seq_placement: str | None = Field(default=None, pattern=r"^$|^(path|cookie|header|query)$")
    seq_key: str | None = Field(default=None)
    uplink_data_placement: str | None = Field(default=None, pattern=r"^$|^(body|cookie|header)$")
    uplink_data_key: str | None = Field(default=None)
    uplink_chunk_size: str | None = Field(default=None, pattern=r"^\d{1,16}(-\d{1,16})?$")
    sc_max_each_post_bytes: str | None = Field(default=None, pattern=r"^\d{1,16}(-\d{1,16})?$")
    sc_min_posts_interval_ms: str | None = Field(default=None, pattern=r"^\d{1,16}(-\d{1,16})?$")
    xmux: XMuxSettings | None = Field(default=None)
    download_settings: int | None = Field(default=None)

    @field_validator("mode", mode="before")
    def _empty_mode_to_none(cls, v):
        if v == "":
            return None
        return v

    @field_validator(
        "x_padding_bytes",
        "uplink_chunk_size",
        "sc_max_each_post_bytes",
        "sc_min_posts_interval_ms",
        "session_id_length",
        mode="before",
    )
    @classmethod
    def normalize_numeric_or_range_fields(cls, value):
        if value == "":
            return None
        if isinstance(value, int):
            return str(value)
        return value

    @field_validator(
        "x_padding_key",
        "x_padding_header",
        "x_padding_placement",
        "x_padding_method",
        "uplink_http_method",
        "session_placement",
        "session_key",
        "session_id_table",
        "seq_placement",
        "seq_key",
        "uplink_data_placement",
        "uplink_data_key",
        "uplink_chunk_size",
        mode="before",
    )
    def _empty_str_to_none(cls, v):
        if v == "":
            return None
        return v


class HTTPBase(BaseModel):
    version: str = Field("1.1", pattern=r"^(1(?:\.0|\.1)|2\.0|3\.0)$")
    headers: dict[str, list[str]] | None = Field(default=None)


class HTTPResponse(HTTPBase):
    status: str = Field("200", pattern=r"^[1-5]\d{2}$")
    reason: str = Field(
        "OK",
        pattern=r"^(?i)(?:OK|Created|Accepted|Non-Authoritative Information|No Content|Reset Content|Partial Content|Multiple Choices|Moved Permanently|Found|See Other|Not Modified|Use Proxy|Temporary Redirect|Permanent Redirect|Bad Request|Unauthorized|Payment Required|Forbidden|Not Found|Method Not Allowed|Not Acceptable|Proxy Authentication Required|Request Timeout|Conflict|Gone|Length Required|Precondition Failed|Payload Too Large|URI Too Long|Unsupported Media Type|Range Not Satisfiable|Expectation Failed|I'm a teapot|Misdirected Request|Unprocessable Entity|Locked|Failed Dependency|Too Early|Upgrade Required|Precondition Required|Too Many Requests|Request Header Fields Too Large|Unavailable For Legal Reasons|Internal Server Error|Not Implemented|Bad Gateway|Service Unavailable|Gateway Timeout|HTTP Version Not Supported)$",
    )


class HTTPRequest(HTTPBase):
    method: str = Field("GET", pattern=r"^(GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH|TRACE|CONNECT)$")


class TcpSettings(BaseModel):
    header: str = Field("none", pattern=r"^(?:|none|http)$")
    request: HTTPRequest | None = Field(default=None)
    response: HTTPResponse | None = Field(default=None)


class WebSocketSettings(BaseModel):
    heartbeatPeriod: int | None = Field(default=None)


class KCPSettings(BaseModel):
    mtu: int | None = Field(default=None)
    tti: int | None = Field(default=None)
    uplink_capacity: int | None = Field(default=None)
    downlink_capacity: int | None = Field(default=None)
    cwnd_multiplier: int | None = Field(None, ge=1, le=4294967295)
    max_sending_window: int | None = Field(None, ge=1, le=4294967295)

    @model_validator(mode="after")
    def validate_window(self):
        if self.max_sending_window is not None and self.mtu is not None and self.max_sending_window < self.mtu:
            raise ValueError("max_sending_window must be at least the MTU")
        return self


class GRPCSettings(BaseModel):
    multi_mode: bool = Field(default=False)
    idle_timeout: int | None = Field(default=None)
    health_check_timeout: int | None = Field(default=None)
    permit_without_stream: bool = Field(default=False)
    initial_windows_size: int | None = Field(default=None)


class Brutal(BaseModel):
    enable: bool = Field(default=False)
    up_mbps: int
    down_mbps: int


class SingBoxMuxSettings(BaseModel):
    enable: bool = False
    protocol: MultiplexProtocol = MultiplexProtocol.smux
    max_connections: int | None = Field(default=None)
    max_streams: int | None = Field(default=None)
    min_streams: int | None = Field(default=None)
    padding: bool = False
    brutal: Brutal | None = Field(default=None)


class ClashMuxSettings(SingBoxMuxSettings):
    statistic: bool = False
    only_tcp: bool = False


class XrayMuxSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    max_inner_conns: int | None = Field(None, alias="maxInnerConns", ge=0, le=32767)
    xudp_max_inner_conns: int | None = Field(None, alias="xudpMaxInnerConns", ge=0, le=32767)
    max_reuse_times: int | None = Field(None, alias="maxReuseTimes", ge=0, le=2147483647)
    xudp_max_reuse_times: int | None = Field(None, alias="xudpMaxReuseTimes", ge=0, le=2147483647)
    enabled: bool = Field(default=False)
    xudp_proxy_udp_443: XUDP = Field(default=XUDP.reject, alias="xudpProxyUDP443")

    @model_validator(mode="before")
    @classmethod
    def read_legacy_mux(cls, value):
        if not isinstance(value, dict):
            return value
        data = dict(value)
        # Hosts stored before native multiplex used concurrency and xudp_concurrency.
        tcp = data.pop("concurrency", None)
        udp = data.pop("xudpConcurrency", data.pop("xudp_concurrency", None))
        native = any(
            data.get(k) is not None
            for k in ("maxInnerConns", "max_inner_conns", "xudpMaxInnerConns", "xudp_max_inner_conns")
        )
        if not native and (data.get("enabled") or tcp is not None or udp is not None):
            try:
                tcp = int(tcp if tcp is not None else 0)
                udp = int(udp if udp is not None else 0)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("Invalid legacy Xray multiplex concurrency") from exc
            data["maxInnerConns"] = 0 if tcp < 0 else max(128, tcp)
            data["xudpMaxInnerConns"] = max(0, udp)
        return data


class MuxSettings(BaseModel):
    sing_box: SingBoxMuxSettings | None = Field(default=None)
    clash: ClashMuxSettings | None = Field(default=None)
    xray: XrayMuxSettings | None = Field(default=None)


class MasqueHostSettings(BaseModel):
    remote_dns: list[str] | None = Field(default=None)
    xmux: XMuxSettings | None = Field(default=None)


MtprotoLinkType = Literal["auto", "tls", "secure", "classic", "web"]


class MtprotoHostSettings(BaseModel):
    link_type: MtprotoLinkType = "auto"


class XDriveHostSettings(BaseModel):
    xmux: XMuxSettings | None = Field(default=None)


class TransportSettings(BaseModel):
    xhttp_settings: XHttpSettings | None = Field(default=None)
    grpc_settings: GRPCSettings | None = Field(default=None)
    kcp_settings: KCPSettings | None = Field(default=None)
    tcp_settings: TcpSettings | None = Field(default=None)
    websocket_settings: WebSocketSettings | None = Field(default=None)
    masque_settings: MasqueHostSettings | None = Field(default=None)
    mtproto_settings: MtprotoHostSettings | None = Field(default=None)
    xdrive_settings: XDriveHostSettings | None = Field(default=None)


class FormatVariables(dict):
    def __missing__(self, key):
        return key.join("{}")


def validate_format_variables(value: str, allow_quoting: bool = True) -> str:
    """Reject a value that the subscription cannot render with ``str.format_map``.

    Unbalanced braces and positional fields (``{}``, ``{0}``) always fail; attribute and index
    fields (``{USERNAME.x}``, ``{USERNAME[9]}``) fail or not depending on the user, so only plain
    variable names (with an optional format spec) are allowed. ``{{`` and ``}}`` stay literal braces.
    Widths and precisions above ``MAX_FORMAT_SPEC_NUMBER`` are rejected before anything is formatted.
    ``allow_quoting=False`` also rejects the ``!r`` and ``!a`` conversions, which wrap the value in quotes.
    """
    try:
        fields = [(field, conversion) for _, field, _, conversion in Formatter().parse(value) if field is not None]
    except ValueError:
        raise ValueError(f'Invalid formatting variables in "{value}"')
    if has_oversized_format_spec(value):
        raise ValueError(
            f'Invalid formatting variables in "{value}": width and precision must be numbers up to '
            f"{MAX_FORMAT_SPEC_NUMBER}"
        )
    try:
        value.format_map(FormatVariables())
    except ValueError, AttributeError, IndexError, TypeError:
        raise ValueError(f'Invalid formatting variables in "{value}"')
    if any("." in field or "[" in field for field, _ in fields):
        raise ValueError(f'Invalid formatting variables in "{value}"')
    if not allow_quoting and any(conversion in ("r", "a") for _, conversion in fields):
        raise ValueError(f'Invalid formatting variables in "{value}": !r and !a add quotes, use the plain field')
    return value


WIREGUARD_MAX_KEEPALIVE_SECONDS = 65535


class WireGuardHostOverrides(BaseModel):
    """Optional per-host values merged into WireGuard subscription output."""

    allowed_ips: list[str] | None = None
    mtu: int | None = Field(default=None, ge=576, le=9000)
    reserved: str | None = Field(default=None, max_length=64)
    keepalive_seconds: int | None = Field(default=None, ge=0, le=WIREGUARD_MAX_KEEPALIVE_SECONDS)
    dns: list[str] | None = Field(default=None)

    @field_validator("reserved", mode="before")
    @classmethod
    def empty_str_to_none(cls, v):
        if v == "":
            return None
        return v

    @field_validator("allowed_ips", mode="before")
    @classmethod
    def normalize_allowed_ips(cls, value):
        if value in (None, "", []):
            return None
        if not isinstance(value, list):
            raise ValueError("allowed_ips must be a list of CIDR strings")  # noqa: TRY004 (pydantic reports only ValueError)
        normalized: list[str] = []
        for cidr in value:
            if not isinstance(cidr, str) or not cidr.strip():
                continue
            normalized.append(str(ip_network(cidr.strip(), strict=False)))
        return normalized or None


_STORED_KEEPALIVE = TypeAdapter(int)


def _clamp_stored_wireguard_keepalive(value):
    if not isinstance(value, dict):
        return value
    try:
        keepalive = _STORED_KEEPALIVE.validate_python(value.get("keepalive_seconds"))
    except ValidationError:
        return value
    if keepalive > WIREGUARD_MAX_KEEPALIVE_SECONDS:
        return {**value, "keepalive_seconds": WIREGUARD_MAX_KEEPALIVE_SECONDS}
    return value


StoredWireGuardHostOverrides = Annotated[
    WireGuardHostOverrides | None, BeforeValidator(_clamp_stored_wireguard_keepalive)
]


class SubscriptionTemplates(BaseModel):
    xray: int | None = Field(default=None, ge=1)

    @field_validator("xray", mode="before")
    @classmethod
    def empty_str_to_none(cls, v):
        if v == "":
            return None
        return v


class BaseHost(BaseModel):
    id: int | None = Field(default=None)
    remark: str
    address: set[str] = Field(default_factory=set)
    inbound_tag: str | None = Field(default=None)
    port: int | None = Field(default=None)
    sni: set[str] | None = Field(default_factory=set)
    host: set[str] | None = Field(default_factory=set)
    path: str | None = Field(default=None)
    security: ProxyHostSecurity = ProxyHostSecurity.inbound_default
    alpn: list[ProxyHostALPN] | None = Field(default_factory=list)
    fingerprint: ProxyHostFingerprint = ProxyHostFingerprint.none
    allowinsecure: bool | None = Field(default=None)
    is_disabled: bool = Field(default=False)
    http_headers: dict[str, str] | None = Field(default=None)
    transport_settings: TransportSettings | None = Field(default=None)
    mux_settings: MuxSettings | None = Field(default=None)
    fragment_settings: FragmentSettings | None = Field(default=None)
    random_user_agent: bool = Field(default=False)
    use_sni_as_host: bool = Field(default=False)
    vless_route: str | None = Field(default=None, pattern=r"^$|^[0-9a-fA-F]{4}$")
    priority: int
    status: set[UserStatus] | None = Field(default_factory=set)
    ech: ECHSettings | None = Field(default=None)
    pinned_peer_cert_sha256: str | None = Field(default=None)
    verify_peer_cert_by_name: set[str] | None = Field(default_factory=set)
    wireguard_overrides: StoredWireGuardHostOverrides = Field(None)
    subscription_templates: SubscriptionTemplates | None = Field(None)
    final_mask_settings: FinalMask | None = Field(None)
    cipher_suites: str | None = Field(None)

    model_config = ConfigDict(from_attributes=True)

    @property
    def address_str(self) -> str:
        if self.address:
            return ",".join(self.address)
        return ""

    @field_validator("subscription_templates", mode="after")
    @classmethod
    def empty_subscription_templates_to_none(cls, value: SubscriptionTemplates | None):
        if value is not None and value.xray is None:
            return None
        return value

    @field_serializer("final_mask_settings")
    def serialize_final_mask_settings(self, value: FinalMask | None) -> dict[str, Any] | None:
        if value is None:
            return None
        return value.model_dump(by_alias=True, exclude_none=True, mode="json")


class HostResponse(BaseHost):
    invalid_settings: list[str] = Field(
        default_factory=list,
        description="Stored fields that are not valid. They are shown empty, and the host is not served until it is saved again.",
    )

    @classmethod
    def from_stored(cls, row) -> HostResponse:
        """Read a host from the database, also when another version or a manual edit left an invalid value in it."""
        try:
            return cls.model_validate(row)
        except ValueError, TypeError, AttributeError:
            # Field by field, because a validator can also fail in a way that does not name its field
            fields = {"remark": "", "priority": 0}
            invalid = []
            for name in BaseHost.model_fields:
                try:
                    cls.model_validate({"remark": "", "priority": 0, name: getattr(row, name)})
                except ValueError, TypeError, AttributeError:
                    invalid.append(name)
                else:
                    fields[name] = getattr(row, name)
            return cls.model_validate({**fields, "invalid_settings": invalid})


def _normalize_hop_ports(value: str | None) -> str | None:
    ports = ",".join(filter(None, re.sub(r"\s", "", value or "").split(",")))
    for part in ports.split(",") if ports else ():
        bounds = [int(port) for port in part.split("-")] if re.fullmatch(r"[0-9]{1,5}(-[0-9]{1,5})?", part) else [0]
        if any(not 1 <= port <= 65535 for port in bounds) or bounds != sorted(bounds):
            raise ValueError("Port hopping ports must be ports or ascending ranges between 1 and 65535")
    return ports or None


def _normalize_hop_interval(value: str | int | None) -> str | None:
    interval = re.sub(r"\s", "", "" if value is None else str(value)).removesuffix("s")
    if not interval:
        return None
    bounds = (
        [int(bound) for bound in interval.split("-")] if re.fullmatch(r"[0-9]{1,10}(-[0-9]{1,10})?", interval) else [0]
    )
    if any(not 5 <= bound <= 2_147_483_647 for bound in bounds) or bounds != sorted(bounds):
        raise ValueError("Port hopping interval must be seconds, at least 5, or an ascending range such as 5-10")
    return interval


class CreateHost(BaseHost):
    wireguard_overrides: WireGuardHostOverrides | None = Field(None)

    @field_validator("final_mask_settings", mode="after")
    @classmethod
    def validate_port_hopping(cls, value: FinalMask | None):
        """Only checked on saving: in FinalMask it would stop serving hosts that are already stored."""
        if value and value.quic_params and (udp_hop := value.quic_params.udp_hop):
            udp_hop.ports = _normalize_hop_ports(udp_hop.ports)
            udp_hop.interval = _normalize_hop_interval(udp_hop.interval)
        return value

    @field_validator("remark", mode="after")
    def validate_remark(cls, v):
        if not v:
            raise ValueError("Remark cannot be empty")
        return validate_format_variables(v)

    @field_validator("alpn", mode="after")
    def remove_duplicates(cls, v):
        if v:
            return ListValidator.remove_duplicates_preserve_order(v)

    @field_validator("alpn", mode="after")
    def sort_alpn_list(cls, v) -> list:
        priority = {"h3": 0, "h2": 1, "http/1.1": 2}
        if v:
            return sorted(v, key=lambda x: priority[x])

    @field_validator("sni", "host", mode="after")
    def validate_sets(cls, v: set):
        v = StringArrayValidator.len_check(v, 1000)
        for item in v or ():
            validate_format_variables(item, allow_quoting=False)
        return v

    @field_validator("path", mode="after")
    def validate_path(cls, v):
        return validate_format_variables(v, allow_quoting=False) if v else v


class HostPriorityUpdate(BaseModel):
    id: int
    priority: int


class BulkHostSelection(BaseModel):
    """Model for bulk host selection by IDs"""

    ids: set[int]

    @field_validator("ids", mode="after")
    @classmethod
    def ids_validator(cls, v):
        """Reject an empty selection after deduplicating host IDs."""
        return ListValidator.not_null_list(list(v), "host")


class RemoveHostsResponse(BaseModel):
    """Response model for bulk host deletion"""

    hosts: list[str]
    count: int


class BulkHostsActionResponse(BaseModel):
    """Response model for bulk host actions."""

    hosts: list[str]
    count: int


class HostListQuery(BaseModel):
    ids: list[int] | None = None
    offset: int = 0
    limit: int = 0
