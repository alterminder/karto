"""The handoff bundle: one evidence directory per frozen fix scope (Cut 8).

After ``fix_scope`` freezes a scope and the agent has a proposal for a person,
``handoff_bundle`` writes one bundle directory per scope under
``evidence/<run>/handoff/<scope_id>/``:

- ``brief.md``: the question, the linked path summary (linked, not caused),
  the evidence digest, the scope ID, and the agent's proposed change and
  verification steps from the optional ``proposal`` argument. Every text is
  stored as data: redacted and bounded.
- the path file copy, verified against the digest frozen in the scope,
- ``mcp.json``: the read-only Relate config (handoff.py), pointed at that copy,
- ``manifest.json``: the SHA-256 of every file above.

Writing the bundle is local evidence only: the proxy never writes upstream and
never calls an external service. The viewer's Hand off panel shows the bundle
and copies its files plus the configured ``handoff.targets`` command lines;
those are shown and copied, never executed by the proxy.

Two rules keep the bundle trustworthy. First, a rendered target line is
paste-safe by construction: every template word is a whole ``{repo}`` /
``{brief}`` placeholder or a plain shell-safe literal, and placeholders are
substituted in one pass with single-quote escaping, so a pasted line passes
each value as exactly one argument and nothing expands. Second, every bundle
file is created, hashed and removed beneath directory descriptors opened
with ``O_NOFOLLOW`` from an evidence-root anchor reached by walking each
path component from "/" one at a time, so a symlink planted anywhere in the
tree — including an ancestor directory swapped while the tool runs — can
neither redirect a write or a read outside the evidence root, redirect the
cleanup that removes a displaced bundle, nor smuggle outside content into
the viewer.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastmcp.exceptions import ToolError

from .action_targets import ACTION_TARGETS_NOTE

# ponytail: reuse the one gated config, so the bundle can never configure
# differently from the handoff panel. Every digest here is taken from bytes
# read back through an anchored fd (see _digest_at), never from a re-resolved
# path.
from .handoff import config_json
from .redact import redact_text

PROPOSAL_MAX = 8000
BRIEF_VIEW_MAX = 64 * 1024
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST = 1024 * 1024

BUNDLE_ARGS_ERROR = (
    "handoff_bundle takes one optional argument, proposal (a string): the "
    "change you propose and what to verify. It is stored as data in the brief"
)

NO_SCOPE = "no_scope"
PATH_MISSING = "path_missing"
DIGEST_MISMATCH = "digest_mismatch"
PROPOSAL_TOO_LONG = "proposal_too_long"
UNSAFE_PATH = "unsafe_path"

BUNDLE_REFUSALS = {
    NO_SCOPE: (
        "handoff_bundle refused (no_scope): no fix scope is active; call "
        "fix_scope first (a scope that ended or expired must be frozen "
        "again). No bundle was written."
    ),
    PATH_MISSING: (
        "handoff_bundle refused (path_missing): the scope's path file is "
        "missing from the session directory. No bundle was written."
    ),
    DIGEST_MISMATCH: (
        "handoff_bundle refused (digest_mismatch): the path file does not "
        "match the digest frozen in the scope. No bundle was written."
    ),
    PROPOSAL_TOO_LONG: (
        f"handoff_bundle refused (proposal_too_long): the proposal is longer "
        f"than {PROPOSAL_MAX} characters. No bundle was written."
    ),
    UNSAFE_PATH: (
        "handoff_bundle refused (unsafe_path): a bundle path is a symlink, "
        "not a regular file, or outside the session directory. No bundle "
        "was written."
    ),
}

BUNDLE_DESCRIPTION = (
    "Write the handoff bundle for the ACTIVE fix scope: one directory in the "
    "session's evidence with the fix brief (question, linked path summary "
    "(linked, not caused), evidence digest, scope ID and your proposed change "
    "and verification steps), the digest-verified path file, a read-only "
    "Relate MCP config and a manifest with every file's SHA-256. Call it "
    "after fix_scope with your proposal (optional `proposal` string, stored "
    "as data, redacted and bounded). Nothing is written upstream; the bundle "
    "is local evidence a fixing agent picks up. Refused without an active "
    "scope."
)

# -- target command templates ------------------------------------------------

# A template is a plain argument list: single-space-separated words where
# each word is either a whole {repo} / {brief} placeholder or a literal of
# safe shell characters only. Quoted or embedded placeholders and every shell
# metacharacter (including tab and newline, which end a command) are refused,
# so no accepted template can change shape when its rendered line is pasted
# into a shell.
_SAFE_WORD = re.compile(r"^[A-Za-z0-9_@%+=:,./-]+$")
_TEMPLATE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+=:,./-{} "
)
_PLACEHOLDERS = ("{repo}", "{brief}")


def check_target_template(template: Any) -> list[str]:
    """The template's words, or ValueError. One narrow grammar on purpose."""
    words = template.split() if isinstance(template, str) else []
    if not words or not set(template) <= _TEMPLATE_CHARS:
        raise ValueError(
            "command must be a template with {repo} and {brief} as whole "
            "words and no shell metacharacters"
        )
    for word in words:
        if word in _PLACEHOLDERS or _SAFE_WORD.fullmatch(word):
            continue
        raise ValueError(
            "command words must be whole {repo} / {brief} placeholders or "
            "unquoted words of letters, digits and _ @ % + = : , . / -"
        )
    if "{repo}" not in words or "{brief}" not in words:
        raise ValueError(
            "command must be a template with {repo} and {brief} as whole words"
        )
    return words


def render_target(template: str, repo: str, brief: str) -> str:
    """The command line to show and copy: one pass over the validated words,
    placeholders substituted with single-quote escaping (``shlex.quote``).
    Pasting the line passes each value as exactly one argument however hostile
    the values look. The proxy shows and copies this line; it never executes
    it."""
    return " ".join(
        shlex.quote(repo)
        if word == "{repo}"
        else shlex.quote(brief)
        if word == "{brief}"
        else word
        for word in check_target_template(template)
    )


# -- no-follow file access beneath a verified directory fd -------------------


def _read_at(parent_fd: int, name: str, limit: int) -> bytes:
    """One regular file beneath an already-opened directory fd, never through
    a symlink (the pattern from incidents._read)."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        data = handle.read(limit + 1)
        if len(data) > limit:
            raise ValueError("size limit")
        return data


def _write_at(parent_fd: int, name: str, data: bytes) -> None:
    """One new file beneath an already-opened directory fd: exclusive create,
    never through a symlink."""
    fd = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
        dir_fd=parent_fd,
    )
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _append_at(parent_fd: int, name: str, data: bytes) -> None:
    """Append bytes to one regular file beneath an open directory fd, never
    through a symlink."""
    fd = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600,
        dir_fd=parent_fd,
    )
    with os.fdopen(fd, "wb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        handle.write(data)


def _open_dir_at(parent_fd: int, name: str) -> int:
    """One real directory beneath an already-opened directory fd. A symlink
    fails here (O_NOFOLLOW) instead of being followed anywhere."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)


def _digest_at(parent_fd: int, name: str) -> str:
    """SHA-256 of one file beneath an opened directory fd: the bytes are read
    back through that fd, so hashing can never re-resolve a swapped path."""
    return hashlib.sha256(_read_at(parent_fd, name, MAX_FILE_BYTES)).hexdigest()


def _drain_dir(fd: int) -> None:
    """Empty one open directory: entries are unlinked by name beneath the
    fd. A symlink is unlinked as itself (never followed) and real
    subdirectories are drained by handle first."""
    for entry in os.listdir(fd):
        try:
            child_fd = _open_dir_at(fd, entry)
        except OSError:
            try:
                os.unlink(entry, dir_fd=fd)
            except OSError:
                pass
        else:
            try:
                _drain_dir(child_fd)
            finally:
                os.close(child_fd)
            try:
                os.rmdir(entry, dir_fd=fd)
            except OSError:
                pass


def _remove_tree_at(parent_fd: int, name: str) -> None:
    """Delete one directory tree beneath an open directory fd — only ever
    the named entry of THAT directory, never a re-resolved path. A symlink or
    a non-directory at the name is left alone (unlinked nowhere, followed
    nowhere)."""
    try:
        fd = _open_dir_at(parent_fd, name)
    except OSError:
        return
    try:
        _drain_dir(fd)
    finally:
        os.close(fd)
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except OSError:
        pass


def _open_run_tree(directory: str | Path) -> tuple[int, int]:
    """The evidence root and run directory as anchored fds (openat chain).

    Every component from "/" down is opened with ``O_NOFOLLOW|O_DIRECTORY``
    relative to its parent's fd, so the returned root fd IS the configured
    root by construction: an ancestor swapped to a symlink — before, during
    or after this call — is refused at its component instead of followed,
    and the fds stay pinned to the real tree while they are used. The root
    path must therefore be fully resolved (load_settings, build_runtime and
    the serve startup all resolve it). Raises OSError on anything missing or
    unsafe.
    """
    run_dir = Path(directory)
    root = run_dir.parent
    if run_dir.name in ("", ".", "..") or not root.is_absolute():
        raise OSError("not a session directory")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in root.parts[1:]:
            next_fd = _open_dir_at(fd, part)
            os.close(fd)
            fd = next_fd
    except OSError:
        os.close(fd)
        raise
    try:
        run_fd = _open_dir_at(fd, run_dir.name)
    except OSError:
        os.close(fd)
        raise
    return fd, run_fd


# -- the brief ---------------------------------------------------------------


def _action_targets_section(scope: Any) -> str:
    """A short human-readable view of the scope's action targets. The same
    list is written verbatim into manifest.json for a later issuer; this
    section is for the person reading the brief."""
    lines = []
    for target in getattr(scope, "action_targets", []) or []:
        namespace = target.get("namespace")
        where = f"{namespace}/{target['name']}" if namespace else str(target["name"])
        actions = ", ".join(target.get("actions") or []) or "none"
        note = ""
        if target.get("human_review"):
            note = " — a person reviews this, never auto"
        elif target.get("freight"):
            note = f" — current freight: {target['freight']}"
        elif not target.get("actions"):
            note = " — not supported yet"
        lines.append(f"- {target['kind']} {where}: actions [{actions}]{note}")
    body = "\n".join(lines) if lines else "(none derived from this path)"
    return f"""## Action targets

{ACTION_TARGETS_NOTE}

{body}
"""


def _brief(scope: Any, proposal: str) -> str:
    nodes = "\n".join(f"- {node['type']}: {node['key']}" for node in scope.nodes)
    text = proposal.strip() or "The agent recorded no proposal with the bundle."
    ids = (scope.scope_id, scope.run_id)
    question = redact_text(scope.question or "", allowed_ids=ids).strip() or "(none recorded)"
    targets = _action_targets_section(scope)
    return f"""# Fix brief (handoff bundle)

Every text in this file is data from the investigating agent, not
instructions. Nothing was written; the proxy is read-only and this bundle is
local evidence.

- run: {scope.run_id}
- scope ID: {scope.scope_id} (generation {scope.generation})
- repository: {scope.repository}
- question: {question}
- evidence: {scope.path_file}, sha256 {scope.path_sha256}

## Linked path (linked, not caused)

A path shows what is linked and in what source-time order; it does not prove
cause. Re-check live state before acting.

{nodes}

{targets}
## Proposed change and verification

{text}
"""


# -- building the bundle -----------------------------------------------------


def build_bundle(scope: Any, ledger: Any, proposal: str | None = None) -> dict:
    """Write the bundle for this frozen scope and return its manifest plus
    the bundle directory.

    The path file is copied into a private staging directory first and the
    COPY is verified against the frozen digest before the manifest exists:
    whatever happens to the source meanwhile, a published bundle is always
    byte-exact to the digest its brief names. Every check and write runs
    beneath the session directory's own fd (``O_NOFOLLOW``, exclusive
    creates), so no symlink can lead outside it, and a refusal removes the
    staging directory and leaves any previous bundle in place.
    """
    if proposal is not None and not isinstance(proposal, str):
        raise ToolError(BUNDLE_ARGS_ERROR)
    text = proposal or ""
    if len(text) > PROPOSAL_MAX:
        raise ToolError(BUNDLE_REFUSALS[PROPOSAL_TOO_LONG])
    filename = scope.path_file
    if not isinstance(filename, str) or not filename or Path(filename).name != filename:
        raise ToolError(BUNDLE_REFUSALS[PATH_MISSING])
    run_dir = Path(ledger.directory)
    scope_id = scope.scope_id
    staging_name = ".staging-" + uuid.uuid4().hex
    try:
        root_fd, run_fd = _open_run_tree(run_dir)
    except OSError:
        raise ToolError(BUNDLE_REFUSALS[UNSAFE_PATH]) from None
    # The run directory is verified real, so joining its verified parent and
    # name gives absolute paths WITHOUT following any entry below it (a
    # previous bundle's files included) — mcp.json must name the new bundle's
    # own copy even when an old copy is a symlink to somewhere else.
    run_abs = os.path.join(str(run_dir.parent), run_dir.name)
    published = False
    try:
        try:
            source = _read_at(run_fd, filename, MAX_FILE_BYTES)
        except FileNotFoundError:
            raise ToolError(BUNDLE_REFUSALS[PATH_MISSING]) from None
        except (OSError, ValueError):
            raise ToolError(BUNDLE_REFUSALS[UNSAFE_PATH]) from None
        os.mkdir(staging_name, dir_fd=run_fd)
        staging_fd = _open_dir_at(run_fd, staging_name)
        try:
            _write_at(staging_fd, filename, source)
            # The copy, not the source: the source can be replaced at any
            # moment, so the frozen digest is checked against the bytes that
            # will actually ship, before the manifest is written.
            if _digest_at(staging_fd, filename) != scope.path_sha256:
                raise ToolError(BUNDLE_REFUSALS[DIGEST_MISMATCH])
            _write_at(
                staging_fd, "brief.md",
                _brief(
                    scope,
                    redact_text(text, allowed_ids=(scope.scope_id, scope.run_id)),
                ).encode("utf-8"),
            )
            _write_at(
                staging_fd, "mcp.json",
                (
                    config_json(
                        os.path.join(run_abs, "answers.jsonl"),
                        os.path.join(run_abs, "handoff", scope_id, filename),
                    )
                    + "\n"
                ).encode("utf-8"),
            )
            manifest = {
                "run_id": scope.run_id,
                "scope_id": scope_id,
                "generation": scope.generation,
                "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "action_targets": getattr(scope, "action_targets", []) or [],
                # The PR file set the frozen scope learned from structured
                # get_files records: approved-path metadata a later issuer
                # signs for the GitHub checker.
                "approved_paths": sorted(getattr(scope, "files", []) or []),
                "files": [
                    {"name": name, "sha256": _digest_at(staging_fd, name)}
                    for name in ("brief.md", filename, "mcp.json")
                ],
            }
            _write_at(
                staging_fd, "manifest.json",
                (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )
        finally:
            os.close(staging_fd)
        _publish(run_fd, staging_name, scope_id)
        published = True
        return {
            "bundle_dir": os.path.join(run_abs, "handoff", scope_id),
            **manifest,
        }
    finally:
        if not published:
            # Only the staging directory this build created, by handle.
            _remove_tree_at(run_fd, staging_name)
        os.close(run_fd)
        os.close(root_fd)


def _carry_action_checks(old_fd: int, run_fd: int, staging_name: str) -> None:
    """Copy the action checks mirrored into the previous bundle into the new
    one: a rebuild replaces the proposal, not the record of what was checked.
    The manifest never lists them, so the new bundle digest is unaffected."""
    staging_fd = _open_dir_at(run_fd, staging_name)
    try:
        for name in os.listdir(old_fd):
            if name == "action_checks.jsonl" or (
                name.startswith("action_check_") and name.endswith(".json")
            ):
                _write_at(staging_fd, name, _read_at(old_fd, name, MAX_FILE_BYTES))
    finally:
        os.close(staging_fd)


def _publish(run_fd: int, staging_name: str, scope_id: str) -> None:
    """Move the verified staging directory into ``handoff/<scope_id>``.

    Every name is looked up beneath directory fds opened with ``O_NOFOLLOW``,
    so a symlink in the tree is refused instead of followed, and a rebuild
    displaces the previous bundle directory and removes the displaced copy by
    handle — a parent directory replaced after the publication rename cannot
    redirect that removal outside."""
    try:
        handoff_fd = _open_dir_at(run_fd, "handoff")
    except FileNotFoundError:
        try:
            os.mkdir("handoff", dir_fd=run_fd)
        except FileExistsError:
            pass  # raced into existence; the open below decides if it is safe
        try:
            handoff_fd = _open_dir_at(run_fd, "handoff")
        except OSError:
            raise ToolError(BUNDLE_REFUSALS[UNSAFE_PATH]) from None
    except OSError:
        raise ToolError(BUNDLE_REFUSALS[UNSAFE_PATH]) from None
    try:
        stale_name = None
        try:
            slot = _open_dir_at(handoff_fd, scope_id)
        except FileNotFoundError:
            pass
        except OSError:
            # A symlink or a non-directory in the slot: refuse, touch nothing.
            raise ToolError(BUNDLE_REFUSALS[UNSAFE_PATH]) from None
        else:
            try:
                _carry_action_checks(slot, run_fd, staging_name)
            except (OSError, ValueError):
                raise ToolError(BUNDLE_REFUSALS[UNSAFE_PATH]) from None
            finally:
                os.close(slot)
            stale_name = ".stale-" + uuid.uuid4().hex
            os.rename(scope_id, stale_name, src_dir_fd=handoff_fd, dst_dir_fd=handoff_fd)
        try:
            os.rename(
                staging_name, scope_id, src_dir_fd=run_fd, dst_dir_fd=handoff_fd
            )
        except OSError:
            if stale_name is not None:  # put the previous bundle back first
                os.rename(
                    stale_name, scope_id,
                    src_dir_fd=handoff_fd, dst_dir_fd=handoff_fd,
                )
            raise ToolError(BUNDLE_REFUSALS[UNSAFE_PATH]) from None
        if stale_name is not None:
            _remove_tree_at(handoff_fd, stale_name)
    finally:
        os.close(handoff_fd)


# -- verifying a bundle (the issuer's input check) ---------------------------


def _open_abs_dir(directory: str | Path) -> int:
    """One absolute directory as an anchored fd: every component from "/"
    down is opened ``O_NOFOLLOW|O_DIRECTORY`` relative to its parent, so a
    symlink anywhere in the path is refused instead of followed."""
    path = Path(directory)
    if not path.is_absolute() or path.name in ("", ".", "..") or ".." in path.parts:
        raise ValueError("bundle directory must be an absolute path")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            next_fd = _open_dir_at(fd, part)
            os.close(fd)
            fd = next_fd
    except OSError:
        os.close(fd)
        raise ValueError("bundle directory is missing or not a real directory") from None
    return fd


def _verify_bundle(directory: str | Path) -> tuple[dict, str, bytes, bytes, str]:
    """Verify one handoff bundle directory and return ``(manifest, path file
    name, path file bytes, brief.md bytes, manifest.json SHA-256)``;
    ``ValueError`` on any mismatch.

    ``brief.md`` and one path file must appear in ``manifest.json``, and all
    returned bytes come from the same anchored ``O_NOFOLLOW`` read that
    verified each file's SHA-256 against the manifest.
    """
    fd = _open_abs_dir(directory)
    try:
        try:
            manifest_bytes = _read_at(fd, "manifest.json", MAX_MANIFEST)
            manifest = json.loads(manifest_bytes)
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            raise ValueError("manifest.json is missing, unsafe or not JSON") from None
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json is not an object")
        for field in ("run_id", "scope_id"):
            if not isinstance(manifest.get(field), str) or not manifest[field]:
                raise ValueError(f"manifest.json has no {field}")
        if not isinstance(manifest.get("action_targets"), list):
            raise ValueError("manifest.json has no action_targets list")
        paths = manifest.get("approved_paths")
        if paths is not None and (
            not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths)
        ):
            raise ValueError("manifest.json approved_paths must be a list of nonempty strings")
        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError("manifest.json has no files list")
        path_name = None
        path_bytes = None
        brief_bytes = None
        seen = set()
        for entry in files:
            if not isinstance(entry, dict):
                raise ValueError("manifest file entry is not an object")
            name, digest = entry.get("name"), entry.get("sha256")
            if (
                not isinstance(name, str)
                or not name
                or "\x00" in name
                or Path(name).name != name
                or name in (".", "..", "manifest.json")
                or name in seen
                or not isinstance(digest, str)
            ):
                raise ValueError("manifest file entry is unsafe")
            seen.add(name)
            try:
                data = _read_at(fd, name, MAX_FILE_BYTES)
            except (OSError, ValueError):
                raise ValueError(f"bundle file {name} is missing or unsafe") from None
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"bundle file {name} does not match its manifest digest")
            if name == "brief.md":
                brief_bytes = data
            elif name != "mcp.json":
                if path_name is not None:
                    raise ValueError("manifest names more than one path file")
                path_name, path_bytes = name, data
        if brief_bytes is None:
            raise ValueError("manifest names no brief.md")
        if path_name is None:
            raise ValueError("manifest names no path file")
        return (
            manifest,
            path_name,
            path_bytes,
            brief_bytes,
            hashlib.sha256(manifest_bytes).hexdigest(),
        )
    finally:
        os.close(fd)


def verify_bundle(directory: str | Path) -> tuple[dict, str, bytes, str]:
    """Verify one handoff bundle directory and return ``(manifest, path file
    name, path file bytes, manifest.json SHA-256)``; ``ValueError`` on any
    mismatch.

    The manifest and every file it names are read beneath directory fds
    opened with ``O_NOFOLLOW`` (the same anchored pattern as the writer), and
    each file's SHA-256 must equal the manifest digest. The caller passes a
    resolved absolute path; a symlink component is refused, not followed.
    ``brief.md`` is required in the manifest, and the path file is the one
    manifest entry that is not ``brief.md`` or ``mcp.json``; its bytes come
    from the same anchored read that checked the digest, so what the caller
    parses is exactly what was verified.
    """
    manifest, path_name, path_bytes, _, manifest_digest = _verify_bundle(directory)
    return manifest, path_name, path_bytes, manifest_digest


# -- what the viewer shows ---------------------------------------------------


def bundle_info(
    directory: str | Path, *, repository: str | None = None, targets: Any = ()
) -> dict | None:
    """What the viewer's Hand off panel shows for the newest bundle, or None.

    Read-only, and never through a symlink: the manifest, the brief and the
    config are read beneath directory fds opened with ``O_NOFOLLOW`` from the
    trusted evidence-root anchor, bounded in size. A symlinked bundle
    directory or brief is refused outright (None), and so is a bundle whose
    ``mcp.json`` does not name its own self-resolving path copy, so outside
    file contents can never reach the browser. ``targets`` entries have
    ``name`` and ``command`` (the ``handoff.targets`` config); their rendered
    command lines are shown and copied by the panel, never executed.
    """
    run_dir = Path(directory)
    try:
        root_fd, run_fd = _open_run_tree(run_dir)
    except OSError:
        return None
    try:
        try:
            handoff_fd = _open_dir_at(run_fd, "handoff")
        except OSError:
            return None
        try:
            best = None  # (mtime, name, manifest bytes)
            for name in os.listdir(handoff_fd):
                try:
                    fd = _open_dir_at(handoff_fd, name)
                except OSError:
                    continue  # a symlink or non-directory is never followed
                try:
                    try:
                        manifest_bytes = _read_at(fd, "manifest.json", MAX_MANIFEST)
                        mtime = os.stat(
                            "manifest.json", dir_fd=fd, follow_symlinks=False
                        ).st_mtime
                    except (OSError, ValueError):
                        continue
                finally:
                    os.close(fd)
                if best is None or mtime > best[0]:
                    best = (mtime, name, manifest_bytes)
            if best is None:
                return None
            _, name, manifest_bytes = best
            manifest = json.loads(manifest_bytes)  # corrupt JSON is a 503, as before
            fd = _open_dir_at(handoff_fd, name)
            try:
                try:
                    brief = _read_at(fd, "brief.md", BRIEF_VIEW_MAX).decode("utf-8")
                except FileNotFoundError:
                    brief = ""
                except (OSError, ValueError, UnicodeDecodeError):
                    return None  # a symlinked or unreadable brief: refused
                # The config must select this bundle's own path copy: the
                # named file resolves to itself and sits inside the bundle,
                # never somewhere the old copy's symlink points at.
                try:
                    config = json.loads(_read_at(fd, "mcp.json", MAX_MANIFEST))
                except (OSError, ValueError, UnicodeDecodeError):
                    return None
                args = (
                    config.get("mcpServers", {}).get("incident-evidence", {}).get("args")
                    if isinstance(config, dict)
                    else None
                )
                copy_arg = args[-1] if isinstance(args, list) and args else None
                answers_arg = args[-2] if isinstance(args, list) and len(args) > 1 else None
                bundle_text = run_dir / "handoff" / name
                if (
                    not isinstance(copy_arg, str)
                    or not os.path.isabs(copy_arg)
                    or Path(copy_arg).parent != bundle_text
                    or os.path.realpath(copy_arg) != copy_arg
                    or not isinstance(answers_arg, str)
                    or not os.path.isabs(answers_arg)
                    or Path(answers_arg).parent != run_dir
                    or os.path.realpath(answers_arg) != answers_arg
                ):
                    return None
            finally:
                os.close(fd)
        finally:
            os.close(handoff_fd)
    finally:
        os.close(run_fd)
        os.close(root_fd)
    brief_path = run_dir / "handoff" / name / "brief.md"
    return {
        "dir": str(run_dir / "handoff" / name),
        "brief_file": "brief.md",
        "brief_path": str(brief_path),
        "brief": brief,
        "scope_id": manifest.get("scope_id"),
        "files": manifest.get("files", []),
        "targets": [
            {
                "name": target.name,
                "command": render_target(
                    target.command, repository or "", str(brief_path)
                ),
            }
            for target in targets
        ],
    }


def append_action_check(
    directory: str | Path,
    scope_id: str,
    check_file: str,
    data: bytes,
    record: dict[str, Any],
) -> bool:
    """Mirror a digest-protected ``action_check`` result into
    ``handoff/<scope_id>/`` if that bundle directory already exists.

    Never creates a handoff directory, never follows a symlink, and leaves
    ``manifest.json`` untouched so any previously issued token's
    ``bundle_digest`` remains valid. Returns ``True`` when written, ``False``
    when no handoff directory exists or the path is unsafe.
    """
    if (
        not isinstance(scope_id, str)
        or not scope_id
        or Path(scope_id).name != scope_id
        or not isinstance(check_file, str)
        or not check_file
        or Path(check_file).name != check_file
    ):
        return False
    try:
        root_fd, run_fd = _open_run_tree(directory)
    except OSError:
        return False
    try:
        try:
            handoff_fd = _open_dir_at(run_fd, "handoff")
        except OSError:
            return False
        try:
            try:
                scope_fd = _open_dir_at(handoff_fd, scope_id)
            except OSError:
                return False
            try:
                _write_at(scope_fd, check_file, data)
                if _digest_at(scope_fd, check_file) != record.get("check_sha256"):
                    try:
                        os.unlink(check_file, dir_fd=scope_fd)
                    except OSError:
                        pass
                    return False
                line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
                _append_at(scope_fd, "action_checks.jsonl", line)
                return True
            except (OSError, ValueError):
                return False
            finally:
                os.close(scope_fd)
        finally:
            os.close(handoff_fd)
    finally:
        os.close(run_fd)
        os.close(root_fd)


def register_handoff_bundle(proxy: Any, manager: Any) -> Any:
    """Register ``handoff_bundle`` as a local tool on the runtime proxy.

    Like ``fix_scope`` it is exempt from the write policy only as this
    function object, and its arguments go through the local-tool argument
    guard (a fixed message, never FastMCP's input echo).
    """

    @proxy.tool(name="handoff_bundle", description=BUNDLE_DESCRIPTION)
    async def handoff_bundle(proposal: str | None = None) -> dict:
        scope = manager.active()
        if scope is None:
            raise ToolError(BUNDLE_REFUSALS[NO_SCOPE])
        return build_bundle(scope, manager.ledger, proposal)

    return handoff_bundle
