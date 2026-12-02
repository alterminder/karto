"""The agentgateway ``extAuthz`` scope checker (docs/design/graph-scoped-gateway-access.md),
run as a sidecar on localhost: ``karto scope-check``.
"""

from __future__ import annotations

import base64
import fcntl
import hmac
import json
import logging
import os
import posixpath
import re
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
import yaml

from .cert_binding import cert_spiffe_id, cert_thumbprint_s256, parse_agent_cert, valid_spiffe_id

MAX_BODY = 65536  # the gateway's includeRequestBody maxRequestBytes
MODE_HEADER = "x-scope-check-mode"
METADATA_MODE = "metadata"
# Sender binding: gateway-set headers carrying the verified downstream mTLS identity
# (from source.tls); the example gateway config overwrites client-supplied copies.
SPIFFE_HEADER = "x-agent-spiffe-id"
CLIENT_CERT_HEADER = "x-agent-client-cert"
REQUIRE_BINDING_HEADER = "x-scope-check-require-binding"
MAX_DENY_REASON = 512
MAX_DENY_ID = 128
MAX_DENY_BODY = 1024
JSONRPC_SCOPE_DENIED = -32001
_NO_ID = object()
SAFE_METHODS = frozenset({"initialize", "ping", "tools/list", "server/discover"})
QUIET_ALLOW_REASONS = frozenset({"not a tool call", "protocol stream", "session end"})
REQUIRED_CLAIMS = [
    "iss", "aud", "sub", "iat", "exp", "jti",
    "scope_id", "run_id", "bundle_digest", "mode", "resources", "actions",
]
GITHUB_VERBS = frozenset({"read", "create_branch", "push_files", "create_pull_request"})
GITHUB_KINDS = frozenset({"Commit", "PullRequest"})
GITHUB_BRANCH_PREFIX = "fix/"
MAX_CUMULATIVE_PUSH_FILES = 20
# The only mode github-mcp-server v2.2.0 can write with push_files: it builds
# every Git tree entry with the fixed blob mode (pkg/github/repositories.go).
GIT_BLOB_MODE = "100644"
# The tree-entry types the git trees API reports, with the modes each one can
# carry. An entry outside this table is malformed, and a listing that holds one
# proves nothing about the names it does not list.
GIT_ENTRY_MODES = {
    "tree": frozenset({"040000"}),
    "blob": frozenset({GIT_BLOB_MODE, "100755", "120000"}),
    "commit": frozenset({"160000"}),
}

log = logging.getLogger("karto.scope-check")


def _valid_rpc_id(rpc: dict[str, Any]) -> Any:
    if "id" not in rpc:
        return _NO_ID
    req_id = rpc["id"]
    if isinstance(req_id, bool):
        return _NO_ID
    if isinstance(req_id, int) and -(1 << 63) <= req_id < (1 << 63):
        return req_id
    if isinstance(req_id, str) and len(json.dumps(req_id, ensure_ascii=True)) <= MAX_DENY_ID:
        return req_id
    return _NO_ID


def _build_deny_body(rpc_id: int | str, reason: str) -> str:
    prefix = "scope-check denied: "

    def _serialize(msg: str) -> str:
        return json.dumps(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": JSONRPC_SCOPE_DENIED, "message": msg},
            },
            separators=(",", ":"),
            ensure_ascii=True,
        )

    trimmed = reason[:MAX_DENY_REASON]
    payload = _serialize(prefix + trimmed)
    if len(payload.encode("utf-8")) <= MAX_DENY_BODY:
        return payload

    lo, hi = 0, len(trimmed)
    best = _serialize("scope-check denied")
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _serialize(prefix + trimmed[:mid])
        if len(candidate.encode("utf-8")) <= MAX_DENY_BODY:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def load_rules(path: str | Path) -> dict[str, dict[str, str]]:
    data = yaml.safe_load(Path(path).read_text())
    tools = data.get("tools") if isinstance(data, dict) else None
    if not isinstance(tools, dict) or not tools:
        raise ValueError("rules file must have a non-empty tools mapping")
    rules: dict[str, dict[str, str]] = {}
    for name, rule in tools.items():
        if not isinstance(name, str) or not isinstance(rule, dict):
            raise ValueError("each rule must be a mapping under a tool name")
        if "github" in rule:
            verb = rule["github"]
            if not (isinstance(verb, str) and verb in GITHUB_VERBS):
                raise ValueError(f"github rule {name} needs a github verb in {sorted(GITHUB_VERBS)}")
            carried = sorted({"kind", "kind_arg", "api_version", "namespace_arg", "name_arg",
                              "action", "target_kind"} & set(rule))
            if carried:
                raise ValueError(f"github rule {name} must not carry {carried}")
            rules[name] = {"github": verb}
            continue
        if not (isinstance(rule.get("namespace_arg"), str) and rule["namespace_arg"]):
            raise ValueError(f"rule {name} needs a namespace_arg")
        if "action" in rule or "target_kind" in rule:
            if not (isinstance(rule.get("action"), str) and rule["action"]):
                raise ValueError(f"write rule {name} needs an action")
            if not (isinstance(rule.get("target_kind"), str) and rule["target_kind"]):
                raise ValueError(f"write rule {name} needs a target_kind")
            if not (isinstance(rule.get("name_arg"), str) and rule["name_arg"]):
                raise ValueError(f"write rule {name} needs a name_arg")
            if "kind" in rule or "kind_arg" in rule:
                raise ValueError(f"write rule {name} must not carry kind or kind_arg")
        else:
            has_kind = isinstance(rule.get("kind"), str) and bool(rule["kind"])
            has_kind_arg = isinstance(rule.get("kind_arg"), str) and bool(rule["kind_arg"])
            if has_kind == has_kind_arg:
                raise ValueError(f"rule {name} needs exactly one of kind or kind_arg")
            if "name_arg" in rule and not (isinstance(rule["name_arg"], str) and rule["name_arg"]):
                raise ValueError(f"rule {name} has an empty name_arg")
        rules[name] = {
            key: rule[key]
            for key in ("kind", "kind_arg", "api_version", "namespace_arg", "name_arg", "action", "target_kind")
            if key in rule
        }
    return rules


class GithubState:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.scopes: dict[str, dict[str, Any]] = {}
        if self.path.exists():
            self._check_data_file_mode()
            self.scopes = self._read_disk()

    def _check_data_file_mode(self) -> None:
        if self.path.stat().st_mode & 0o077:
            raise ValueError(f"github state file {self.path} must be 0600, not wider")

    def _read_disk(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        self._check_data_file_mode()
        try:
            data = json.loads(self.path.read_text())
        except ValueError as error:
            raise ValueError(f"github state file {self.path} is not valid JSON") from error
        return self._validated(data)

    @staticmethod
    def _validated(data: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(data, dict) or not isinstance(data.get("scopes"), dict):
            raise ValueError('github state file must hold {"scopes": {…}}')
        for key, entry in data["scopes"].items():
            if (
                not isinstance(key, str)
                or not isinstance(entry, dict)
                or not isinstance(entry.get("generation"), int)
                or isinstance(entry["generation"], bool)
                or entry["generation"] < 1
                or not isinstance(entry.get("files"), list)
                or not all(isinstance(f, str) and f for f in entry["files"])
                or not isinstance(entry.get("pr_opened"), bool)
            ):
                raise ValueError(f"github state entry {str(key)[:80]} is malformed")
        return {k: {"generation": v["generation"], "files": list(v["files"]),
                    "pr_opened": v["pr_opened"]} for k, v in data["scopes"].items()}

    def _ensure_dir(self) -> Path:
        parent = self.path.parent
        if parent.exists():
            if parent.stat().st_mode & 0o077:
                raise OSError(f"github state directory {parent} must be 0700, not wider")
        else:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            parent.chmod(0o700)  # makedirs mode is umask-masked; the dir must be 0700
        return parent

    @contextmanager
    def transaction(self):
        self._ensure_dir()
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.fstat(fd).st_mode & 0o077:
                raise OSError(f"github state lock file {self.lock_path} is wider than 0600")
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.scopes = self._read_disk()
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def view(self, key: str) -> dict[str, Any] | None:
        with self.transaction():
            entry = self.scopes.get(key)
            return dict(entry, files=list(entry["files"])) if entry else None

    def save(self) -> None:
        parent = self._ensure_dir()
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".github-state-")
        try:
            with os.fdopen(fd, "w") as handle:
                if os.fstat(handle.fileno()).st_mode & 0o077:
                    raise OSError(f"github state temp file {tmp} is wider than 0600")
                json.dump({"scopes": self.scopes}, handle, separators=(",", ":"))
                handle.flush()
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _normalize_github_path(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw or raw.startswith("/"):
        return None
    norm = posixpath.normpath(raw)
    if norm == "." or norm == ".." or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm


def _validated_tree_entry(entry: Any, treeish: str) -> dict[str, Any]:
    """One git trees API entry, checked before it may be trusted as evidence.
    A non-object, a missing path/type/mode/sha, an unknown type or a type and
    mode that disagree leave the whole directory unproven — and an unproven
    listing answers "no such path" for every name it omits, which is how an
    existing executable gets pushed over as a plain blob (PR #90 review P2)."""
    where = f"github tree {str(treeish)[:40]} entry"
    if not isinstance(entry, dict):
        raise ValueError(f"{where} is not an object")
    for field in ("path", "type", "mode", "sha"):
        value = entry.get(field)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{where} carries no valid {field}")
    if entry["mode"] not in GIT_ENTRY_MODES.get(entry["type"], frozenset()):
        raise ValueError(f"{where} {entry['path'][:60]} is type {entry['type'][:16]} "
                         f"in mode {entry['mode'][:16]}")
    return entry


class GithubApiReader:
    def __init__(self, api_base: str = "https://api.github.com",
                 token: str | None = None, timeout: float = 10.0):
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _get(self, path: str) -> Any:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(f"{self.api_base}{path}", headers=headers)
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read())

    def _repo_path(self, repo: str) -> str:
        """GitHub routes require separate owner and repository path
        segments; quoting the whole ``owner/repo`` value turns the separator
        into %2F and live GitHub answers 404 (PR #88 review). Each segment
        is quoted on its own and the slash stays."""
        owner, sep, name = repo.partition("/")
        if not sep or not owner or not name or "/" in name:
            raise ValueError(f"not a GitHub owner/repository pair: {str(repo)[:120]}")
        return (f"/repos/{urllib.parse.quote(owner, safe='')}"
                f"/{urllib.parse.quote(name, safe='')}")

    def default_branch(self, repo: str) -> str | None:
        meta = self._get(self._repo_path(repo))
        branch = meta.get("default_branch") if isinstance(meta, dict) else None
        return branch if isinstance(branch, str) and branch else None

    def branch_head(self, repo: str, ref: str) -> str | None:
        path = f"{self._repo_path(repo)}/git/ref/heads/{urllib.parse.quote(ref, safe='')}"
        try:
            payload = self._get(path)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise
        if not isinstance(payload, dict):
            raise ValueError("github ref response is not an object")
        sha = (payload.get("object") or {}).get("sha")
        return sha if isinstance(sha, str) and sha else None

    def compare(self, repo: str, base: str, head: str) -> dict[str, Any]:
        """GitHub's compare object for base...head: behind_by (commits head
        lacks from base), ahead_by (commits head carries over base) and
        files ([{filename, status, previous_filename?}])."""
        quoted = [urllib.parse.quote(x, safe="") for x in (base, head)]
        payload = self._get(
            f"{self._repo_path(repo)}/compare/{quoted[0]}...{quoted[1]}")
        if not isinstance(payload, dict):
            raise ValueError("github compare response is not an object")
        return payload

    def path_modes(self, repo: str, ref: str, paths: Any) -> dict[str, str | None]:
        """The Git tree-entry mode of each path at ``ref`` (``100644``,
        ``100755``, ``120000``, ``160000``, ``040000``), None for a path the
        repository does not hold — a file the push would create.

        Walks the trees API a directory at a time, reusing each fetched
        directory across the paths under it: the recursive fetch reports
        ``truncated`` on a large repository, and a truncated tree proves
        nothing about the entry it left out. Only a complete listing whose
        entries are all well-formed proves an absence, so a truncated tree or a
        malformed entry raises instead of reading as a missing file."""
        modes: dict[str, str | None] = {}
        trees: dict[str, list[dict[str, Any]]] = {}
        for path in sorted(set(paths)):
            segments = path.split("/")
            treeish, found = ref, None
            for depth, segment in enumerate(segments):
                entry = self._tree_child(repo, treeish, segment, trees)
                if entry is None:
                    break
                if depth + 1 == len(segments):
                    found = entry
                    break
                if entry["type"] != "tree":
                    break
                treeish = entry["sha"]
            modes[path] = None if found is None else found["mode"]
        return modes

    def _tree_child(self, repo: str, treeish: str, name: str,
                    trees: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
        if treeish not in trees:
            quoted = urllib.parse.quote(str(treeish), safe="")
            payload = self._get(f"{self._repo_path(repo)}/git/trees/{quoted}")
            if not isinstance(payload, dict):
                raise ValueError("github tree response is not an object")
            if payload.get("truncated"):
                raise ValueError(f"github tree {str(treeish)[:40]} is truncated")
            entries = payload.get("tree")
            if not isinstance(entries, list):
                raise ValueError("github tree response carries no tree entries")
            trees[treeish] = [_validated_tree_entry(entry, treeish) for entry in entries]
        for entry in trees[treeish]:
            if entry["path"] == name:
                return entry
        return None


class GithubDiffValidator:
    def __init__(self, reader: Any):
        self.reader = reader

    def verify_default_branch(self, repo: str, expected_base: str) -> str | None:
        """create_branch with from_branch omitted resolves to the LIVE
        default branch upstream (github-mcp-server), so it may pass only
        when that default equals the signed trusted base."""
        actual = self.reader.default_branch(repo)
        if actual != expected_base:
            return (f"the live default branch {str(actual)[:60]} is not the "
                    f"trusted base branch {expected_base}")
        return None

    def verify_push(self, repo: str, head: str, base: str, paths: Any) -> str | None:
        """Everything a push_files needs verified live, in one call: the target
        branch exists and is rooted at the trusted base — the pinned upstream
        auto-creates a missing branch FROM THE LIVE DEFAULT, which is exactly the
        untrusted-root case — and no pushed path is anything but a plain blob at
        the base or at that branch's own head. The base alone is not the
        destination: push_files builds its new tree from the CURRENT head, so a
        human chmod, another writer or a fix branch reused across attempts can
        hold an executable where the base holds a plain file, and the push resets
        it (PR #90 review P2)."""
        head_sha = self.reader.branch_head(repo, head)
        if head_sha is None:
            return (f"branch {head} does not exist in {repo}; only create_branch "
                    "from the trusted base may create it")
        comparison = self.reader.compare(repo, base, head)
        rooted = self._rooted_reason(comparison, repo, head, base)
        if rooted:
            return rooted
        for ref in (base, head_sha):
            reason = self.verify_push_modes(repo, ref, paths)
            if reason:
                return reason
        return None

    def verify_push_modes(self, repo: str, ref: str, paths: Any) -> str | None:
        for path, mode in sorted(self.reader.path_modes(repo, ref, paths).items()):
            if mode is not None and mode != GIT_BLOB_MODE:
                return (f"push_files would reset {path} from {mode} to "
                        f"{GIT_BLOB_MODE} at {str(ref)[:40]}")
        return None

    def verify_pull_request(
        self, repo: str, head: str, base: str, grant: dict[str, Any],
        generation: int, state: dict[str, Any] | None,
    ) -> str | None:
        if self.reader.branch_head(repo, head) is None:
            return f"branch {head} does not exist in {repo}"
        comparison = self.reader.compare(repo, base, head)
        rooted = self._rooted_reason(comparison, repo, head, base)
        if rooted:
            return rooted
        ahead = comparison.get("ahead_by")
        if not isinstance(ahead, int) or isinstance(ahead, bool) or ahead < 1:
            return f"branch {head} has no commits ahead of the trusted base {base}"
        approved = grant.get("approved_paths")
        if not (
            isinstance(approved, list) and approved
            and all(isinstance(p, str) and p for p in approved)
        ):
            return "the scope has no approved paths"
        approved_norm = {_normalize_github_path(p) for p in approved} - {None}
        files = comparison.get("files")
        if not isinstance(files, list) or not files:
            return "the actual changed-file set of the diff is unavailable"
        changed: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                return "the actual changed-file set of the diff is malformed"
            reason = self._check_diff_path(item.get("filename"), approved_norm, "touches")
            if reason:
                return reason
            changed.add(_normalize_github_path(item.get("filename")))
            if "previous_filename" in item:
                reason = self._check_diff_path(
                    item.get("previous_filename"), approved_norm, "rename source")
                if reason:
                    return reason
        if len(changed) > MAX_CUMULATIVE_PUSH_FILES:
            return (f"the PR diff carries {len(changed)} files, over the cap of "
                    f"{MAX_CUMULATIVE_PUSH_FILES}")
        if state is not None and state.get("generation") != generation:
            return (f"token generation {generation} does not match the scope's "
                    f"in-progress generation {state.get('generation')}")
        return None

    @staticmethod
    def _rooted_reason(comparison: Any, repo: str, head: str, base: str) -> str | None:
        if not isinstance(comparison, dict):
            return f"the comparison of {repo} {head} against {base} is unavailable"
        behind = comparison.get("behind_by")
        if not isinstance(behind, int) or isinstance(behind, bool) or behind != 0:
            return (f"branch {head} is not rooted at the trusted base {base} "
                    f"(behind_by {str(behind)[:20]})")
        return None

    @staticmethod
    def _check_diff_path(raw: Any, approved_norm: set[str], verb: str) -> str | None:
        norm = _normalize_github_path(raw)
        if norm is None:
            return f"the PR diff {verb} the unsafe path {str(raw)[:60]}"
        if norm not in approved_norm:
            return f"the PR diff {verb} {norm}, outside the approved files"
        return None


class ScopeChecker:
    def __init__(
        self, jwks_file: str | Path, issuer: str, audience: str, rules: dict[str, dict[str, str]],
        state_file: str | Path | None = None,
        github_state_file: str | Path | None = None,
        github_validator: GithubDiffValidator | None = None,
        require_binding: bool = False,
    ):
        data = json.loads(Path(jwks_file).read_bytes())
        entries = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError("JWKS file has no keys list")
        self.keys = [(entry.get("kid"), jwt.PyJWK(entry)) for entry in entries if isinstance(entry, dict)]
        if not self.keys:
            raise ValueError("JWKS file has no usable keys")
        if any(
            key.algorithm_name != "ES256"
            or not isinstance(key.key, ec.EllipticCurvePublicKey)
            or not isinstance(key.key.curve, ec.SECP256R1)
            for _, key in self.keys
        ):
            raise ValueError("scope JWKS requires ES256 public keys on P-256")
        self.issuer = issuer
        self.audience = audience
        self.rules = rules
        self.require_binding = require_binding
        self._github_state = GithubState(github_state_file) if github_state_file is not None else None
        self.github_validator = github_validator
        self._state_file = Path(state_file) if state_file is not None else None
        if self._state_file is None:
            log.warning(
                "no --state-file: a used write token is single-use only until "
                "this sidecar restarts, then reusable until it expires"
            )
        self._used: set[str] = set()
        self._lock = threading.Lock()
        if self._state_file is not None and self._state_file.exists():
            if self._state_file.stat().st_mode & 0o077:
                raise ValueError(f"state file {self._state_file} must be 0600, not wider")

    def _claim(self, jti: str) -> bool:
        if self._state_file is None:
            if jti in self._used:
                return False
            self._used.add(jti)
            return True
        # flock, then reread: other sidecars may share this file.
        fd = os.open(self._state_file, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a+") as handle:
            if os.fstat(fd).st_mode & 0o077:
                raise OSError(f"state file {self._state_file} is wider than 0600")
            fcntl.flock(fd, fcntl.LOCK_EX)
            handle.seek(0)
            if any(line.strip() == jti for line in handle):
                return False
            handle.write(jti + "\n")
            return True

    def _verify(self, token: str | None) -> tuple[dict[str, Any] | None, str | None]:
        if not token:
            return None, "missing x-scope-token header"
        try:
            claims = jwt.decode(
                token, self._key(token), algorithms=["ES256"],
                audience=self.audience, issuer=self.issuer, leeway=0,
                options={"require": REQUIRED_CLAIMS},
            )
        except Exception as error:
            return None, f"token refused: {type(error).__name__}"
        return claims, None

    def _verify_binding(
        self, claims: dict[str, Any], spiffe_id: str | None, client_cert_b64: str | None,
        require_binding: bool = False,
    ) -> str | None:
        required = require_binding or self.require_binding
        if "cnf" not in claims:
            if required:
                return "token binding refused: route requires a certificate-bound token (no cnf claim)"
            return None
        cnf = claims["cnf"]
        if not isinstance(cnf, dict) or set(cnf) != {"x5t#S256"}:
            return "token binding refused: malformed cnf claim"
        expected = cnf["x5t#S256"]
        # RFC 8705 x5t#S256 is base64url(SHA-256), always 43 ASCII chars.
        if (
            not isinstance(expected, str) or len(expected) != 43
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", expected)
        ):
            return "token binding refused: malformed cnf claim"

        if not spiffe_id or not valid_spiffe_id(spiffe_id):
            return f"token is agent-bound: missing or malformed {SPIFFE_HEADER} header"
        if not client_cert_b64:
            return f"token is agent-bound: missing {CLIENT_CERT_HEADER} header (no client certificate)"
        try:
            pem = base64.b64decode(client_cert_b64, validate=True)
            cert = parse_agent_cert(pem)
        except Exception:
            return f"token binding refused: {CLIENT_CERT_HEADER} is not one base64 PEM certificate"
        try:
            forwarded_spiffe = cert_spiffe_id(cert)
        except ValueError:
            return (
                f"token binding refused: {CLIENT_CERT_HEADER} carries no valid SPIFFE URI SAN"
            )
        if forwarded_spiffe != spiffe_id:
            return (
                f"token binding refused: {CLIENT_CERT_HEADER} does not carry the "
                f"forwarded SPIFFE ID"
            )
        if not hmac.compare_digest(cert_thumbprint_s256(cert), expected):
            return "token binding refused: client certificate does not match the token's cnf thumbprint"
        return None

    def decide(
        self, token: str | None, body: bytes | None,
        spiffe_id: str | None = None, client_cert_b64: str | None = None,
        require_binding: bool = False,
    ) -> tuple[bool, str, str, str]:
        allow, reason, jti, tool, _ = self._decide_post(
            token, body, spiffe_id, client_cert_b64, require_binding)
        return allow, reason, jti, tool

    def _decide_post(
        self, token: str | None, body: bytes | None,
        spiffe_id: str | None = None, client_cert_b64: str | None = None,
        require_binding: bool = False,
    ) -> tuple[bool, str, str, str, Any]:
        claims, error = self._verify(token)
        if claims is None:
            return False, error, "-", "-", _NO_ID
        jti = str(claims["jti"])
        binding_error = self._verify_binding(claims, spiffe_id, client_cert_b64, require_binding)
        if binding_error is not None:
            return False, binding_error, jti, "-", _NO_ID
        triples, namespaces = self._scope(claims)
        if triples is None:
            return False, "malformed resources claim", jti, "-", _NO_ID
        if body is None:
            return False, "missing, truncated or oversized body", jti, "-", _NO_ID
        try:
            rpc = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return False, "body is not JSON", jti, "-", _NO_ID
        if not isinstance(rpc, dict):
            return False, "body is not one JSON-RPC object", jti, "-", _NO_ID
        method = rpc.get("method")
        if isinstance(method, str) and (method in SAFE_METHODS or method.startswith("notifications/")):
            return True, "not a tool call", jti, "-", _NO_ID
        if method != "tools/call":
            return False, f"method {str(method)[:80]} not allowed", jti, "-", _NO_ID
        rpc_id = _valid_rpc_id(rpc)
        params = rpc.get("params")
        params = params if isinstance(params, dict) else {}
        tool = params.get("name")
        if not isinstance(tool, str) or tool not in self.rules:
            return False, f"tool {str(tool)[:80]} is not in the rules", jti, str(tool)[:80], rpc_id
        rule = self.rules[tool]
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return False, "arguments is not an object", jti, tool, rpc_id
        if "github" in rule:
            allow, reason = self._decide_github(claims, rule["github"], args)
            return allow, reason, jti, tool, rpc_id
        if "action" in rule:
            allow, reason, jti, tool = self._decide_write(claims, rule, args, jti, tool)
            return allow, reason, jti, tool, rpc_id
        kind = rule["kind"] if "kind" in rule else args.get(rule["kind_arg"])
        namespace = args.get(rule["namespace_arg"])
        if not (isinstance(kind, str) and kind and isinstance(namespace, str) and namespace):
            return False, "arguments do not name a kind and namespace", jti, tool, rpc_id
        if "name_arg" not in rule:
            if namespace in namespaces:
                return True, f"namespace-wide read: {namespace} has scoped resources", jti, tool, rpc_id
            return False, f"namespace-wide read: no scoped resource in {namespace}", jti, tool, rpc_id
        name = args.get(rule["name_arg"])
        if not (isinstance(name, str) and name):
            return False, "arguments do not name a resource", jti, tool, rpc_id
        if (kind, namespace, name) in triples:
            return True, f"{kind} {namespace}/{name} in scope", jti, tool, rpc_id
        return False, f"{kind} {namespace}/{name} not in scope", jti, tool, rpc_id

    def decide_protocol(
        self, token: str | None, http_method: str, body_present: bool,
        spiffe_id: str | None = None, client_cert_b64: str | None = None,
        require_binding: bool = False,
    ) -> tuple[bool, str, str, str]:
        claims, error = self._verify(token)
        if claims is None:
            return False, error, "-", "-"
        jti = str(claims["jti"])
        binding_error = self._verify_binding(claims, spiffe_id, client_cert_b64, require_binding)
        if binding_error is not None:
            return False, binding_error, jti, "-"
        triples, _ = self._scope(claims)
        if triples is None:
            return False, "malformed resources claim", jti, "-"
        if http_method not in ("GET", "DELETE"):
            return False, f"HTTP method {str(http_method)[:80]} not allowed", jti, "-"
        if body_present:
            return False, f"{http_method} with a body", jti, "-"
        return True, "protocol stream" if http_method == "GET" else "session end", jti, "-"

    def _decide_write(
        self, claims: dict[str, Any], rule: dict[str, str], args: dict[str, Any], jti: str, tool: str
    ) -> tuple[bool, str, str, str]:
        namespace = args.get(rule["namespace_arg"])
        name = args.get(rule["name_arg"])
        if not (isinstance(namespace, str) and namespace and isinstance(name, str) and name):
            return False, "write: arguments do not name a namespace and name", jti, tool
        pod = f"{namespace}/{name}"
        action = rule["action"]
        matched = [
            entry for entry in claims["actions"]
            if isinstance(entry, dict)
            and entry.get("kind") == rule["target_kind"]
            and entry.get("namespace") == namespace
            and isinstance(entry.get("actions"), list)
            and action in entry["actions"]
        ]
        entry = next(
            (e for e in matched if isinstance(e.get("pods"), list) and pod in e["pods"]), None
        )
        if entry is None:
            if matched:
                return False, f"write {action}: pod {pod} is not in the approved pods", jti, tool
            return (
                False,
                f"write {action}: no approved {action} on {rule['target_kind']} "
                f"in namespace {namespace} for pod {pod}",
                jti, tool,
            )
        with self._lock:
            try:
                claimed = self._claim(jti)
            except OSError as error:
                return (
                    False,
                    f"write {action}: single-use record failed for pod {pod} ({type(error).__name__})",
                    jti, tool,
                )
            if not claimed:
                return False, f"write {action}: token already used for a write, pod {pod}", jti, tool
        return (
            True,
            f"write {action}: delete pod {pod} via {rule['target_kind']} "
            f"{namespace}/{entry.get('name')} (single use)",
            jti, tool,
        )

    def _decide_github(
        self, claims: dict[str, Any], verb: str, args: dict[str, Any]
    ) -> tuple[bool, str]:
        """The GitHub rules table (docs/design/credential-brokering.md)."""
        grant, error = self._github_grant(claims)
        if grant is None:
            return False, error
        owner, repo = args.get("owner"), args.get("repo")
        if not (isinstance(owner, str) and owner and isinstance(repo, str) and repo):
            return False, "github: arguments do not name an owner and repo"
        if f"{owner}/{repo}" != grant["repo"]:
            return False, (
                f"github: {owner}/{repo} is not the scope's approved repository {grant['repo']}"
            )
        if verb == "read":
            return True, f"github read in approved repository {grant['repo']}"
        generation = claims.get("generation")
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
            return False, "github write: token has no positive integer generation claim"
        scope_id, run_id = claims.get("scope_id"), claims.get("run_id")
        if not (isinstance(scope_id, str) and scope_id and isinstance(run_id, str) and run_id):
            return False, "github write: token has no scope_id and run_id"
        branch = f"{GITHUB_BRANCH_PREFIX}{scope_id}"
        base = grant.get("base_branch")
        if not (isinstance(base, str) and base):
            # github-mcp-server falls back to the live default branch without one.
            return False, f"github {verb}: the scope has no trusted base_branch"

        if verb == "create_branch":
            if args.get("branch") != branch:
                return False, f"github create_branch: branch {str(args.get('branch'))[:80]} is not {branch}"
            from_branch = args.get("from_branch")
            if from_branch in (None, ""):
                if self.github_validator is None:
                    return False, (
                        "github create_branch: no repository-read client is wired to verify "
                        "the default branch (fail closed)"
                    )
                try:
                    reason = self.github_validator.verify_default_branch(grant["repo"], base)
                except Exception as error:
                    return False, (
                        "github create_branch: live default-branch check failed "
                        f"({type(error).__name__})"
                    )
                if reason is not None:
                    return False, f"github create_branch: {reason}"
            elif from_branch != base:
                return False, (
                    f"github create_branch: from_branch {str(from_branch)[:80]} is not the "
                    f"trusted base branch {base}"
                )
            allow, state_error, _ = self._github_gate(
                "create_branch", run_id, scope_id, generation
            )
            if not allow:
                return False, state_error
            return True, f"github create_branch: {branch} in {grant['repo']}"

        if verb == "push_files":
            if args.get("branch") != branch:
                return False, f"github push_files: branch {str(args.get('branch'))[:80]} is not {branch}"
            if self.github_validator is None:
                return False, (
                    "github push_files: no repository-read client is wired to verify the "
                    "target branch (fail closed)"
                )
            approved = grant.get("approved_paths")
            if not (
                isinstance(approved, list) and approved
                and all(isinstance(p, str) and p for p in approved)
            ):
                return False, "github push_files: the scope has no approved paths"
            approved_norm = {_normalize_github_path(p) for p in approved} - {None}
            files = args.get("files")
            if not isinstance(files, list) or not files:
                return False, "github push_files: files must be a non-empty list"
            paths: set[str] = set()
            for item in files:
                raw = item.get("path") if isinstance(item, dict) else None
                norm = _normalize_github_path(raw)
                if norm is None:
                    return False, f"github push_files: path {str(raw)[:80]} escapes the repository"
                if norm == ".github" or norm.startswith(".github/"):
                    return False, f"github push_files: path {norm} is under .github/"
                if norm not in approved_norm:
                    return False, f"github push_files: path {norm} is not an approved file"
                if raw != norm:
                    return False, f"github push_files: path {str(raw)[:80]} is not canonical; send {norm}"
                paths.add(norm)
            if len(paths) > MAX_CUMULATIVE_PUSH_FILES:
                return False, (
                    f"github push_files: {len(paths)} files in one push exceeds the "
                    f"cap of {MAX_CUMULATIVE_PUSH_FILES}"
                )
            over_cap = self._push_cap_preflight(run_id, scope_id, paths)
            if over_cap is not None:
                return False, over_cap
            try:
                reason = self.github_validator.verify_push(grant["repo"], branch, base, paths)
            except Exception as error:
                return False, (
                    "github push_files: live branch and file-mode verification failed "
                    f"({type(error).__name__})"
                )
            if reason is not None:
                return False, f"github push_files: {reason}"
            allow, state_error, entry = self._github_gate(
                "push_files", run_id, scope_id, generation, add_files=paths
            )
            if not allow:
                return False, state_error
            return True, (
                f"github push_files: {len(paths)} file(s) on {branch} in {grant['repo']} "
                f"({len(entry['files'])} unique across the scope, "
                f"cap {MAX_CUMULATIVE_PUSH_FILES})"
            )

        if verb == "create_pull_request":
            if args.get("head") != branch:
                return False, f"github create_pull_request: head {str(args.get('head'))[:80]} is not {branch}"
            if args.get("base") != base:
                return False, (
                    f"github create_pull_request: base {str(args.get('base'))[:80]} is not "
                    f"the trusted base branch {base}"
                )
            if self.github_validator is None:
                return False, (
                    "github create_pull_request: live diff and ancestry verification is not "
                    "wired (fail closed)"
                )
            try:
                state = self._github_state_view(run_id, scope_id)
            except (OSError, ValueError) as error:
                return False, f"github create_pull_request: state read failed ({type(error).__name__})"
            try:
                reason = self.github_validator.verify_pull_request(
                    grant["repo"], branch, base, grant, generation, state
                )
            except Exception as error:
                return False, (
                    f"github create_pull_request: live diff verification failed "
                    f"({type(error).__name__})"
                )
            if reason is not None:
                return False, f"github create_pull_request: {reason}"
            allow, state_error, _ = self._github_gate(
                "create_pull_request", run_id, scope_id, generation, open_pr=True
            )
            if not allow:
                return False, state_error
            return True, f"github create_pull_request: {branch} -> {base} in {grant['repo']} (one PR)"

        return False, f"github: unknown verb {verb}"

    @staticmethod
    def _github_grant(claims: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        grants: dict[str, dict[str, Any]] = {}
        for entry in claims["actions"]:
            if not isinstance(entry, dict) or entry.get("kind") not in GITHUB_KINDS:
                continue
            actions = entry.get("actions")
            if not (isinstance(actions, list) and "revert_pr" in actions):
                continue
            repo = entry.get("repo")
            if isinstance(repo, str) and repo:
                grants[repo] = entry
        if not grants:
            return None, (
                "github: the scope approves no repository "
                "(no revert_pr action entry with a nonempty repo)"
            )
        if len(grants) > 1:
            return None, f"github: the scope approves {len(grants)} repositories; exactly one is required"
        return next(iter(grants.values())), None

    def _github_state_view(
        self, run_id: str, scope_id: str
    ) -> dict[str, Any] | None:
        if self._github_state is None:
            return None
        with self._lock:
            return self._github_state.view(f"{run_id}/{scope_id}")

    def _push_cap_preflight(
        self, run_id: str, scope_id: str, paths: set[str]
    ) -> str | None:
        try:
            state = self._github_state_view(run_id, scope_id)
        except (OSError, ValueError):
            return None
        if state is None:
            return None
        total = set(state["files"]) | paths
        if len(total) > MAX_CUMULATIVE_PUSH_FILES:
            return (
                f"github push_files: {len(total)} unique files across the scope's pushes "
                f"exceeds the cap of {MAX_CUMULATIVE_PUSH_FILES}"
            )
        return None

    def _github_gate(
        self, tool: str, run_id: str, scope_id: str, generation: int,
        add_files: set[str] | None = None, open_pr: bool = False,
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        if self._github_state is None:
            return False, f"github {tool}: no --github-state-file is configured (fail closed)", None
        key = f"{run_id}/{scope_id}"
        try:
            with self._lock, self._github_state.transaction():
                prior = self._github_state.scopes.get(key)
                entry = (
                    dict(prior, files=list(prior["files"])) if prior
                    else {"generation": generation, "files": [], "pr_opened": False}
                )
                if entry["generation"] != generation:
                    return False, (
                        f"github {tool}: token generation {generation} does not match the scope's "
                        f"in-progress generation {entry['generation']}"
                    ), None
                if open_pr or add_files is not None:
                    if entry["pr_opened"]:
                        return False, f"github {tool}: a pull request is already open for this scope", None
                if add_files is not None:
                    total = set(entry["files"]) | add_files
                    if len(total) > MAX_CUMULATIVE_PUSH_FILES:
                        return False, (
                            f"github {tool}: {len(total)} unique files across the scope's pushes "
                            f"exceeds the cap of {MAX_CUMULATIVE_PUSH_FILES}"
                        ), None
                    entry["files"] = sorted(total)
                if open_pr:
                    entry["pr_opened"] = True
                self._github_state.scopes[key] = entry
                try:
                    self._github_state.save()
                except (OSError, ValueError) as error:
                    if prior is None:
                        self._github_state.scopes.pop(key, None)
                    else:
                        self._github_state.scopes[key] = prior
                    return False, f"github {tool}: state record failed ({type(error).__name__})", None
        except (OSError, ValueError) as error:
            return False, f"github {tool}: state transaction failed ({type(error).__name__})", None
        return True, None, entry

    def _key(self, token: str) -> jwt.PyJWK:
        """The one JWKS key for the token's kid; anything ambiguous is a
        refusal (PyJWT decodes with a single PyJWK, not a set)."""
        kid = jwt.get_unverified_header(token).get("kid")
        candidates = [k for key_kid, k in self.keys if key_kid == kid] if kid is not None else [k for _, k in self.keys]
        if len(candidates) != 1:
            raise jwt.InvalidTokenError("no unique JWKS key for the token")
        return candidates[0]

    @staticmethod
    def _scope(claims: dict[str, Any]) -> tuple[set | None, set]:
        resources = claims.get("resources")
        if not isinstance(resources, list) or not isinstance(claims.get("actions"), list):
            return None, set()
        triples: set[tuple[str, str, str]] = set()
        namespaces: set[str] = set()
        for resource in resources:
            if not isinstance(resource, dict):
                return None, set()
            kind, name = resource.get("kind"), resource.get("name")
            namespace = resource.get("namespace")
            if not (isinstance(kind, str) and isinstance(name, str)):
                return None, set()
            if isinstance(namespace, str) and namespace:
                triples.add((kind, namespace, name))
                namespaces.add(namespace)
        return triples, namespaces


def make_server(checker: ScopeChecker, host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def __getattr__(self, name: str) -> Any:
            # Every HTTP method is decided and logged here; none may fall
            # through to BaseHTTPRequestHandler's unlogged 501 default.
            if name.startswith("do_"):
                return lambda: self._handle(name[3:])
            raise AttributeError(name)

        def _body(self) -> tuple[bytes | None, bool]:
            length = self.headers.get("Content-Length")
            if length is None:
                return None, False
            try:
                size = int(length)
            except ValueError:
                return None, True
            if size == 0:
                return b"", False
            if not 0 < size <= MAX_BODY:
                return None, True
            data = self.rfile.read(size)
            return (data, True) if len(data) == size else (None, True)

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _handle(self, http_method: str) -> None:
            body, present = self._body()
            token = self.headers.get("x-scope-token")
            spiffe_values = self.headers.get_all(SPIFFE_HEADER)
            cert_values = self.headers.get_all(CLIENT_CERT_HEADER)
            spiffe_id = spiffe_values[0] if spiffe_values and len(spiffe_values) == 1 else None
            client_cert_b64 = cert_values[0] if cert_values and len(cert_values) == 1 else None
            metadata_mode = self.headers.get_all(MODE_HEADER) == [METADATA_MODE]
            require_binding = self.headers.get_all(REQUIRE_BINDING_HEADER) == ["true"]
            rpc_id: Any = _NO_ID
            if http_method == "POST":
                allow, reason, jti, tool, rpc_id = checker._decide_post(
                    token, body, spiffe_id, client_cert_b64, require_binding)
            else:
                # Transfer-Encoding (chunked) is a body even without a
                # Content-Length; the handler never parses chunks, so any
                # such header on GET/DELETE must deny, not pass as no body.
                if self.headers.get("Transfer-Encoding") is not None:
                    present = True
                allow, reason, jti, tool = checker.decide_protocol(
                    token, http_method, present, spiffe_id, client_cert_b64, require_binding)
            level = logging.DEBUG if allow and reason in QUIET_ALLOW_REASONS else logging.INFO
            log.log(level, "%s jti=%s tool=%s reason=%s", "allow" if allow else "deny", jti, tool, reason)
            if metadata_mode:
                if allow:
                    self._send_json(200, {"allow": True, "denyBody": ""})
                    return
                if rpc_id is not _NO_ID:
                    self._send_json(200, {"allow": False, "denyBody": _build_deny_body(rpc_id, reason)})
                    return
            self.send_response(200 if allow else 403)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return ThreadingHTTPServer((host, port), Handler)


def run_scope_check(
    jwks_file: str | Path, issuer: str, audience: str, rules_file: str | Path,
    host: str = "127.0.0.1", port: int = 8080, state_file: str | Path | None = None,
    github_state_file: str | Path | None = None,
    github_api_base: str = "https://api.github.com",
    github_read_token: str | None = None, log_level: str = "INFO",
    require_binding: bool = False,
) -> int:
    validator = GithubDiffValidator(
        GithubApiReader(github_api_base, github_read_token)
    )
    checker = ScopeChecker(
        jwks_file, issuer, audience, load_rules(rules_file), state_file=state_file,
        github_state_file=github_state_file, github_validator=validator,
        require_binding=require_binding,
    )
    server = make_server(checker, host, port)
    logging.basicConfig(level=log_level, format="%(asctime)s %(name)s %(message)s")
    log.info("scope-check listening on %s:%s", host, server.server_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0