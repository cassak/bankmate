"""Выпуск внутреннего CA и сертификатов сервисов для mTLS.

    python -m bankmate.certs OUT_DIR [--release bankmate --namespace bankmate]

Раскладка как у cert-manager: OUT_DIR/<service>/{ca.crt, tls.crt, tls.key} — каждому
сервису монтируется только его папка (чужих ключей он не видит).

Для локального запуска и kind. В продакшене сертификаты выпускает cert-manager
(или корпоративный PKI) и ротирует их сам.

Сервисы и назначение сертификатов:
  api       — клиент (вызывает агента)
  agent     — сервер (gRPC) и клиент (вызывает MCP-сервер)
  mcp-bank  — сервер (HTTPS)
"""

import argparse
import datetime as dt
import ipaddress
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

SERVER, CLIENT = ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH
SERVICES = {"api": [CLIENT], "agent": [SERVER, CLIENT], "mcp-bank": [SERVER]}
CA_DAYS, CERT_DAYS = 3650, 365


def _name(cn: str) -> x509.Name:
    return x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "BankMate"),
        x509.NameAttribute(NameOID.COMMON_NAME, cn),
    ])  # fmt: skip


def _pem_key(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())  # fmt: skip


def make_ca(now: dt.datetime):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("BankMate Internal CA"))
        .issuer_name(_name("BankMate Internal CA"))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False,
                                     key_encipherment=False, data_encipherment=False,
                                     key_agreement=False, key_cert_sign=True, crl_sign=True,
                                     encipher_only=False, decipher_only=False), critical=True)
        .sign(key, hashes.SHA256())
    )  # fmt: skip
    return key, cert


def dns_names(service: str, release: str, namespace: str) -> list[str]:
    """Имена, по которым к сервису обращаются: compose, Kubernetes (короткое и FQDN), localhost."""
    k8s = f"{release}-{service}"
    return [service, k8s, f"{k8s}.{namespace}", f"{k8s}.{namespace}.svc",
            f"{k8s}.{namespace}.svc.cluster.local", "localhost"]  # fmt: skip


def make_cert(service: str, usages, ca_key, ca_cert, names: list[str], now: dt.datetime):
    key = ec.generate_private_key(ec.SECP256R1())
    san = [x509.DNSName(n) for n in names] + [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(service))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=CERT_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage(usages), critical=False)
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


def generate(out: Path, release: str = "bankmate", namespace: str = "bankmate") -> list[Path]:
    """Выпускает CA и сертификаты сервисов. Ключ CA не сохраняется: перевыпуск — это новый
    CA и новые сертификаты для всех (для демо проще и безопаснее)."""
    now = dt.datetime.now(dt.UTC)
    ca_key, ca_cert = make_ca(now)
    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM)
    written = []
    for service, usages in SERVICES.items():
        d = out / service
        d.mkdir(parents=True, exist_ok=True)
        key, cert = make_cert(service, usages, ca_key, ca_cert,
                              dns_names(service, release, namespace), now)  # fmt: skip
        (d / "ca.crt").write_bytes(ca_pem)
        (d / "tls.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (d / "tls.key").write_bytes(_pem_key(key))
        (d / "tls.key").chmod(0o600)
        written += [d / "ca.crt", d / "tls.crt", d / "tls.key"]
    return written


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("out", type=Path)
    p.add_argument("--release", default="bankmate")
    p.add_argument("--namespace", default="bankmate")
    a = p.parse_args()
    for f in generate(a.out, a.release, a.namespace):
        print(f)


if __name__ == "__main__":
    main()
