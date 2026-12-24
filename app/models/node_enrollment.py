import base64
import re
import struct
from ipaddress import IPv4Address, IPv6Address, ip_address
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from app.db.models import NodeConnectionType
from app.models.node import NodeCreate


class Endpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    address: str = Field(min_length=1, max_length=253)
    connection_type: NodeConnectionType = NodeConnectionType.grpc
    port: int = Field(default=62050, ge=1, le=65535)
    api_port: int = Field(default=62051, ge=0, le=65535)

    @model_validator(mode="after")
    def check_endpoint(self):
        NodeCreate.validate_address(self.address)
        if (
            not self.address.isascii()
            or not self.address.isprintable()
            or "%" in self.address
            or self.port == self.api_port
        ):
            raise ValueError("Invalid address or duplicate ports")
        try:
            self.address = str(ip_address(self.address))
        except ValueError:
            self.address = self.address.lower()
        return self


class Connection(Endpoint):
    api_key: str = Field(repr=False)
    certificate_sha256: str


def decode_connection(value: str) -> Connection:
    """Parse the opaque payload directly. URL hostname parsing can change its case."""
    match = re.fullmatch(r"pasarguard://([a-zA-Z0-9_-]{76,408})", value.strip())
    if not match:
        raise ValueError("Invalid connection string")
    encoded = match[1]
    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    if base64.urlsafe_b64encode(raw).decode().rstrip("=") != encoded:
        raise ValueError("Noncanonical encoding")
    flags = raw[0]
    host = raw[1:-52]
    port, maintenance = struct.unpack("!HH", raw[-52:-48])
    if flags >> 4 or bool(flags & 8) != (maintenance == 0):
        raise ValueError("Unsupported layout")
    match flags & 3:
        case 0:
            address = str(IPv4Address(host))
        case 1:
            address = str(IPv6Address(host))
        case 2:
            address = host.decode("ascii")
            if ":" in address or re.fullmatch(r"[0-9.]+", address):
                raise ValueError("Expected DNS name")
        case _:
            raise ValueError("Unknown address type")
    return Connection(
        address=address,
        connection_type="rest" if flags & 4 else "grpc",
        port=port,
        api_port=maintenance,
        api_key=str(UUID(bytes=raw[-48:-32])),
        certificate_sha256=raw[-32:].hex(),
    )


class Setup(BaseModel):
    name: str = Field(min_length=1, max_length=256)
    core_config_id: int = Field(ge=1)
    keep_alive: int = Field(default=60, ge=0)


class Invitation(Setup, Endpoint):
    panel_url: str = Field(max_length=1024, default="")

    @field_validator("panel_url")
    @classmethod
    def validate_url(cls, value):
        if not value:
            return ""
        if not re.fullmatch(r"https://[a-zA-Z0-9.\[\]:_-]+(?:/[a-zA-Z0-9._/-]*)?", value):
            raise ValueError("Expected HTTPS API base URL")
        url = urlsplit(value)
        if not url.hostname or url.port == 0:
            raise ValueError("Missing or invalid server")
        return value.rstrip("/")


class Issued(BaseModel):
    id: str
    command: str
    expires: int


class EnrollmentState(BaseModel):
    stage: int
    updated: int
    expires: int
    node_id: int | None
    status: str | None
    message: str | None = Field(None, description="Why the panel could not connect to the registered node")


class ImportConnection(Setup):
    connection: SecretStr
    invitation_id: str | None = None
