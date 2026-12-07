"""The Connections settings store: one owner-only SQLite file.

``<data_dir>/karto.db`` holds the upstream servers set on the Connections page,
including their auth tokens. The directory is created mode 0700 and the file
mode 0600 before anything is written, and the database runs with
``journal_mode=DELETE``: SQLite gives its rollback journal the same mode as the
database file, so no world-readable sidecar ever exists.

Precedence: on the first start (the database was never seeded) the upstreams
from ``proxy.yaml`` seed it. From then on the database is the only source of
truth for upstreams, routes and connection mode; ``proxy.yaml`` keeps other settings (mappings, node
cap, query timeout, evidence root). Delete the file to reseed from the yaml.

Tokens typed on the page are stored as literal values: they never go through
``${ENV_VAR}`` substitution, so a page user cannot read the proxy's environment.
Header templates seeded from ``proxy.yaml`` keep their ``${VAR}`` form and are
resolved from the environment at connect time, exactly as before.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

import httpx2
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import HEADER_NAME_RE, Upstream, check_credential, valid_header_value
from .redact import MIN_CREDENTIAL, register_secret
from .tool_routing import parse_routes, validate_upstream_names, validate_upstreams

DB_NAME = "karto.db"
DB_KEY_ENV = "KARTO_DB_KEY"
DB_KEY_FILE_ENV = "KARTO_DB_KEY_FILE"
ENC_PREFIX = "enc:v1:"
_UNSET = object()
_LOG = logging.getLogger(__name__)
AUTH_TYPES = ("none", "bearer", "header", "env")
MIN_TOKEN = MIN_CREDENTIAL
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS upstreams (
    name        TEXT PRIMARY KEY,
    position    INTEGER NOT NULL,
    enabled     INTEGER NOT NULL,
    url         TEXT,
    command     TEXT,
    env         TEXT NOT NULL DEFAULT '[]',
    env_headers TEXT NOT NULL DEFAULT '[]',
    auth_type   TEXT NOT NULL DEFAULT 'none',
    header_name TEXT,
    secret      TEXT
);
"""


class SettingsError(ValueError):
    """A rejected settings write. Messages never contain a header value."""


class StoreKeyError(SettingsError):
    """Missing, malformed, or wrong encryption key for karto.db secrets.

    Messages never contain key material, ciphertext, or plaintext secrets.
    """


class StoreConfigError(SettingsError):
    """Connections store belongs to a different config file."""


def _aad(name: str) -> bytes:
    return f"karto.db:upstreams.secret:{name}".encode("utf-8")


def is_encrypted_secret(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def _register_key_forms(key: bytes, raw_text: str | None = None) -> None:
    if raw_text:
        register_secret(raw_text)
    register_secret(key.hex())
    register_secret(base64.b64encode(key).decode("ascii"))
    register_secret(base64.urlsafe_b64encode(key).decode("ascii"))


def _parse_key_text(text: str, source: str) -> bytes:
    stripped = text.strip()
    if len(stripped) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in stripped):
        return bytes.fromhex(stripped)
    if stripped and len(stripped) in (43, 44) and stripped.isascii():
        padded = stripped + ("=" if len(stripped) == 43 else "")
        try:
            if "-" in padded or "_" in padded:
                if "+" in padded or "/" in padded:
                    raise ValueError("mixed alphabet")
                decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
                if base64.urlsafe_b64encode(decoded).decode("ascii") != padded:
                    raise ValueError("non-canonical")
            else:
                decoded = base64.b64decode(padded.encode("ascii"), validate=True)
            if len(decoded) == 32:
                return decoded
        except ValueError:
            pass
    if len(stripped) >= MIN_CREDENTIAL:
        register_secret(stripped)
    raise StoreKeyError(
        f"{source} must be a 32-byte key encoded as base64 (44 chars) or hex (64 chars)"
    )


def load_db_key(env: Mapping[str, str] | None = None) -> bytes | None:
    """Load the 32-byte AES-256-GCM key from KARTO_DB_KEY or KARTO_DB_KEY_FILE.

    Empty/whitespace values count as unset (e.g. compose ``${KARTO_DB_KEY:-}``).
    Never auto-creates a key file and never logs or echoes key material.
    """
    source = os.environ if env is None else env
    raw_env = (source.get(DB_KEY_ENV) or "").strip()
    raw_file = (source.get(DB_KEY_FILE_ENV) or "").strip()
    if raw_env and raw_file:
        raise StoreKeyError(f"set either {DB_KEY_ENV} or {DB_KEY_FILE_ENV}, not both")
    if raw_env:
        key = _parse_key_text(raw_env, DB_KEY_ENV)
        _register_key_forms(key, raw_env)
        return key
    if raw_file:
        path = Path(raw_file)
        try:
            # Follow symlinks so Kubernetes Secret mounts (..data/...) work.
            info = os.stat(path)
            if not stat.S_ISREG(info.st_mode):
                raise StoreKeyError(f"{DB_KEY_FILE_ENV} must point to a regular file")
            if info.st_size > 256:
                raise StoreKeyError(f"{DB_KEY_FILE_ENV} is too large to be a 32-byte key")
            if info.st_mode & 0o004:
                _LOG.warning(
                    "%s is world-readable; recommend mode 0400 or 0600",
                    DB_KEY_FILE_ENV,
                )
            raw = path.read_bytes()
        except StoreKeyError:
            raise
        except OSError as exc:
            raise StoreKeyError(
                f"{DB_KEY_FILE_ENV} could not be read: {exc.strerror or type(exc).__name__}"
            ) from None
        if len(raw) == 32:
            if raw.isascii() and raw.decode("ascii").isprintable():
                _LOG.warning(
                    "%s holds 32 printable characters, used as raw key bytes; "
                    "it looks like a password, use a random key "
                    "(openssl rand -base64 32)",
                    DB_KEY_FILE_ENV,
                )
            _register_key_forms(raw)
            return raw
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            raise StoreKeyError(
                f"{DB_KEY_FILE_ENV} must contain 32 raw bytes or a base64/hex 32-byte key"
            ) from None
        key = _parse_key_text(text, DB_KEY_FILE_ENV)
        _register_key_forms(key, text.strip())
        return key
    return None


def encrypt_secret(cipher: AESGCM, name: str, plaintext: str) -> str:
    nonce = os.urandom(12)
    ciphertext = cipher.encrypt(nonce, plaintext.encode("utf-8"), _aad(name))
    return ENC_PREFIX + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_secret(cipher: AESGCM | None, name: str, stored: str) -> str:
    if not is_encrypted_secret(stored):
        return stored
    if cipher is None:
        raise StoreKeyError(
            f"upstream {name!r} secret is encrypted, but neither "
            f"{DB_KEY_ENV} nor {DB_KEY_FILE_ENV} is configured"
        )
    encoded = stored[len(ENC_PREFIX):]
    try:
        raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise StoreKeyError(
            f"upstream {name!r} secret cannot be decrypted: malformed ciphertext"
        ) from None
    if len(raw) < 28:
        raise StoreKeyError(
            f"upstream {name!r} secret cannot be decrypted: truncated ciphertext"
        )
    nonce, ciphertext = raw[:12], raw[12:]
    try:
        return cipher.decrypt(nonce, ciphertext, _aad(name)).decode("utf-8")
    except (InvalidTag, UnicodeDecodeError):
        raise StoreKeyError(
            f"upstream {name!r} secret cannot be decrypted: wrong key or corrupted ciphertext"
        ) from None


def credential_fingerprint_key(data_dir: str | Path) -> bytes:
    directory = Path(data_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "credential-fingerprint.key"
    if not path.exists():
        fd, temporary = tempfile.mkstemp(prefix=".credential-key-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(os.urandom(32))
                handle.flush()
                os.fsync(handle.fileno())
            # Publish a complete key without replacing a concurrent install's key.
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("credential fingerprint key must be a regular 0600 file")
        key = handle.read(33)
    if len(key) != 32:
        raise ValueError("credential fingerprint key must contain 32 bytes")
    return key


def yaml_seed_fingerprint(
    upstreams: tuple[Upstream, ...], connection_mode: str | None = None
) -> str:
    """Deterministic SHA-256 of YAML upstream definitions (never resolved secrets)."""
    mode = connection_mode or (
        "gateway" if any(u.kind == "gateway" for u in upstreams) else "direct"
    )
    payload = {
        "connection_mode": mode,
        "upstreams": [
            {
                "name": u.name,
                "enabled": bool(u.enabled),
                "url": u.url,
                "command": list(u.command) if u.command else None,
                "env": list(u.env),
                "headers": [[k, v] for k, v in u.headers],
                "kind": u.kind,
                "routes": [r.as_dict() for r in u.routes],
                "registry": u.registry,
            }
            for u in sorted(upstreams, key=lambda item: item.name)
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def open_store(
    data_dir: str | Path, *, key: bytes | None | object = _UNSET
) -> "SettingsStore":
    resolved_key = load_db_key() if key is _UNSET else key
    if resolved_key is not None:
        if not isinstance(resolved_key, bytes) or len(resolved_key) != 32:
            raise StoreKeyError("database encryption key must be 32 bytes")
        _register_key_forms(resolved_key)
    data_dir = Path(data_dir)
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)  # mkdir's mode is masked and skips existing dirs
    path = data_dir / DB_NAME
    # Create the file owner-only before SQLite ever opens it.
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    os.chmod(path, 0o600)
    return SettingsStore(path, key=resolved_key)


class SettingsStore:
    """Used only on the owner event loop's thread (see viewer.SnapshotReader)."""

    def __init__(self, path: Path, *, key: bytes | None = None) -> None:
        if key is not None:
            if not isinstance(key, bytes) or len(key) != 32:
                raise StoreKeyError("database encryption key must be 32 bytes")
            _register_key_forms(key)
            self._cipher: AESGCM | None = AESGCM(key)
        else:
            self._cipher = None
            _LOG.warning(
                "%s and %s are not set; stored upstream secrets in karto.db are unencrypted",
                DB_KEY_ENV,
                DB_KEY_FILE_ENV,
            )
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA journal_mode=DELETE")
            self.conn.executescript(_SCHEMA)
            columns = {r[1] for r in self.conn.execute("PRAGMA table_info(upstreams)")}
            if "kind" not in columns:
                self.conn.execute("ALTER TABLE upstreams ADD COLUMN kind TEXT NOT NULL DEFAULT 'direct'")
            if "routes" not in columns:
                self.conn.execute("ALTER TABLE upstreams ADD COLUMN routes TEXT NOT NULL DEFAULT '[]'")
            if "registry" not in columns:
                self.conn.execute("ALTER TABLE upstreams ADD COLUMN registry TEXT")
            self.conn.execute(
                "UPDATE upstreams SET auth_type='env'"
                " WHERE auth_type='none' AND env_headers != '[]'"
            )
            self.conn.commit()
            for row in self.rows():
                if row["secret"] is not None:
                    register_secret(self._decrypt_secret(row["name"], row["secret"]))
        except Exception:
            self.conn.close()
            raise

    @property
    def encrypted(self) -> bool:
        return self._cipher is not None

    def _encrypt_secret(self, name: str, plaintext: str) -> str:
        if self._cipher is None:
            return plaintext
        return encrypt_secret(self._cipher, name, plaintext)

    def _decrypt_secret(self, name: str, stored: str) -> str:
        return decrypt_secret(self._cipher, name, stored)

    def read_secret(self, name: str) -> str | None:
        row = self.row(name)
        if row is None or row["secret"] is None:
            return None
        return self._decrypt_secret(name, row["secret"])

    def to_upstream(self, row: sqlite3.Row) -> Upstream:
        return to_upstream(row, cipher=self._cipher)

    def encrypt_secrets(self) -> dict[str, int]:
        """Re-encrypt every non-null secret row with the configured key.

        Legacy plaintext rows are encrypted and already-encrypted rows are
        re-encrypted with fresh nonces, followed by VACUUM so freed SQLite
        pages do not retain old plaintext bytes.

        The snapshot and the updates share one ``BEGIN IMMEDIATE`` transaction:
        scanning outside the write lock would let a save on another connection
        land between the read and the rewrite, and the older token captured in
        the snapshot would silently replace it. VACUUM cannot run inside a
        transaction, so the lock is released before it.
        """
        if self._cipher is None:
            raise StoreKeyError(
                f"cannot encrypt secrets: neither {DB_KEY_ENV} nor {DB_KEY_FILE_ENV} is configured"
            )
        updates: list[tuple[str, str]] = []
        migrated_plaintext = 0
        reencrypted = 0
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for row in self.rows():
                stored = row["secret"]
                if stored is None:
                    continue
                name = row["name"]
                was_encrypted = is_encrypted_secret(stored)
                plaintext = self._decrypt_secret(name, stored)
                updates.append((self._encrypt_secret(name, plaintext), name))
                if was_encrypted:
                    reencrypted += 1
                else:
                    migrated_plaintext += 1
            for new_stored, name in updates:
                self.conn.execute(
                    "UPDATE upstreams SET secret=? WHERE name=?",
                    (new_stored, name),
                )
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise
        if updates:
            self.conn.execute("VACUUM")
            os.chmod(self.path, 0o600)
        return {
            "total": len(updates),
            "migrated_plaintext": migrated_plaintext,
            "reencrypted": reencrypted,
        }

    def close(self) -> None:
        self.conn.close()

    def seed(
        self,
        upstreams: tuple[Upstream, ...],
        connection_mode: str | None = None,
        *,
        config_id: str | None = None,
    ) -> bool:
        """Seed once from proxy.yaml; returns True if this call seeded."""
        if self.conn.execute("SELECT 1 FROM meta WHERE key='seeded'").fetchone():
            return False
        with self.conn:
            for index, upstream in enumerate(upstreams):
                self.conn.execute(
                    "INSERT OR REPLACE INTO upstreams (name, position, enabled, url,"
                    " command, env, env_headers, auth_type, kind, routes, registry)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        upstream.name,
                        index,
                        int(upstream.enabled),
                        upstream.url,
                        json.dumps(list(upstream.command)) if upstream.command else None,
                        json.dumps(list(upstream.env)),
                        json.dumps([list(pair) for pair in upstream.headers]),
                        "env" if upstream.headers else "none",
                        upstream.kind,
                        json.dumps([r.as_dict() for r in upstream.routes]),
                        upstream.registry,
                    ),
                )
            mode = connection_mode or ("gateway" if any(u.kind == "gateway" for u in upstreams) else "direct")
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('connection_mode', ?)", (mode,))
            self.conn.execute(
                "INSERT OR REPLACE INTO meta VALUES ('seeded_yaml_sha256', ?)",
                (yaml_seed_fingerprint(upstreams, mode),),
            )
            if config_id is not None:
                self.conn.execute(
                    "INSERT OR REPLACE INTO meta VALUES ('seeded_config', ?)",
                    (config_id,),
                )
            self.conn.execute("INSERT INTO meta VALUES ('seeded', 'proxy.yaml')")
        return True

    def _meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def check_seed_match(
        self,
        upstreams: tuple[Upstream, ...],
        connection_mode: str | None = None,
        *,
        config_id: str | None = None,
        config_label: str = "proxy.yaml",
    ) -> str | None:
        """Verify an already-seeded store belongs to this config and check for YAML drift."""
        if self._meta("seeded") is None:
            return None
        seeded_config = self._meta("seeded_config")
        if seeded_config is not None and config_id is not None and seeded_config != config_id:
            raise StoreConfigError(
                f"Connections store {self.path} was seeded from {seeded_config}, not {config_id}. "
                f"Use a separate --data-dir for this config, or delete {self.path} to reseed it."
            )
        seeded_sha = self._meta("seeded_yaml_sha256")
        if seeded_sha is not None and yaml_seed_fingerprint(upstreams, connection_mode) != seeded_sha:
            enabled = [u.name for u in self.enabled_upstreams()]
            active_names = ", ".join(enabled) if enabled else "none enabled"
            return (
                f"Upstreams in {config_label} changed since {self.path} was seeded; "
                f"the store's upstreams ({active_names}) remain active instead of the YAML changes. "
                f"Edit servers on the Connections page or delete {self.path} to reseed."
            )
        return None

    def rows(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM upstreams ORDER BY position, name"
        ).fetchall()

    def row(self, name: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM upstreams WHERE name=?", (name,)
        ).fetchone()

    @property
    def connection_mode(self) -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key='connection_mode'").fetchone()
        return row[0] if row else "direct"

    def save_mode(self, mode: str) -> None:
        if mode not in ("direct", "gateway"):
            raise SettingsError("connection_mode must be direct or gateway")
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('connection_mode', ?)", (mode,))

    def enabled_upstreams(self) -> tuple[Upstream, ...]:
        rows = [row for row in self.rows() if row["enabled"]]
        if self.connection_mode == "direct":
            return tuple(self.to_upstream(row) for row in rows if row["kind"] == "direct")
        routed = {
            route.server for row in rows if row["kind"] == "gateway"
            for route in parse_routes(json.loads(row["routes"]))
        }
        return tuple(self.to_upstream(row) for row in rows
                     if row["kind"] == "gateway" or row["name"] not in routed)

    def save(
        self, name: str, body: dict[str, Any], *, known: bool,
        mapped_servers: Iterable[str] = (),
    ) -> None:
        """Insert or update one upstream from a page request.

        ``known`` is True for a server with a mapping file; any other name is
        an "Other MCP" (unmapped, all tools refused) server and must be a valid new name.
        An empty ``token`` keeps the stored one; ``remove_token`` clears it.
        """
        row = self.row(name)
        if row is None and not known and not NAME_RE.match(name):
            raise SettingsError(
                "name must be 1-32 characters: lowercase letters, digits and "
                "'-', starting with a letter"
            )
        if body.get("delete"):
            if known or row is None:
                raise SettingsError("only an Other MCP server can be removed")
            with self.conn:
                self.conn.execute("DELETE FROM upstreams WHERE name=?", (name,))
            return
        is_command = row is not None and row["command"] is not None
        enabled = body.get("enabled", bool(row["enabled"]) if row else False)
        if not isinstance(enabled, bool):
            raise SettingsError("enabled must be true or false")
        url = row["url"] if row else None
        if "url" in body:
            given = body["url"]
            if given is not None and not isinstance(given, str):
                raise SettingsError("url must be a string")
            given = (given or "").strip() or None
            if given is not None:
                check_url(given)
            if not is_command or given is not None:
                url = given
                is_command = False
        if enabled and not is_command and url is None:
            raise SettingsError("an enabled server needs a URL")
        kind = body.get("kind", row["kind"] if row else "direct")
        if kind not in ("direct", "gateway"):
            raise SettingsError("kind must be direct or gateway")
        if row is not None and kind != row["kind"]:
            raise SettingsError("a tile cannot change between direct server and gateway; create a separate tile")
        if kind != "gateway" and "routes" in body:
            raise SettingsError("routes require kind: gateway")
        try:
            validate_upstream_names([r["name"] for r in self.rows() if r["name"] != name] + [name])
            routes = parse_routes(body.get("routes", json.loads(row["routes"]) if row else []))
            candidate = Upstream(name, name, tuple(json.loads(row["command"])) if is_command else None,
                                 url, (), kind=kind, routes=routes)
            validate_upstreams((candidate,), mapped_servers)
            others = tuple(self.to_upstream(r) for r in self.rows()
                           if r["enabled"] and r["kind"] == kind and r["name"] != name)
            validate_upstreams(others + ((candidate,) if enabled else ()), mapped_servers)
        except ValueError as exc:
            raise SettingsError(str(exc)) from None
        env_headers = row["env_headers"] if row else "[]"
        auth_type = body.get("auth_type", row["auth_type"] if row else "none")
        if auth_type not in AUTH_TYPES:
            raise SettingsError("auth_type must be none, bearer or header")
        if auth_type == "env" and (env_headers == "[]" or row["auth_type"] != "env"):
            raise SettingsError(
                "the proxy.yaml headers were replaced; choose none, bearer or header"
            )
        if auth_type == "env" and (
            body.get("remove_token") or _origin(url) != _origin(row["url"])
        ):
            auth_type = "none"
        if auth_type != "env":
            env_headers = "[]"
        if is_command and auth_type not in ("none", "env"):
            raise SettingsError("a stdio server takes credentials from its env")
        header_name = body.get("header_name", row["header_name"] if row else None)
        if auth_type == "header":
            if not isinstance(header_name, str) or not HEADER_NAME_RE.match(header_name):
                raise SettingsError("header name is not a valid HTTP header name")
        else:
            header_name = None
        secret = (
            self._decrypt_secret(name, row["secret"])
            if row is not None and row["secret"] is not None
            else None
        )
        token = body.get("token") or ""
        if not isinstance(token, str):
            raise SettingsError("token must be a string")
        if body.get("remove_token") or (
            not token and row is not None and _origin(url) != _origin(row["url"])
        ):
            secret = None
        elif token:
            if len(token) < MIN_TOKEN:
                raise SettingsError(f"a token must be at least {MIN_TOKEN} characters")
            secret = token
        if auth_type in ("none", "env"):
            secret = None
        elif secret is not None:
            if self._cipher is None and is_encrypted_secret(secret):
                raise SettingsError("token must not start with the internal encryption prefix")
            value = f"Bearer {secret}" if auth_type == "bearer" else secret
            if not valid_header_value(value):
                raise SettingsError("token is not a valid HTTP header value")
            try:
                check_credential(name, header_name or "Authorization", value)
            except ValueError as exc:
                raise SettingsError(str(exc)) from None
            register_secret(secret)
        stored_secret = self._encrypt_secret(name, secret) if secret is not None else None
        with self.conn:
            if row is None:
                position = self.conn.execute(
                    "SELECT COALESCE(MAX(position), -1) + 1 FROM upstreams"
                ).fetchone()[0]
                self.conn.execute(
                    "INSERT INTO upstreams (name, position, enabled, url, auth_type,"
                    " header_name, secret, kind, routes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (name, position, int(enabled), url, auth_type, header_name, stored_secret,
                     kind, json.dumps([r.as_dict() for r in routes])),
                )
            else:
                self.conn.execute(
                    "UPDATE upstreams SET enabled=?, url=?, auth_type=?,"
                    " header_name=?, secret=?, env_headers=?, kind=?, routes=? WHERE name=?",
                    (int(enabled), url, auth_type, header_name, stored_secret, env_headers,
                     kind, json.dumps([r.as_dict() for r in routes]), name),
                )
                if not is_command and row["command"] is not None:
                    self.conn.execute(
                        "UPDATE upstreams SET command=NULL, env='[]' WHERE name=?",
                        (name,),
                    )


def _origin(url: str | None) -> tuple[str, str, int | None] | None:
    if url is None:
        return None
    parts = urlsplit(url)
    default = {"http": 80, "https": 443}.get(parts.scheme.lower())
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port or default


def check_url(url: str) -> None:
    """Reject anything but a well-formed http(s) URL with a host and no
    userinfo (credentials belong in the auth fields, never in a URL)."""
    if len(url) > 2048:
        raise SettingsError("url is too long")
    if any(ch.isspace() or ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url):
        raise SettingsError("url must not contain spaces or control characters")
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError on a malformed port
        httpx2.URL(url)
    except Exception:
        raise SettingsError("url is not a valid http(s) URL") from None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise SettingsError("url must be http:// or https:// with a host")
    if parts.username is not None or parts.password is not None:
        raise SettingsError("put credentials in the auth fields, not in the url")


def to_upstream(row: sqlite3.Row, *, cipher: AESGCM | None = None) -> Upstream:
    secret_headers: tuple[tuple[str, str], ...] = ()
    if row["secret"] is not None:
        plaintext = decrypt_secret(cipher, row["name"], row["secret"])
        if row["auth_type"] == "bearer":
            secret_headers = (("Authorization", f"Bearer {plaintext}"),)
        elif row["auth_type"] == "header":
            secret_headers = ((row["header_name"], plaintext),)
    command = json.loads(row["command"]) if row["command"] else None
    return Upstream(
        name=row["name"],
        prefix=row["name"],
        command=tuple(command) if command else None,
        url=row["url"],
        env=tuple(json.loads(row["env"])),
        headers=tuple(tuple(pair) for pair in json.loads(row["env_headers"]))
        if row["auth_type"] == "env"
        else (),
        secret_headers=secret_headers,
        kind=row["kind"],
        routes=parse_routes(json.loads(row["routes"])),
        registry=row["registry"],
    )
