import base64
import binascii
import hashlib
import hmac

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import x25519


def get_cert_SANs(cert: bytes) -> list[str]:
    """Return SAN values as strings (IP SANs are ipaddress objects)."""
    cert = x509.load_pem_x509_certificate(cert, default_backend())
    san_list: list[str] = []
    for extension in cert.extensions:
        if isinstance(extension.value, x509.SubjectAlternativeName):
            for name in extension.value:
                san_list.append(str(name.value))
    return san_list


def certificate_key_pin(cert: bytes) -> dict[str, str]:
    """SHA-256 of the first PEM certificate (hex) mapped to that of its public key (base64)."""
    try:
        leaf = x509.load_pem_x509_certificate(cert)
        public_key = leaf.public_key()
    except ValueError, UnsupportedAlgorithm:
        return {}
    key = public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return {leaf.fingerprint(hashes.SHA256()).hex(): base64.b64encode(hashlib.sha256(key).digest()).decode()}


def public_key_pins(pins: str | None, known: dict[str, str]) -> list[str]:
    """Public key hashes for a comma-separated list of pins.

    Xray pins the hash of the certificate, in hex. It becomes the hash of the public key only if the
    certificate is known. A base64 value already is the hash of a public key.
    """
    result = []
    for pin in (pins or "").split(","):
        pin = pin.strip()
        fingerprint = pin.replace(":", "").lower()
        if fingerprint in known:
            result.append(known[fingerprint])
            continue
        try:
            if len(base64.b64decode(pin, validate=True)) == 32:
                result.append(pin)
        except ValueError:
            pass
    return result


def add_base64_padding(b64_string: str) -> str:
    """Adds missing Base64 padding if necessary."""
    missing_padding = len(b64_string) % 4
    return b64_string + ("=" * (4 - missing_padding)) if missing_padding else b64_string


MLDSA65_SEED_LENGTH = 32
MLDSA65_VERIFY_LENGTH = 1952  # FIPS 204 ML-DSA-65 public key


def _decode_urlsafe_b64(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(add_base64_padding(value.strip()))
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Invalid Base64 encoding.") from exc


def validate_mldsa65_seed(seed_b64: str) -> str:
    """Validate REALITY mldsa65Seed (32-byte URL-safe Base64, no padding)."""
    seed = seed_b64.strip()
    if not seed:
        raise ValueError("Invalid mldsa65Seed.")
    seed_bytes = _decode_urlsafe_b64(seed)
    if len(seed_bytes) != MLDSA65_SEED_LENGTH:
        raise ValueError(f"Invalid mldsa65Seed length. Must be {MLDSA65_SEED_LENGTH} bytes after decoding.")
    return seed


def validate_mldsa65_verify(verify_b64: str) -> str:
    """Validate REALITY mldsa65Verify (1952-byte URL-safe Base64, no padding)."""
    verify = verify_b64.strip()
    if not verify:
        raise ValueError("Invalid mldsa65Verify.")
    verify_bytes = _decode_urlsafe_b64(verify)
    if len(verify_bytes) != MLDSA65_VERIFY_LENGTH:
        raise ValueError(f"Invalid mldsa65Verify length. Must be {MLDSA65_VERIFY_LENGTH} bytes after decoding.")
    return verify


def get_x25519_public_key(private_key_b64: str) -> str:
    """
    Converts an X25519 private key (URL-safe Base64) into a public key (URL-safe Base64 format).

    :param private_key_b64: The private key in URL-safe Base64 format (without padding).
    :return: The corresponding public key as a URL-safe Base64 string (without padding).
    """
    try:
        # Decode Base64 (URL-safe) Add padding if needed
        private_key_bytes = base64.urlsafe_b64decode(add_base64_padding(private_key_b64))

        # Ensure the private key is 32 bytes
        if len(private_key_bytes) != 32:
            raise ValueError("Invalid private key length. Must be 32 bytes after decoding.")

        # Load the private key
        private_key = x25519.X25519PrivateKey.from_private_bytes(private_key_bytes)

        # Derive the public key
        public_key = private_key.public_key()

        # Convert the public key to bytes
        public_key_bytes = public_key.public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )

        # Encode the public key as URL-safe Base64 (without padding)
        public_key_b64 = base64.urlsafe_b64encode(public_key_bytes).decode().rstrip("=")

        return public_key_b64

    except ValueError, binascii.Error:
        raise ValueError("Invalid private key.")


def validate_wireguard_key(key_b64: str, field_name: str = "wireguard key") -> str:
    try:
        key_bytes = base64.b64decode(add_base64_padding(key_b64.strip()), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"Invalid {field_name}.") from exc

    if len(key_bytes) != 32:
        raise ValueError(f"Invalid {field_name}.")

    return base64.b64encode(key_bytes).decode("ascii")


def get_wireguard_public_key(private_key_b64: str) -> str:
    normalized_private_key = validate_wireguard_key(private_key_b64, "wireguard private_key")
    private_key_bytes = base64.b64decode(normalized_private_key, validate=True)
    private_key = x25519.X25519PrivateKey.from_private_bytes(private_key_bytes)
    public_key_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(public_key_bytes).decode("ascii")


def generate_wireguard_keypair() -> tuple[str, str]:
    private_key = x25519.X25519PrivateKey.generate()
    private_key_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_key_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return (
        base64.b64encode(private_key_bytes).decode("ascii"),
        base64.b64encode(public_key_bytes).decode("ascii"),
    )


API_KEY_HASH_VERSION = "v1"
API_KEY_SHA256_ALGORITHM = "sha256"
API_KEY_LOOKUP_BYTES = 16


def api_key_lookup_id(raw_api_key: str) -> str:
    digest = hashlib.sha256(raw_api_key.encode("utf-8")).digest()[:API_KEY_LOOKUP_BYTES]
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def hash_api_key(raw_api_key: str) -> str:
    lookup_id = api_key_lookup_id(raw_api_key)

    hash_hex = _sha256_api_key_digest(raw_api_key)
    return f"{API_KEY_HASH_VERSION}${lookup_id}${API_KEY_SHA256_ALGORITHM}${hash_hex}"


def _sha256_api_key_digest(raw_api_key: str) -> str:
    return hashlib.sha256(raw_api_key.encode("utf-8")).hexdigest()


def verify_api_key(raw_api_key: str, stored_hash: str) -> bool:
    parts = stored_hash.split("$")

    if len(parts) != 4:
        return False

    version, lookup_id, algorithm, hash_hex = parts
    if version != API_KEY_HASH_VERSION or algorithm != API_KEY_SHA256_ALGORITHM:
        return False
    if not hmac.compare_digest(lookup_id, api_key_lookup_id(raw_api_key)):
        return False

    return hmac.compare_digest(_sha256_api_key_digest(raw_api_key), hash_hex)
