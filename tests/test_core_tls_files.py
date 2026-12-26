"""A core config names certificate and key files on the panel server: only real ones are read."""

import os

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from app.core.xray import MAX_TLS_FILE_SIZE, _read_tls_file

PEM = serialization.Encoding.PEM
FORMATS = serialization.PrivateFormat


def _pem(key, private_format=FORMATS.PKCS8, encryption=None) -> bytes:
    return key.private_bytes(PEM, private_format, encryption or serialization.NoEncryption())


EC_KEY = ec.generate_private_key(ec.SECP256R1())


@pytest.mark.parametrize(
    "content",
    [
        _pem(EC_KEY),
        _pem(EC_KEY, FORMATS.TraditionalOpenSSL),
        _pem(ed25519.Ed25519PrivateKey.generate()),
        _pem(rsa.generate_private_key(65537, 2048), FORMATS.TraditionalOpenSSL),
        _pem(EC_KEY).replace(b"\n", b"\r\n"),
        b"Bag Attributes\n    friendlyName: x\n" + _pem(EC_KEY),
    ],
    ids=["pkcs8", "sec1", "ed25519", "pkcs1", "crlf", "with-text"],
)
def test_private_keys_are_read_from_any_directory(tmp_path, content):
    key = tmp_path / "key.pem"
    key.write_bytes(content)

    assert _read_tls_file(str(key), private_key=True) == content


@pytest.mark.parametrize(
    "content",
    [
        b"SQLALCHEMY_DATABASE_URL=postgresql://user:hunter2@db/pasarguard\n",
        _pem(EC_KEY, encryption=serialization.BestAvailableEncryption(b"hunter2")),
        b"",
    ],
    ids=["env-file", "encrypted", "empty"],
)
def test_a_key_file_must_be_a_private_key(tmp_path, content):
    path = tmp_path / "panel.env"
    path.write_bytes(content)

    with pytest.raises(ValueError, match="not an unencrypted PEM private key") as error:
        _read_tls_file(str(path), private_key=True)

    assert "hunter2" not in str(error.value)


def test_a_symlinked_certificate_is_read(tmp_path):
    """Certbot's live directory contains only symlinks."""
    (tmp_path / "fullchain1.pem").write_bytes(b"certificate")
    (tmp_path / "fullchain.pem").symlink_to(tmp_path / "fullchain1.pem")

    assert _read_tls_file(str(tmp_path / "fullchain.pem")) == b"certificate"


def test_special_files_are_refused(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    link = tmp_path / "link.pem"
    link.symlink_to("/dev/zero")

    for path in (fifo, link, tmp_path, tmp_path / "missing", "/dev/zero", "/proc/self/environ"):
        with pytest.raises(ValueError, match="not a regular file"):
            _read_tls_file(str(path))


def test_large_files_are_refused(tmp_path):
    path = tmp_path / "large.pem"
    path.write_bytes(b"x" * MAX_TLS_FILE_SIZE)
    assert len(_read_tls_file(str(path))) == MAX_TLS_FILE_SIZE

    path.write_bytes(b"x" * (MAX_TLS_FILE_SIZE + 1))
    with pytest.raises(ValueError, match="too large"):
        _read_tls_file(str(path))
