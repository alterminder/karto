"""Certificate-binding (RFC 8705 ``cnf.x5t#S256``) helpers shared by the issuer and the checker.

Stdlib plus cryptography only: the scope checker imports this module at
startup so the first certificate-bound request never cold-imports
fastmcp/mcp through scope_issuer -> handoff_bundle inside the request
thread (a deployed sidecar can have a 2 s extAuthz timeout).
"""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Any


def valid_spiffe_id(value: Any) -> bool:
    """A SPIFFE ID per the SPIFFE-ID spec §2: scheme ``spiffe``, a trust
    domain of lowercase [a-z0-9._-] up to 255 bytes, then a workload path of
    non-empty [a-zA-Z0-9._-] segments with no ``.``/``..`` segment and no
    trailing ``/``; no query, fragment, userinfo or port; at most 2048 bytes
    total. Shared by the issuer (--agent-id) and the checker (the
    gateway-forwarded identity), so both ends validate identically."""
    import re

    if not isinstance(value, str) or not value.isascii():
        return False
    if len(value.encode()) > 2048 or not value.startswith("spiffe://"):
        return False
    rest = value[len("spiffe://"):]
    domain, sep, path = rest.partition("/")
    if not sep or not re.fullmatch(r"[a-z0-9._-]{1,255}", domain):
        return False
    if not path or path.endswith("/"):
        return False
    segments = path.split("/")
    return all(
        re.fullmatch(r"[a-zA-Z0-9._-]+", segment) and segment not in (".", "..")
        for segment in segments
    )


_PEM_CERT_RE = re.compile(
    rb"\A-----BEGIN CERTIFICATE-----\r?\n"
    rb"[A-Za-z0-9+/=\r\n]+?"
    rb"-----END CERTIFICATE-----\r?\n?\Z"
)


def parse_agent_cert(pem: bytes | str):
    """Exactly ONE framed PEM certificate, parsed once: surrounding junk,
    DER input and multi-certificate chains are refused (ValueError). Both
    the SPIFFE SAN and the RFC 8705 thumbprint are derived from this one
    object, so what is validated is exactly what is bound."""
    from cryptography import x509

    raw = pem.encode() if isinstance(pem, str) else pem
    if not isinstance(raw, bytes) or not _PEM_CERT_RE.fullmatch(raw):
        raise ValueError("agent certificate must be exactly one PEM CERTIFICATE block")
    try:
        certs = x509.load_pem_x509_certificates(raw)
    except ValueError as error:
        raise ValueError("agent certificate is not a parseable PEM certificate") from error
    if len(certs) != 1:
        raise ValueError("agent certificate must be exactly one PEM CERTIFICATE block")
    return certs[0]


def cert_spiffe_id(cert) -> str:
    """The SPIFFE ID of a parsed certificate: its FIRST spiffe:// URI SAN
    (the same choice agentgateway makes for source.tls.spiffe_id). An
    invalid first SPIFFE SAN is an error, never skipped for a later valid
    one — the gateway would forward the invalid value. ValueError when the
    certificate carries no SPIFFE SAN or the first one is malformed."""
    from cryptography import x509

    try:
        sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        raise ValueError("agent certificate carries no SPIFFE URI SAN") from None
    for uri in sans.get_values_for_type(x509.UniformResourceIdentifier):
        if uri.startswith("spiffe://"):
            if not valid_spiffe_id(uri):
                raise ValueError(f"agent certificate's first SPIFFE URI SAN is malformed: {uri[:120]!r}")
            return uri
    raise ValueError("agent certificate carries no SPIFFE URI SAN")


def cert_thumbprint_s256(cert) -> str:
    """RFC 8705 §3.1 x5t#S256 of a parsed certificate:
    base64url(SHA-256(DER)), no padding."""
    from cryptography.hazmat.primitives import serialization

    der = cert.public_bytes(serialization.Encoding.DER)
    return base64.urlsafe_b64encode(hashlib.sha256(der).digest()).rstrip(b"=").decode()
