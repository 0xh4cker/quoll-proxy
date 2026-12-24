"""
Certificate authority for TLS interception.

Quoll generates its own root CA on first run and then mints per-host leaf
certificates on the fly, signed by that CA. To intercept HTTPS traffic from a
browser or client, you install the Quoll root CA into that client's trust
store (same model as Burp Suite / mitmproxy). Certs are cached per host.

This only works against clients that trust the Quoll CA. It cannot silently
decrypt arbitrary third-party traffic.
"""
from __future__ import annotations

import datetime
import ipaddress
import os
import ssl
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

ONE_DAY = datetime.timedelta(days=1)


def _fname(host: str) -> str:
    """A file name that works on Windows too (IPv6 hosts contain colons)."""
    return "".join(c if c.isalnum() or c in "-." else "_" for c in host)


class CertStore:
    """Holds the root CA and mints/caches leaf certs for intercepted hosts."""

    def __init__(self, cert_dir: str | os.PathLike):
        self.cert_dir = Path(cert_dir)
        self.cert_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._ctx_cache: dict[str, ssl.SSLContext] = {}

        self.ca_key_path = self.cert_dir / "quoll-ca.key"
        self.ca_cert_path = self.cert_dir / "quoll-ca.crt"
        self._leaf_dir = self.cert_dir / "leaf"
        self._leaf_dir.mkdir(exist_ok=True)

        self.ca_key, self.ca_cert = self._load_or_create_ca()

    # --- Root CA -----------------------------------------------------------
    def _load_or_create_ca(self):
        if self.ca_key_path.exists() and self.ca_cert_path.exists():
            key = serialization.load_pem_private_key(
                self.ca_key_path.read_bytes(), password=None
            )
            cert = x509.load_pem_x509_certificate(self.ca_cert_path.read_bytes())
            return key, cert

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, "Quoll Proxy CA"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Quoll Proxy"),
            ]
        )
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - ONE_DAY)
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_cert_sign=True,
                    crl_sign=True,
                    key_encipherment=False,
                    content_commitment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(key, hashes.SHA256())
        )
        self.ca_key_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        self.ca_cert_path.write_bytes(
            cert.public_bytes(serialization.Encoding.PEM)
        )
        try:
            os.chmod(self.ca_key_path, 0o600)
        except OSError:
            pass
        return key, cert

    # --- Leaf certs --------------------------------------------------------
    def _mint_leaf(self, host: str):
        key = ec.generate_private_key(ec.SECP256R1())  # fast: one per host
        now = datetime.datetime.now(datetime.timezone.utc)

        try:
            san = x509.IPAddress(ipaddress.ip_address(host))
        except ValueError:
            san = x509.DNSName(host)

        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host[:64])]))
            .issuer_name(self.ca_cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - ONE_DAY)
            .not_valid_after(now + datetime.timedelta(days=825))
            .add_extension(x509.SubjectAlternativeName([san]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self.ca_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .sign(self.ca_key, hashes.SHA256())
        )

        key_path = self._leaf_dir / f"{_fname(host)}.key"
        crt_path = self._leaf_dir / f"{_fname(host)}.crt"
        key_path.touch(mode=0o600)
        key_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        crt_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        return str(crt_path), str(key_path)

    def server_context(self, host: str) -> ssl.SSLContext:
        """An SSLContext presenting a leaf cert for `host`, signed by our CA."""
        with self._lock:
            host = host.lower()
            ctx = self._ctx_cache.get(host)
            if ctx is not None:
                return ctx

            crt_path = self._leaf_dir / f"{_fname(host)}.crt"
            key_path = self._leaf_dir / f"{_fname(host)}.key"
            if not (crt_path.exists() and key_path.exists()):
                crt_path_s, key_path_s = self._mint_leaf(host)
            else:
                crt_path_s, key_path_s = str(crt_path), str(key_path)

            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=crt_path_s, keyfile=key_path_s)
            # HTTP/1.1 only — keeps interception tractable.
            try:
                ctx.set_alpn_protocols(["http/1.1"])
            except NotImplementedError:
                pass
            self._ctx_cache[host] = ctx
            return ctx
