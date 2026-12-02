"""Mapping config loader and the graph mapper.

Path syntax is deliberately small: ``$``, ``.field``, ``[index]``, ``[*]``,
``["field.with.punctuation"]`` for keys the field token cannot name (Kubernetes
annotation keys), and ``| transform`` for named transforms. ``each`` may fan
out; a key may be a list of paths joined with ``/``. A join reference is
``Label.path`` or ``Label.path+path``.

A tool mapping may carry an optional ``when`` filter (exact string match on
record fields such as ``kind`` and ``apiVersion``) and a tool may list several
such variants; the first variant whose ``when`` matches a record maps it. A
record no variant matches is not mapped.

The mapper assumes it receives a redacted payload. The proxy middleware parses
and redacts before calling it. Kubernetes Secrets are blocked here as well, so
a mapping file cannot accidentally map one. A file may declare its own node
types in a ``types:`` section (see ``DeclaredType``) and name new join edge
types with ``edge:``; built-in types and edge types behave exactly as before.
Declared types are shared across the mapping set: one file may declare a type
and another file's tool mapping may create nodes of it.

Every record handed to a tool mapping carries one reserved field beyond its
own fields: ``[\"@called_at\"]`` resolves to the tool call time (ISO 8601).
It exists for tools whose results carry no observation timestamp of their own
(``pods_top``): there the call time is kept as the separately labelled
``observed_at`` property and never becomes a source time. ``@``-prefixed
field names are the mapper's reserved namespace: a transform mints them
(``@row`` in ``longhorn_volume_rows``) and an upstream-supplied one is removed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import yaml

from .graph import SessionGraph
from .redact import REDACTED

NODE_TYPES = frozenset({
    "Alert", "Event", "Pod", "ImageTag", "Commit", "PullRequest",
    "Freight", "Stage", "Application", "Flow", "Policy",
})
EDGE_TYPES = frozenset({
    "FIRED_ON", "EVENT_ON", "RUNS_IMAGE", "BUILT_FROM", "MERGED_VIA",
    "PROMOTES_IMAGE", "HAS_FREIGHT", "DEPLOYS", "AUTHORIZED_FOR",
    "SYNCED_FROM",
})
JOIN_EDGE_TYPES: dict[tuple[str, str], str] = {
    ("ImageTag", "Commit"): "BUILT_FROM",
    ("Alert", "Pod"): "FIRED_ON",
    ("Event", "Pod"): "EVENT_ON",
    ("Commit", "PullRequest"): "MERGED_VIA",
    # Kargo freight carries the image tag (the app commit SHA); the stage holds
    # its freight, an Application deploys into its destination namespace, and
    # the authorized-stage annotation (namespace:stage) names the promoting stage.
    ("Freight", "ImageTag"): "PROMOTES_IMAGE",
    ("Stage", "Freight"): "HAS_FREIGHT",
    ("Application", "Pod"): "DEPLOYS",
    ("Stage", "Application"): "AUTHORIZED_FOR",
    # Application.sync_revision is a commit in the config repository the
    # Application's spec.source.repoURL names (the mapper gates the rule to
    # configured "config" repositories).
    ("Application", "Commit"): "SYNCED_FROM",
    ("Flow", "Policy"): "DENIED_BY",
}

# A mapping file may declare its own node types in a ``types:`` section: the
# type name (CamelCase like 'ImageDigest', or a short initialism of two to five
# capitals like 'PVC'; colliding with neither the built-ins nor another
# file's declarations), its key fields and an optional display label and time
# meaning. A join names a new edge type with ``edge: SOME_TYPE`` (UPPERCASE).
# Two joins may share their field text; different edge types or normalisations
# make them distinct rules (see ``JoinRule.identity``) and both write edges.
_TYPE_NAME_RE = re.compile(r"(?:[A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*|[A-Z]{2,5})")
_EDGE_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_TYPE_FIELDS = frozenset({"key", "label", "time_meaning"})

_KEY_SEPARATOR = "/"

_PATH_TOKEN_RE = re.compile(
    r"\.(?P<field>[A-Za-z_][A-Za-z0-9_-]*)"
    r"|\[(?P<qfield>\"[^\"]+\"|'[^']+')\]"
    r"|\[(?P<index>\d+|\*)\]"
)


class MappingError(ValueError):
    """The mapping file or a path expression is malformed."""


def _tag(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    if "@" in value:
        return value.rsplit("@", 1)[-1]
    ref = value.rsplit("/", 1)[-1]
    if ":" in ref:
        return ref.rsplit(":", 1)[1]
    # No tag means :latest, as Docker reads it; never the repository name.
    return "latest"


_DOCKER_HUB_HOSTS = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})


def normalize_registry_host(value: Any) -> str | None:
    """Canonical registry host and explicit port, or None for invalid input."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or _has_redaction_marker(raw) or any(ch.isspace() for ch in raw):
        return None
    has_scheme = "://" in raw
    try:
        parsed = urlsplit(raw if has_scheme else f"https://{raw}")
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname.lower()
    if host in _DOCKER_HUB_HOSTS and port is None:
        return "docker.io"
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}" if port is not None else host


def _split_image_ref(value: Any) -> tuple[str | None, str] | None:
    """Separate an optional explicit registry host from the untagged repository."""
    if not isinstance(value, str):
        return None
    ref = value.strip()
    if not ref or _has_redaction_marker(ref) or any(ch.isspace() for ch in ref):
        return None
    if "@" in ref:
        ref = ref.split("@", 1)[0]
    slash = ref.rfind("/")
    colon = ref.find(":", slash + 1)
    if colon != -1:
        ref = ref[:colon]
    ref = ref.strip("/").lower()
    if not ref:
        return None
    if "/" in ref:
        first, rest = ref.split("/", 1)
        rest = rest.strip("/")
        if not rest:
            return None
        if "." in first or ":" in first or first == "localhost":
            host = normalize_registry_host(first)
            if host is None:
                return None
            return host, rest
    return None, ref


def _canonical_repo(host: str, path: str) -> str:
    if host == "docker.io" and "/" not in path:
        path = f"library/{path}"
    return f"{host}/{path}"


def _qualify_image_tag_key(repository: str, tag: str) -> str:
    sep = "@" if tag.startswith("sha256:") else ":"
    return f"{repository}{sep}{tag}"


def _image_repository(value: Any) -> str | None:
    """Preserve registry identity and apply Docker Hub's implicit host and namespace."""
    split = _split_image_ref(value)
    if split is None:
        return None
    host, path = split
    return _canonical_repo(host or "docker.io", path)


def _image_ref(value: Any) -> str | None:
    """Use the canonical repository and tag together as the image identity."""
    repository = _image_repository(value)
    tag = _tag(value)
    if repository is None or not isinstance(tag, str) or not tag or _has_redaction_marker(tag):
        return None
    return _qualify_image_tag_key(repository, tag)


def _registry_repository(record: Any) -> str | None:
    """Reject unknown or conflicting registry attribution instead of guessing."""
    if not isinstance(record, Mapping):
        return None
    split = _split_image_ref(record.get("repository"))
    if split is None:
        return None
    explicit_host, path = split
    configured = record.get("@registry")
    if not isinstance(configured, str) or not configured:
        configured = None
    if explicit_host is not None:
        if configured is not None and explicit_host != configured:
            return None
        return _canonical_repo(explicit_host, path)
    if configured is None:
        return None
    return _canonical_repo(configured, path)


def _registry_image_ref(record: Any) -> str | None:
    if not isinstance(record, Mapping):
        return None
    repository = _registry_repository(record)
    tag = record.get("tag")
    if repository is None or not isinstance(tag, str) or not tag or _has_redaction_marker(tag):
        return None
    return _qualify_image_tag_key(repository, tag)


def _strip_v_prefix(value: Any) -> Any:
    if isinstance(value, str) and len(value) > 1 and value[0] in "vV":
        return value[1:]
    return value


# GitHub links a merge commit to its PR through the commit message. v2.1.0
# exposes no merge SHA, so this is the only deterministic Commit -> PR signal.
# Exactly two first-line formats count; rebase merges leave no link. The merge
# form must be the whole first line: a branch is one whitespace-free token.
_MERGE_SQUASH_RE = re.compile(r"\(#(\d+)\)\s*$")
_MERGE_COMMIT_RE = re.compile(r"^Merge pull request #(\d+) from [^/\s]+/\S+$")


def _colon_to_slash(value: Any) -> Any:
    return value.replace(":", "/") if isinstance(value, str) else value


def _pr_number(value: Any) -> Any:
    if not isinstance(value, str):
        return None
    first = value.split("\n", 1)[0].strip()
    match = _MERGE_SQUASH_RE.search(first)
    if match:
        return match.group(1)
    match = _MERGE_COMMIT_RE.match(first)
    if match:
        return match.group(1)
    return None


def _container_state(value: Any) -> str | None:
    if isinstance(value, Mapping) and len(value) == 1:
        state = next(iter(value))
        if state in {"running", "waiting", "terminated"}:
            return state
    return None


def _bounded_message(value: Any) -> str | None:
    return value[:1000] if isinstance(value, str) else None


def _go_timestamp(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}(?:\.\d+)?) ([+-]\d{4}) \S+", value)
    if not match or match[1] == "0001-01-01":
        return None
    offset = match[3]
    try:
        time = datetime.fromisoformat(f"{match[1]}T{match[2]}{offset[:3]}:{offset[3:]}")
    except ValueError:
        return None
    return time.isoformat().replace("+00:00", "Z")


def _event_first_timestamp(value: Any) -> Any:
    if isinstance(value, Mapping):
        return value.get("firstTimestamp") or value.get("deprecatedFirstTimestamp") or value.get("eventTime")
    return None


def _event_last_timestamp(value: Any) -> Any:
    if isinstance(value, Mapping):
        series = value.get("series") or {}
        return series.get("lastObservedTime") or value.get("lastTimestamp") or value.get("deprecatedLastTimestamp") or value.get("eventTime")
    return None


def _event_count(value: Any) -> Any:
    if isinstance(value, Mapping):
        series = value.get("series") or {}
        return series.get("count", value.get("count", value.get("deprecatedCount")))
    return None


def _policy_selector_summary(record: Mapping[str, Any]) -> str | None:
    specs = ([record["spec"]] if record.get("spec") else []) + (record.get("specs") or [])
    selectors = [spec.get("endpointSelector", spec.get("podSelector")) for spec in specs]
    selectors = [selector for selector in selectors if isinstance(selector, Mapping)]
    if not selectors:
        return None
    value = selectors[0] if len(selectors) == 1 else selectors
    return json.dumps(value, sort_keys=True, separators=(",", ":"))[:1000]


def _policy_rule_count(record: Mapping[str, Any], direction: str) -> int:
    specs = ([record["spec"]] if record.get("spec") else []) + (record.get("specs") or [])
    return sum(len(spec.get(direction) or []) + len(spec.get(direction + "Deny") or []) for spec in specs)


def _moment(value: Any) -> datetime | None:
    """A timestamp from a unix-seconds number or an ISO 8601 string with a
    usable timezone; a string without an offset is unknown, never UTC. ``bool``
    is never a timestamp, and an unrepresentable number is not either."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _from_unix(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"\d+(\.\d+)?", text):
            return _from_unix(float(text))
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
        if moment.tzinfo is None:
            return None
        try:
            return moment.astimezone(UTC)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _from_unix(seconds: Any) -> datetime | None:
    # The finite check and the conversion share one range/format guard: a huge
    # int overflows float conversion and a huge float overflows fromtimestamp.
    try:
        if not math.isfinite(seconds):
            return None
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def _iso_time(value: Any) -> str | None:
    moment = _moment(value)
    return None if moment is None else moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _time_bucket(value: Any) -> str | None:
    # Observation identity: measurements inside one minute merge into one node.
    moment = _moment(value)
    if moment is None:
        return None
    return moment.replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pod_top_rows(payload: Any) -> Any:
    """Melt one ``pods_top`` result into one row per pod and metric.

    The v0.1.3 structured items are ``{Namespace, Name, CPU, Memory}``
    aggregated over containers (pkg/toolsets/core/pods.go), so one item is two
    measurements; a Metric observation is one value. Anything not shaped like
    that result passes through untouched.
    """
    if not isinstance(payload, Mapping):
        return payload
    items = payload.get("items")
    if not isinstance(items, list) or not isinstance(payload.get("columns"), list):
        return payload
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        namespace, name = item.get("Namespace"), item.get("Name")
        if not isinstance(namespace, str) or not namespace \
                or not isinstance(name, str) or not name:
            continue
        for metric, field, unit in (("cpu", "CPU", "cores"), ("memory", "Memory", "bytes")):
            value = item.get(field)
            if isinstance(value, str) and value:
                rows.append({
                    "namespace": namespace, "pod": name, "metric": metric,
                    "value": value, "unit": unit,
                })
    return rows


def _longhorn_volume_rows(value: Any) -> Any:
    """Split one Longhorn Volume (longhorn.io/v1beta2) into its own record
    plus a derived PVC row (``@row: pvc``) built from ``status.kubernetesStatus``
    -- the only place the PVC name and its workload pod names appear together.
    ``@``-prefixed fields are the mapper's reserved namespace: one the upstream
    supplies is removed here, so only this transform can mint a derived row.
    Every other record passes through unchanged.
    """
    if isinstance(value, list):
        rows: list[Any] = []
        for item in value:
            split = _longhorn_volume_rows(item)
            rows.extend(split if isinstance(split, list) else [split])
        return rows
    if not isinstance(value, Mapping):
        return value
    record: Mapping[str, Any] = value
    if "@row" in value:
        record = {name: item for name, item in value.items() if name != "@row"}
    if record.get("kind") != "Volume" \
            or record.get("apiVersion") != "longhorn.io/v1beta2":
        return record
    status = value.get("status")
    kubernetes = status.get("kubernetesStatus") if isinstance(status, Mapping) else None
    if not isinstance(kubernetes, Mapping):
        return value
    namespace, name = kubernetes.get("namespace"), kubernetes.get("pvcName")
    if not isinstance(namespace, str) or not namespace \
            or not isinstance(name, str) or not name:
        return value
    pod_names = sorted({
        entry.get("podName") for entry in kubernetes.get("workloadsStatus") or []
        if isinstance(entry, Mapping) and isinstance(entry.get("podName"), str)
    })
    row: dict[str, Any] = {
        "@row": "pvc", "namespace": namespace, "name": name, "pod_names": pod_names,
    }
    metadata = value.get("metadata")
    if isinstance(metadata, Mapping) and isinstance(metadata.get("name"), str):
        row["volume_name"] = metadata["name"]
    return [value, row]


# The container series a Prometheus instant query may map (see
# mappings/grafana.yaml); the unit records what each series' value counts.
_CONTAINER_METRIC_UNITS = {
    "container_memory_working_set_bytes": "bytes",
    "container_cpu_usage_seconds_total": "seconds",
}


def _metric_unit(name: Any) -> str | None:
    return _CONTAINER_METRIC_UNITS.get(name) if isinstance(name, str) else None


def _prom_instant_row(record: Any) -> Any:
    """Validate one bounded Prometheus instant sample into a Metric row.

    The supported shape (mcp-grafana v2.3.0, the wire format documented in
    ui/mcp-apps/app/parsePrometheusResult.ts) is one object with non-empty
    string ``namespace``, ``pod`` and ``__name__`` labels and a two-element
    ``value`` of a finite timestamp and a non-empty string reading. A malformed
    sample maps to None and never aborts its siblings.
    """
    if not isinstance(record, Mapping):
        return None
    labels = record.get("metric")
    sample = record.get("value")
    if not isinstance(labels, Mapping) or not isinstance(sample, list) or len(sample) != 2:
        return None
    namespace, pod = labels.get("namespace"), labels.get("pod")
    name = labels.get("__name__")
    if not all(isinstance(part, str) and part for part in (namespace, pod, name)):
        return None
    moment = _moment(sample[0])
    reading = sample[1]
    if moment is None or not isinstance(reading, str) or not reading:
        return None
    return {
        "namespace": namespace, "pod": pod, "metric": name,
        "value": reading, "unit": _CONTAINER_METRIC_UNITS.get(name),
        "time": _iso_time(sample[0]), "bucket": _time_bucket(sample[0]),
    }


def _bounded_names(value: Any) -> list[str] | None:
    """A bounded name list (Certificate dnsNames): at most 10 names of at most
    253 characters (the DNS name limit)."""
    if not isinstance(value, list):
        return None
    return [item[:253] for item in value if isinstance(item, str)][:10]


def _ingress_secret_names(record: Any) -> list[str]:
    return [
        name for name in resolve_all(record, "spec.tls[*].secretName")
        if isinstance(name, str) and name
    ]


def _gateway_secret_refs(record: Any) -> list[str]:
    namespace = resolve_one(record, "metadata.namespace")
    refs = []
    for ref in resolve_all(record, "spec.listeners[*].tls.certificateRefs[*]"):
        if not isinstance(ref, Mapping) or ref.get("kind", "Secret") != "Secret" \
                or ref.get("group", "") != "":
            continue
        name = ref.get("name")
        ref_namespace = ref.get("namespace", namespace)
        if isinstance(name, str) and name and isinstance(ref_namespace, str) and ref_namespace:
            refs.append(f"{ref_namespace}/{name}")
    return refs


def _certificate_condition(record: Any, field: str) -> str | None:
    if not isinstance(record, Mapping):
        return None
    status = record.get("status")
    conditions = status.get("conditions") if isinstance(status, Mapping) else None
    for condition in conditions or []:
        if isinstance(condition, Mapping) and condition.get("type") == "Ready":
            out = condition.get(field)
            return out if isinstance(out, str) else None
    return None

# Repository-qualified identities: the
# GitHub node types are keyed "owner/repo@sha" (Commit) and "owner/repo#number"
# (PullRequest); the owner/repo comes from the tool call arguments, never from
# the record. A record whose call names no safe owner/repo gets no qualified
# key and is not written.
_REPO_KEY_SEPARATORS = {"Commit": "@", "PullRequest": "#"}
_REPO_PART_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
# A sync revision is matched as an exact full SHA (review blocker 2).
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")
_SCP_LIKE_RE = re.compile(r"^[^/\s]+@[^/\s]+:(.+)$")
_URL_PREFIX_RE = re.compile(r"^[A-Za-z+]+://[^/]+/")


def _repo_from_args(args: Any) -> str | None:
    """The call's repository ("owner/name", lowercased) from GitHub tool call
    arguments; None when they name no safe owner/repo."""
    if not isinstance(args, Mapping):
        return None
    owner, repo = args.get("owner"), args.get("repo")
    if not isinstance(owner, str) or not isinstance(repo, str):
        return None
    if _REPO_PART_RE.fullmatch(owner) is None or _REPO_PART_RE.fullmatch(repo) is None:
        return None
    return f"{owner.lower()}/{repo.lower()}"


def _repo_slug(value: Any) -> Any:
    """A repository URL to "owner/name" (lowercased): https://, ssh:// and
    git@host: forms with an optional .git suffix, or a bare owner/repo slug.
    Anything else yields no value (and so no join)."""
    if not isinstance(value, str):
        return None
    slug = value.strip()
    match = _SCP_LIKE_RE.match(slug)
    if match:
        slug = match.group(1)
    else:
        slug = _URL_PREFIX_RE.sub("", slug)
    slug = slug.strip("/")
    if slug.endswith(".git"):
        slug = slug[:-4]
    if _REPO_SLUG_RE.fullmatch(slug) is None:
        return None
    return slug.lower()


TRANSFORMS = {
    "tag": _tag,
    "image_repository": _image_repository,
    "image_ref": _image_ref,
    "registry_repository": _registry_repository,
    "registry_image_ref": _registry_image_ref,
    "repo_slug": _repo_slug,
    # 'yes'/'no' presence marker so a when filter can match "field is set";
    # a missing field resolves to None and matches neither value.
    "present": lambda value: "no" if value is None or value == "" else "yes",
    "strip_v_prefix": _strip_v_prefix,
    "strip": lambda value: value.strip() if isinstance(value, str) else value,
    "lowercase": lambda value: value.lower() if isinstance(value, str) else value,
    "pr_number": _pr_number,
    "colon_to_slash": _colon_to_slash,
    "container_state": _container_state,
    "bounded_message": _bounded_message,
    "bounded_names": _bounded_names,
    "go_timestamp": _go_timestamp,
    "iso_time": _iso_time,
    "time_bucket": _time_bucket,
    "event_first_timestamp": _event_first_timestamp,
    "event_last_timestamp": _event_last_timestamp,
    "event_count": _event_count,
    "policy_selector_summary": _policy_selector_summary,
    "ingress_rule_count": lambda record: _policy_rule_count(record, "ingress"),
    "egress_rule_count": lambda record: _policy_rule_count(record, "egress"),
    "pod_top_rows": _pod_top_rows,
    "longhorn_volume_rows": _longhorn_volume_rows,
    "prom_instant_row": _prom_instant_row,
    "metric_unit": _metric_unit,
    "ingress_secret_names": _ingress_secret_names,
    "gateway_secret_refs": _gateway_secret_refs,
    "certificate_ready": lambda record: _certificate_condition(record, "status"),
    "certificate_ready_reason": lambda record: _certificate_condition(record, "reason"),
}


def _parse_path(path: str) -> list[tuple[str, Any]]:
    path = path.strip()
    if not path.startswith("$"):
        path = "$" + path if path.startswith("[") else "$." + path
    if path == "$":
        return []
    position = 1
    tokens: list[tuple[str, Any]] = []
    while position < len(path):
        match = _PATH_TOKEN_RE.match(path, position)
        if match is None:
            raise MappingError(f"invalid path: {path!r} at {path[position:]!r}")
        if match.group("field") is not None:
            tokens.append(("field", match.group("field")))
        elif match.group("qfield") is not None:
            tokens.append(("field", match.group("qfield")[1:-1]))
        else:
            raw = match.group("index")
            tokens.append(("index", raw if raw == "*" else int(raw)))
        position = match.end()
    return tokens


def _split_expression(expression: str) -> tuple[str, tuple[str, ...]]:
    parts = [part.strip() for part in expression.split("|")]
    if not parts[0]:
        raise MappingError(f"empty path in {expression!r}")
    for name in parts[1:]:
        if name not in TRANSFORMS:
            raise MappingError(f"unknown transform {name!r}")
    return parts[0], tuple(parts[1:])


def resolve_all(data: Any, expression: str) -> list[Any]:
    path, transforms = _split_expression(expression)
    values: list[Any] = [data]
    for kind, argument in _parse_path(path):
        next_values: list[Any] = []
        for value in values:
            if kind == "field":
                if isinstance(value, Mapping) and argument in value:
                    next_values.append(value[argument])
            elif argument == "*":
                if isinstance(value, list):
                    next_values.extend(value)
            elif isinstance(value, list) and 0 <= argument < len(value):
                next_values.append(value[argument])
        values = next_values
    for transform in transforms:
        function = TRANSFORMS[transform]
        values = [function(value) for value in values]
    return values


def resolve_one(data: Any, expression: str) -> Any:
    values = resolve_all(data, expression)
    if not values:
        return None
    if len(values) > 1:
        raise MappingError(f"path {expression!r} yielded {len(values)} values")
    return values[0]


def resolve_each(data: Any, expression: str) -> list[Any]:
    values = resolve_all(data, expression)
    if len(values) == 1 and isinstance(values[0], list):
        return list(values[0])
    return values


# Deeply nested upstream data overflows the pure-Python YAML parser, json past
# its C depth limit, and the recursive walks (redaction, secret stripping).
# Such a result is malformed: nothing is mapped, the agent's result is untouched.
TOO_DEEP = (RecursionError, MemoryError)

# One safe parser per process, chosen once: libyaml's CSafeLoader (about 7x
# faster on large pod lists) when installed, else pure-Python SafeLoader. The
# Docker image always has libyaml (cp315 wheels, amd64 and arm64).
_LOADER = yaml.CSafeLoader if yaml.__with_libyaml__ else yaml.SafeLoader
if _LOADER is yaml.SafeLoader:
    logging.getLogger(__name__).warning(
        "libyaml not available: parsing YAML with the slower pure-Python SafeLoader"
    )


def load_yaml(text: str | bytes) -> Any:
    """Safe-load YAML with this process's one parser (see ``_LOADER``).

    Contract: both parsers give identical results for block-style YAML as the
    upstream servers emit it (sigs.k8s.io/yaml for kubernetes-mcp-server) and
    for every fixture and mapping file. Edge syntax (empty flow values, bare
    ``!`` tags, tab separators, very deep nesting) can parse differently; those
    known differences are pinned in tests/test_yaml_loader.py.
    """
    return yaml.load(text, Loader=_LOADER)


def parse_payload(value: Any) -> Any:
    """Parse JSON or YAML text; return structured data unchanged."""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        pass
    except TOO_DEEP:
        return value
    try:
        parsed = load_yaml(value)
    except (yaml.YAMLError, *TOO_DEEP):
        return value
    return parsed if isinstance(parsed, (dict, list)) else value


_DROP = object()


def _is_secret_object(value: Any) -> bool:
    return isinstance(value, dict) and str(value.get("kind", "")).lower() == "secret"


def _strip_secrets(value: Any) -> tuple[Any, int]:
    """Remove Secret objects and all their descendants before any path applies.

    The ban is hard-coded and independent of the mapping's ``each`` path, so a
    mapping cannot select a Secret subobject. Secrets inside lists are dropped
    too. Returns the cleaned payload and the number of Secrets removed.
    """
    count = 0

    def walk(node: Any, gateway_path: tuple | None = None) -> Any:
        nonlocal count
        if isinstance(node, dict) and node.get("kind") == "Gateway" \
                and node.get("apiVersion") == "gateway.networking.k8s.io/v1":
            gateway_path = ()
        if _is_secret_object(node):
            # A name-only Gateway reference is not a fetched Secret object.
            if gateway_path == ("spec", "listeners", "*", "tls", "certificateRefs", "*") \
                    and set(node) <= {"name", "namespace", "kind", "group"} \
                    and node.get("name") and all(isinstance(value, str) for value in node.values()):
                return dict(node)
            count += 1
            return _DROP
        if isinstance(node, dict):
            cleaned: dict[Any, Any] = {}
            for name, item in node.items():
                kept = walk(item, (*gateway_path, name) if gateway_path is not None else None)
                if kept is not _DROP:
                    cleaned[name] = kept
            return cleaned
        if isinstance(node, list):
            kept_items = []
            for item in node:
                kept = walk(item, (*gateway_path, "*") if gateway_path is not None else None)
                if kept is not _DROP:
                    kept_items.append(kept)
            return kept_items
        return node

    return walk(value), count


def _scalar(value: Any) -> str | int | float | bool | None:
    if isinstance(value, bool) or isinstance(value, (int, float, str)):
        return value
    return None


def _has_redaction_marker(value: str) -> bool:
    # Case-insensitive: normalisation can lowercase the marker.
    return REDACTED.lower() in value.lower()


def _parse_key(raw: Any, where: str) -> tuple[str, ...]:
    if isinstance(raw, str) and raw:
        return (raw,)
    if isinstance(raw, list) and raw and all(isinstance(item, str) and item for item in raw):
        return tuple(raw)
    raise MappingError(f"{where} must be a path or a list of paths")


def _parse_props(raw: Any, where: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in raw.items()
    ):
        raise MappingError(f"{where} must be a mapping of name to path")
    return dict(raw)


@dataclass(frozen=True)
class DeclaredType:
    """A node type declared by one mapping file (``types:``)."""

    name: str
    key: tuple[str, ...]
    label: str | None = None
    time_meaning: str | None = None


def _parse_types(
    raw: Any, where: str, taken: dict[str, str], source: str
) -> dict[str, DeclaredType]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise MappingError(f"{where} must be a mapping of type name to declaration")
    types: dict[str, DeclaredType] = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or _TYPE_NAME_RE.fullmatch(name) is None:
            raise MappingError(
                f"{where}.{name} must be CamelCase like 'ImageDigest' "
                "or a short initialism like 'PVC'"
            )
        if name in NODE_TYPES or name == "ToolCall":
            raise MappingError(f"{where}.{name} collides with a built-in type")
        if name in taken:
            raise MappingError(
                f"{where}.{name} is already declared by {taken[name]}"
            )
        if not isinstance(entry, dict):
            raise MappingError(f"{where}.{name} must be a mapping")
        unknown = set(entry) - _TYPE_FIELDS
        if unknown:
            raise MappingError(
                f"{where}.{name} has unknown fields: {sorted(unknown)}; "
                "allowed: key, label, time_meaning"
            )
        if "key" not in entry:
            raise MappingError(f"{where}.{name} must declare its key fields")
        key_raw = entry["key"]
        if isinstance(key_raw, str) and key_raw:
            key = (key_raw,)
        elif isinstance(key_raw, list) and key_raw and all(
            isinstance(item, str) and item for item in key_raw
        ):
            key = tuple(key_raw)
        else:
            raise MappingError(
                f"{where}.{name}.key must be a field name or a list of field names"
            )
        label = entry.get("label")
        if label is not None and (not isinstance(label, str) or not label):
            raise MappingError(f"{where}.{name}.label must be a non-empty string")
        time_meaning = entry.get("time_meaning")
        if time_meaning is not None and (
            not isinstance(time_meaning, str) or not time_meaning
        ):
            raise MappingError(
                f"{where}.{name}.time_meaning must be a non-empty string"
            )
        types[name] = DeclaredType(
            name=name, key=key, label=label, time_meaning=time_meaning
        )
        taken[name] = source
    return types


@dataclass(frozen=True)
class EdgeSpec:
    type: str
    to_label: str
    key: tuple[str, ...]
    props: dict[str, str] = field(default_factory=dict)
    time: str | None = None


@dataclass(frozen=True)
class ToolSpec:
    each: str
    node: str
    key: tuple[str, ...]
    props: dict[str, str] = field(default_factory=dict)
    time: str | None = None
    time_meaning: str | None = None
    edges: tuple[EdgeSpec, ...] = ()
    source: str = "structured"
    # Props resolved against the whole payload (the rule detail root, say),
    # merged under the record's own props. Needed when a node prop lives
    # outside the per-record slice (the Alert's rule_uid).
    root_props: dict[str, str] = field(default_factory=dict)
    # Optional record filter: exact string matches on record fields (kind,
    # apiVersion, ...). None matches every record.
    when: tuple[tuple[str, str], ...] | None = None

    def matches(self, record: Mapping[str, Any]) -> bool:
        return self.when is None or all(
            resolve_one(record, name) == value for name, value in self.when
        )


@dataclass(frozen=True)
class JoinRule:
    from_label: str
    from_paths: tuple[str, ...]
    to_label: str
    to_paths: tuple[str, ...]
    normalise: tuple[str, ...]
    edge_type: str

    @property
    def key(self) -> str:
        from_part = "+".join(self.from_paths)
        to_part = "+".join(self.to_paths)
        return f"{self.from_label}.{from_part} -> {self.to_label}.{to_part}"

    @property
    def identity(self) -> "JoinIdentity":
        """Internal identity: rules differing in edge type or normalisation are
        distinct joins even when their field text (``key``) repeats. The join
        indexes and the edge deduplication key on this, never on ``key``."""
        return (self.key, self.edge_type, self.normalise)


JoinIdentity = tuple[str, str, tuple[str, ...]]


@dataclass(frozen=True)
class ServerMapping:
    server: str
    tools: dict[str, tuple[ToolSpec, ...]]
    joins: tuple[JoinRule, ...]
    revision: str
    # Per-file node type declarations (``types:``); the file's type/key registry.
    types: dict[str, DeclaredType] = field(default_factory=dict)
    # Write-policy overrides (see policy.py): reviewed tool names only.
    read_tools: frozenset[str] = frozenset()
    write_tools: frozenset[str] = frozenset()


@dataclass(frozen=True)
class MappingSet:
    servers: dict[str, ServerMapping]
    producers: dict[str, str]

    def tool(
        self, server: str, tool: str
    ) -> tuple[ServerMapping, tuple[ToolSpec, ...]] | None:
        mapping = self.servers.get(server)
        if mapping is None:
            return None
        specs = mapping.tools.get(tool)
        if specs is None:
            return None
        return mapping, specs


def _parse_ref(
    raw: Any, default_label: str | None, where: str, types: Mapping[str, DeclaredType]
) -> tuple[str, tuple[str, ...]]:
    if not isinstance(raw, str) or not raw.strip():
        raise MappingError(f"{where} must be a non-empty reference")
    parts = [part.strip() for part in raw.split("+") if part.strip()]
    first = parts[0]
    if "." in first:
        label, first_path = first.split(".", 1)
    else:
        label, first_path = default_label, first
    if not label:
        raise MappingError(f"{where} needs a node type: {raw!r}")
    if label not in NODE_TYPES and label not in types:
        raise MappingError(f"{where} has unknown node type {label!r}")
    paths = [first_path]
    for part in parts[1:]:
        if "." in part and part.split(".", 1)[0] == label:
            paths.append(part.split(".", 1)[1])
        else:
            paths.append(part)
    if not all(path for path in paths):
        raise MappingError(f"{where} has an empty path: {raw!r}")
    return label, tuple(paths)


def _parse_join(
    raw: Any, index: int, types: Mapping[str, DeclaredType]
) -> JoinRule:
    where = f"joins[{index}]"
    if not isinstance(raw, dict):
        raise MappingError(f"{where} must be a mapping")
    from_label, from_paths = _parse_ref(raw.get("from"), None, f"{where}.from", types)
    to_label, to_paths = _parse_ref(raw.get("to"), None, f"{where}.to", types)
    named = raw.get("edge")
    if named is not None:
        if not isinstance(named, str) or _EDGE_NAME_RE.fullmatch(named) is None:
            raise MappingError(
                f"{where}.edge must be an UPPERCASE edge type like SOME_TYPE"
            )
        edge_type = named
    elif (from_label, to_label) == ("Flow", "Pod"):
        edge_type = raw.get("type")
        if edge_type not in {"FROM_POD", "TO_POD"}:
            raise MappingError(f"{where}.type must be FROM_POD or TO_POD for Flow -> Pod")
    else:
        edge_type = JOIN_EDGE_TYPES.get((from_label, to_label))
        if edge_type is None:
            raise MappingError(
                f"{where} has no join edge type for {from_label} -> {to_label}; "
                "name one with edge:"
            )
    normalise_raw = raw.get("normalise") or []
    if not isinstance(normalise_raw, list) or not all(
        isinstance(name, str) and name in TRANSFORMS for name in normalise_raw
    ):
        raise MappingError(f"{where}.normalise lists unknown transforms")
    if any(name in {"container_state", "event_first_timestamp", "event_last_timestamp", "event_count",
                    "pod_top_rows", "longhorn_volume_rows", "prom_instant_row", "bounded_names",
                    "certificate_ready", "certificate_ready_reason", "ingress_secret_names",
                    "gateway_secret_refs"}
           for name in normalise_raw):
        raise MappingError(f"{where}.normalise transforms must accept scalar join properties")
    return JoinRule(
        from_label=from_label,
        from_paths=from_paths,
        to_label=to_label,
        to_paths=to_paths,
        normalise=tuple(normalise_raw),
        edge_type=edge_type,
    )


def _parse_tool(
    where: str, raw: Any, types: Mapping[str, DeclaredType]
) -> ToolSpec:
    if not isinstance(raw, dict):
        raise MappingError(f"{where} must be a mapping")
    # A present ``when`` key must be a valid filter, even when its value is
    # blank/null (YAML ``when:``); only an absent key means unconditional.
    if "when" in raw:
        when = raw["when"]
        if not isinstance(when, dict) or not when:
            raise MappingError(
                f"{where}.when must be a non-empty mapping of field to value"
            )
        if not all(
            isinstance(name, str) and name and isinstance(value, str) and value
            for name, value in when.items()
        ):
            raise MappingError(
                f"{where}.when must map non-empty strings to non-empty strings"
            )
        for expression in when:
            path, _ = _split_expression(expression)
            _parse_path(path)
        when = tuple(when.items())
    else:
        when = None
    node = raw.get("node")
    if node not in NODE_TYPES and node not in types:
        raise MappingError(
            f"{where}.node must be one of {sorted(NODE_TYPES)} or a declared type"
        )
    key = _parse_key(raw.get("key"), f"{where}.key")
    each = raw.get("each", "$")
    if not isinstance(each, str):
        raise MappingError(f"{where}.each must be a path")
    each_path, _ = _split_expression(each)
    _parse_path(each_path)
    props = _parse_props(raw.get("props"), f"{where}.props")
    root_props = _parse_props(raw.get("root_props"), f"{where}.root_props")
    time = raw.get("time")
    if time is not None and not isinstance(time, str):
        raise MappingError(f"{where}.time must be a path")
    time_meaning = raw.get("time_meaning")
    if time_meaning is not None and not isinstance(time_meaning, str):
        raise MappingError(f"{where}.time_meaning must be a string")
    source = raw.get("source", "structured")
    if source not in ("structured", "text"):
        raise MappingError(f"{where}.source must be 'structured' or 'text'")
    edges_raw = raw.get("edges") or []
    if not isinstance(edges_raw, list):
        raise MappingError(f"{where}.edges must be a list")
    edges: list[EdgeSpec] = []
    for index, edge_raw in enumerate(edges_raw):
        edge_where = f"{where}.edges[{index}]"
        if not isinstance(edge_raw, dict):
            raise MappingError(f"{edge_where} must be a mapping")
        edge_type = edge_raw.get("type")
        if edge_type not in EDGE_TYPES:
            raise MappingError(
                f"{edge_where}.type must be one of {sorted(EDGE_TYPES)}"
            )
        to_label = edge_raw.get("to")
        if to_label not in NODE_TYPES and to_label not in types:
            raise MappingError(f"{edge_where}.to must be a node type")
        edge_time = edge_raw.get("time")
        if edge_time is not None and not isinstance(edge_time, str):
            raise MappingError(f"{edge_where}.time must be a path")
        edges.append(
            EdgeSpec(
                type=edge_type,
                to_label=to_label,
                key=_parse_key(edge_raw.get("key"), f"{edge_where}.key"),
                props=_parse_props(edge_raw.get("props"), f"{edge_where}.props"),
                time=edge_time,
            )
        )
    return ToolSpec(
        each=each,
        node=node,
        key=key,
        props=props,
        time=time,
        time_meaning=time_meaning,
        edges=tuple(edges),
        source=source,
        root_props=root_props,
        when=when,
    )


def _tool_names(raw: Any, where: str) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or not all(
        isinstance(name, str) and name.strip() == name and name for name in raw
    ):
        raise MappingError(f"{where} must be a list of tool names")
    return frozenset(raw)


def load_mappings(directory: str | Path) -> MappingSet:
    directory = Path(directory)
    paths = sorted(set(directory.glob("*.yaml")) | set(directory.glob("*.yml")))
    if not paths:
        raise MappingError(f"no mapping files in {directory}")
    # Pass 1 reads every file and builds the shared type registry: declared
    # types are global to the mapping set, so one file may declare a type and
    # another file's tool mapping may create nodes of it (Cut 4c). A name two
    # files declare still collides.
    loaded: list[tuple[Path, bytes, dict, str, dict[str, DeclaredType]]] = []
    servers_seen: set[str] = set()
    declared_by: dict[str, str] = {}
    shared_types: dict[str, DeclaredType] = {}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise MappingError(
                f"{path.name} is a symlink or not a regular file; "
                "mapping files must be regular files"
            )
        raw_bytes = path.read_bytes()
        try:
            data = load_yaml(raw_bytes)
        except yaml.YAMLError as error:
            raise MappingError(f"{path.name}: {error}") from error
        if not isinstance(data, dict):
            raise MappingError(f"{path.name} must be a mapping")
        server = data.get("server")
        if not isinstance(server, str) or not server:
            raise MappingError(f"{path.name} needs a server name")
        if server in servers_seen:
            raise MappingError(f"duplicate server mapping: {server}")
        servers_seen.add(server)
        types = _parse_types(
            data.get("types"), f"{path.name}.types", declared_by, path.name
        )
        shared_types.update(types)
        loaded.append((path, raw_bytes, data, server, types))
    servers: dict[str, ServerMapping] = {}
    producers: dict[str, str] = {}
    for path, raw_bytes, data, server, types in loaded:
        tools_raw = data.get("tools") or {}
        if not isinstance(tools_raw, dict):
            raise MappingError(f"{path.name}.tools must be a mapping")
        tools: dict[str, tuple[ToolSpec, ...]] = {}
        for name, raw in tools_raw.items():
            # A tool is one spec or a list of variants chosen per record by
            # their ``when``; variants must share source and each so the
            # records all come from the same envelope slice.
            if isinstance(raw, list):
                specs = tuple(
                    _parse_tool(f"tools.{name}[{index}]", item, shared_types)
                    for index, item in enumerate(raw)
                )
            else:
                specs = (_parse_tool(f"tools.{name}", raw, shared_types),)
            if not specs:
                raise MappingError(f"tools.{name} must have at least one mapping")
            for spec in specs[1:]:
                if (spec.source, spec.each) != (specs[0].source, specs[0].each):
                    raise MappingError(
                        f"tools.{name}: variants must share source and each"
                    )
            tools[name] = specs
        joins_raw = data.get("joins") or []
        if not isinstance(joins_raw, list):
            raise MappingError(f"{path.name}.joins must be a list")
        joins = tuple(
            _parse_join(raw, index, shared_types) for index, raw in enumerate(joins_raw)
        )
        read_tools = _tool_names(data.get("read_tools"), f"{path.name}.read_tools")
        write_tools = _tool_names(data.get("write_tools"), f"{path.name}.write_tools")
        if read_tools & write_tools:
            raise MappingError(
                f"{path.name}: a tool cannot be in both read_tools and write_tools: "
                + ", ".join(sorted(read_tools & write_tools))
            )
        for spec_group in tools.values():
            for spec in spec_group:
                producers.setdefault(spec.node, server)
                for edge in spec.edges:
                    producers.setdefault(edge.to_label, server)
        for name in types:
            producers.setdefault(name, server)
        servers[server] = ServerMapping(
            server=server,
            tools=tools,
            joins=joins,
            revision=hashlib.sha256(raw_bytes).hexdigest()[:12],
            types=types,
            read_tools=read_tools,
            write_tools=write_tools,
        )
    return MappingSet(servers=servers, producers=producers)


@dataclass(frozen=True)
class DanglingJoin:
    rule: str
    node_label: str
    node_key: str
    missing_label: str
    missing_value: str
    produced_by: str
    identity: JoinIdentity | None = None


@dataclass(frozen=True)
class MappedEdge:
    type: str
    from_label: str
    from_key: str
    to_label: str
    to_key: str


@dataclass
class MapResult:
    server: str
    tool: str
    call_id: str
    nodes: list[tuple[str, str]] = field(default_factory=list)
    edges: list[MappedEdge] = field(default_factory=list)
    tool_call_written: bool = False
    empty_result: bool = False
    skipped_secrets: int = 0


class Mapper:
    """One mapper per proxy process, writing into one ``SessionGraph``.

    ``repositories`` (config-lineage design) maps ``owner/name`` (lowercased)
    to its role ("app" or "config"): a mapped record that names a repository
    outside the set is not written to the graph. Empty means no pin and every
    repository maps. Old evidence that cannot show its repository is kept as-is;
    ``fix_scope`` refuses it instead.
    """

    def __init__(
        self,
        graph: SessionGraph,
        mappings: MappingSet,
        *,
        node_cap: int = 500,
        repositories: Mapping[str, str] | None = None,
        registries: Mapping[str, str] | None = None,
    ) -> None:
        if node_cap < 1:
            raise ValueError("node_cap must be positive")
        self.graph = graph
        self.mappings = mappings
        self.node_cap = node_cap
        self.repositories: dict[str, str] = {
            name.lower(): role for name, role in (repositories or {}).items()
        }
        self.registries: dict[str, str] = {}
        for server_name, raw_host in (registries or {}).items():
            normalized = normalize_registry_host(raw_host)
            if normalized is None:
                raise ValueError(f"invalid registry host for {server_name!r}")
            self.registries[server_name] = normalized
        # Repository provenance for the qualified keys comes only from the
        # reviewed GitHub server's call arguments (design §2; review blocker
        # 1). The server's identity is the mapping's producer of PullRequest
        # records — the same convention as fix_scope's repository server. A
        # record of any other server gets no repository and no qualified key.
        self.repo_source = self.mappings.producers.get("PullRequest")
        self._call_repo: str | None = None
        self._call_registry: str | None = None
        self.truncated = False
        self._known_nodes: set[tuple[str, str]] = set()
        self._node_props: dict[tuple[str, str], dict[str, Any]] = {}
        self._join_rules = [
            rule for mapping in mappings.servers.values() for rule in mapping.joins
        ]
        # Every declared type across the files; collisions are refused at load.
        self._declared = {
            name: declared
            for mapping in mappings.servers.values()
            for name, declared in mapping.types.items()
        }
        self._join_index: dict[JoinIdentity, dict[str, dict[str, set[str]]]] = {
            rule.identity: {"from": {}, "to": {}} for rule in self._join_rules
        }
        self._matched_pairs: set[tuple[JoinIdentity, str, str, str, str]] = set()
        self._join_edges_written: set[
            tuple[tuple[JoinIdentity, str, str, str, str], str]
        ] = set()
        self._matched: Counter[JoinIdentity] = Counter()
        self._dangling: list[DanglingJoin] = []
        self._current_edges: list[MappedEdge] = []
        self._current_tool_call: str | None = None

    @classmethod
    def from_directory(
        cls,
        graph: SessionGraph,
        directory: str | Path,
        *,
        node_cap: int = 500,
        repositories: Mapping[str, str] | None = None,
        registries: Mapping[str, str] | None = None,
    ) -> "Mapper":
        return cls(
            graph,
            load_mappings(directory),
            node_cap=node_cap,
            repositories=repositories,
            registries=registries,
        )

    @property
    def node_count(self) -> int:
        return len(self._known_nodes)

    def dangling(self) -> list[DanglingJoin]:
        return list(self._dangling)

    def join_stats(self) -> dict[str, dict[str, int]]:
        """Counts per rule text; rules that share their text (same fields but
        different edge types) are summed under that text."""
        stats: dict[str, dict[str, int]] = {}
        for rule in self._join_rules:
            entry = stats.setdefault(rule.key, {"matched": 0, "dangling": 0})
            entry["matched"] += self._matched[rule.identity]
        for dangling in self._dangling:
            entry = stats.setdefault(dangling.rule, {"matched": 0, "dangling": 0})
            entry["dangling"] += 1
        return stats

    def map_call(
        self,
        server: str,
        tool: str,
        payload: Any,
        *,
        call_id: str,
        called_at: str,
        gateway: str | None = None,
        args: Mapping[str, Any] | None = None,
    ) -> MapResult:
        result = MapResult(server=server, tool=tool, call_id=call_id)
        self._call_repo = _repo_from_args(args) if server == self.repo_source else None
        self._call_registry = self.registries.get(server)
        found = self.mappings.tool(server, tool)
        if found is None:
            return result
        mapping, specs = found
        payload = parse_payload(payload)
        try:
            payload, skipped = _strip_secrets(payload)
        except TOO_DEEP:
            return result
        result.skipped_secrets = skipped
        self._current_edges = []
        self._current_tool_call = None
        observed: set[tuple[str, str]] = set()
        seen_nodes: set[tuple[str, str]] = set()
        root_props_by_variant = [
            self._props_for(payload, spec.root_props, None) if spec.root_props else {}
            for spec in specs
        ]

        records = [] if payload is _DROP else resolve_each(payload, specs[0].each)
        # A mapped call that legitimately returns no records still writes its
        # ToolCall. Unmapped tools, malformed results and Secret-only results
        # write nothing.
        empty_accepted = (
            not records and skipped == 0 and isinstance(payload, (list, dict))
        )
        result.empty_result = empty_accepted
        if empty_accepted:
            self._ensure_tool_call(mapping, tool, call_id, called_at, gateway)

        for record in records:
            if not isinstance(record, dict):
                continue
            # Reserved metadata must replace upstream-supplied values.
            record = {**record, "@called_at": called_at, "@registry": self._call_registry}
            variant = next(
                (i for i, spec in enumerate(specs) if spec.matches(record)), None
            )
            if variant is None:
                continue  # no ``when`` matched this record
            spec = specs[variant]
            root_props = root_props_by_variant[variant]
            primary_props = {**root_props, **self._props_for(record, spec.props, spec.time)}
            if spec.node == "Pod":
                # Container status and owner reference are one observation;
                # absent fields must delete stale values, so an orphaned read
                # cannot keep a previous owner's action target alive.
                for name, path in spec.props.items():
                    if path.startswith((
                        "status.containerStatuses[0].",
                        "metadata.ownerReferences[0].",
                        'metadata.labels["pod-template-hash"]',
                    )):
                        primary_props.setdefault(name, None)
            if spec.time_meaning and "time" in primary_props:
                primary_props["time_meaning"] = spec.time_meaning
            if spec.node in _REPO_KEY_SEPARATORS:
                # Repository-qualified identity: the call's owner/repo is the
                # record's repository. Without one there is no qualified key,
                # so the record is not written; a result that names another
                # repository than its call is dropped (fail closed).
                if self._call_repo is None:
                    continue
                named = primary_props.get("repo")
                if named is not None and str(named).lower() != self._call_repo:
                    continue
                primary_props = {**primary_props, "repo": self._call_repo}
            named = primary_props.get("repo")
            if (
                self.repositories
                and named is not None
                and str(named).lower() not in self.repositories
            ):
                continue  # a record from a repository outside the configured set
            primary_keys = self._keys_for(record, spec.key, spec.node)
            if len(primary_keys) != 1:
                continue
            primary_key = primary_keys[0]
            if not self._ensure_tool_call(mapping, tool, call_id, called_at, gateway):
                break
            if not self._accept_node(
                spec.node, primary_key, primary_props, call_id, observed
            ):
                if self.truncated:
                    break
                continue
            seen_nodes.add((spec.node, primary_key))

            for edge in spec.edges:
                edge_props = self._props_for(record, edge.props, edge.time)
                if edge.to_label in _REPO_KEY_SEPARATORS and self._call_repo is not None:
                    edge_props = {**edge_props, "repo": self._call_repo}
                for target_key in self._keys_for(record, edge.key, edge.to_label):
                    if not self._accept_node(
                        edge.to_label, target_key, edge_props, call_id, observed
                    ):
                        if self.truncated:
                            break
                        continue
                    self.graph.upsert_edge(
                        spec.node,
                        primary_key,
                        edge.to_label,
                        target_key,
                        edge.type,
                        call_id,
                        rule=(
                            f"{mapping.server}/{tool}:"
                            f"{spec.node}-[{edge.type}]->({edge.to_label})"
                        ),
                        basis="record",
                        match="same-record",
                    )
                    self._current_edges.append(
                        MappedEdge(
                            type=edge.type,
                            from_label=spec.node,
                            from_key=primary_key,
                            to_label=edge.to_label,
                            to_key=target_key,
                        )
                    )
                    seen_nodes.add((edge.to_label, target_key))
                if self.truncated:
                    break
            if self.truncated:
                break

        result.nodes = sorted(seen_nodes)
        result.edges = list(self._current_edges)
        result.tool_call_written = self._current_tool_call is not None
        return result

    # ponytail: refused calls get at most this many graph nodes per session,
    # so a burst of refused writes cannot fill the node cap; the ledger keeps
    # every refusal.
    REFUSED_NODE_LIMIT = 50

    def record_refused_call(
        self, call_id: str, server: str | None, tool: str | None, called_at: str, reason: str,
        *, gateway: str | None = None,
    ) -> bool:
        """A ToolCall node with ``refused: true`` for a write the proxy refused."""
        refused = getattr(self, "_refused_nodes", 0)
        if refused >= self.REFUSED_NODE_LIMIT or len(self._known_nodes) >= self.node_cap:
            return False
        mapping = self.mappings.servers.get(server or "")
        self.graph.upsert_node(
            "ToolCall",
            call_id,
            {
                "call_id": call_id,
                "src_server": server or "unknown",
                "src_tool": tool or "unknown",
                "called_at": called_at,
                "mapping_rev": mapping.revision if mapping else "",
                "refused": True,
                "reason_class": reason,
                **({"src_gateway": gateway} if gateway else {}),
            },
        )
        self._known_nodes.add(("ToolCall", call_id))
        self._refused_nodes = refused + 1
        return True

    def _ensure_tool_call(
        self,
        mapping: ServerMapping,
        tool: str,
        call_id: str,
        called_at: str,
        gateway: str | None = None,
    ) -> bool:
        if self._current_tool_call is not None:
            return True
        node = ("ToolCall", call_id)
        if node not in self._known_nodes and len(self._known_nodes) >= self.node_cap:
            self.truncated = True
            return False
        self.graph.upsert_tool_call(
            call_id,
            src_server=mapping.server,
            src_tool=tool,
            called_at=called_at,
            mapping_rev=mapping.revision,
            src_gateway=gateway,
        )
        self._known_nodes.add(node)
        self._current_tool_call = call_id
        return True

    def _accept_node(
        self,
        label: str,
        key: str,
        props: Mapping[str, Any],
        call_id: str,
        observed: set[tuple[str, str]],
    ) -> bool:
        node = (label, key)
        if node not in self._known_nodes:
            if len(self._known_nodes) >= self.node_cap:
                self.truncated = True
                return False
            self._known_nodes.add(node)
        # A declared type's time meaning fills in where the tool mapping left
        # it open; the viewer card reads it from the node's properties.
        declared = self._declared.get(label)
        if (
            declared
            and declared.time_meaning
            and "time" in props
            and "time_meaning" not in props
        ):
            props = {**props, "time_meaning": declared.time_meaning}
        self.graph.upsert_node(label, key, props)
        merged = {
            name: value for name, value in {**self._node_props.get(node, {}), **props}.items()
            if value is not None
        }
        self._node_props[node] = merged
        self._index_and_join(label, key, merged, call_id)
        if node not in observed:
            self.graph.observe(call_id, label, key)
            observed.add(node)
        return True

    def _keys_for(
        self, record: Mapping[str, Any], paths: tuple[str, ...], label: str | None = None
    ) -> list[str]:
        resolved = [resolve_all(record, path) for path in paths]
        if any(not values for values in resolved):
            return []
        size = max(len(values) for values in resolved)
        if any(len(values) not in (1, size) for values in resolved):
            return []
        keys: list[str] = []
        for index in range(size):
            parts: list[str] = []
            for values in resolved:
                value = values[0] if len(values) == 1 else values[index]
                scalar = _scalar(value)
                if scalar is None or _has_redaction_marker(str(scalar)):
                    parts = []
                    break
                parts.append(str(scalar))
            if parts:
                keys.append(_KEY_SEPARATOR.join(parts))
        return self._qualified_keys(label, keys)

    def _qualified_keys(self, label: str | None, keys: list[str]) -> list[str]:
        """Repository-qualified identity: Commit "owner/repo@sha" and
        PullRequest "owner/repo#number", from the call's owner/repo. Without
        one the record has no qualified key and is not written (design §2)."""
        separator = _REPO_KEY_SEPARATORS.get(label or "")
        if separator is None:
            return keys
        if self._call_repo is None:
            return []
        return [f"{self._call_repo}{separator}{key}" for key in keys]

    def _props_for(
        self,
        record: Mapping[str, Any],
        props: Mapping[str, str],
        time_path: str | None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, path in props.items():
            value = resolve_one(record, path)
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                out[name] = value
            else:
                scalar = _scalar(value)
                if scalar is not None:
                    out[name] = scalar
        if time_path is not None:
            scalar = _scalar(resolve_one(record, time_path))
            if scalar is not None:
                out["time"] = scalar
        return out

    def _join_values(
        self, props: Mapping[str, Any], paths: tuple[str, ...], normalise: tuple[str, ...]
    ) -> list[str]:
        resolved = [resolve_all(props, path) for path in paths]
        if any(not values for values in resolved):
            return []
        size = max(len(values) for values in resolved)
        if any(len(values) not in (1, size) for values in resolved):
            return []
        keys: list[str] = []
        for index in range(size):
            parts: list[str] = []
            for values in resolved:
                scalar = _scalar(values[0] if len(values) == 1 else values[index])
                if scalar is None or _has_redaction_marker(str(scalar)):
                    break
                value = str(scalar)
                ok = True
                for name in normalise:
                    scalar = _scalar(TRANSFORMS[name](value))
                    if scalar is None:
                        ok = False
                        break
                    value = str(scalar)
                if not ok or _has_redaction_marker(value):
                    break
                parts.append(value)
            if len(parts) == len(paths):
                keys.append(_KEY_SEPARATOR.join(parts))
        return keys

    def _index_and_join(
        self,
        label: str,
        key: str,
        props: Mapping[str, Any],
        call_id: str,
    ) -> None:
        for rule in self._join_rules:
            if not self._join_repo_gate(rule, label, props):
                continue
            if label == rule.from_label:
                for value in self._join_values(props, rule.from_paths, rule.normalise):
                    partners = self._join_index[rule.identity]["to"].get(value, set())
                    if partners:
                        for partner in sorted(partners):
                            self._record_join(
                                rule,
                                (label, key),
                                (rule.to_label, partner),
                                value,
                                call_id,
                            )
                    else:
                        self._record_dangling(rule, label, key, rule.to_label, value)
                    self._join_index[rule.identity]["from"].setdefault(value, set()).add(key)
            if label == rule.to_label:
                # MERGED_VIA only links a Commit to a PR with a non-empty
                # merged_at; the merged boolean alone is not evidence, and an
                # open or closed-unmerged PR is not a join target.
                if rule.edge_type == "MERGED_VIA" and not self._has_merge_evidence(
                    props
                ):
                    continue
                for value in self._join_values(props, rule.to_paths, rule.normalise):
                    partners = self._join_index[rule.identity]["from"].get(value, set())
                    if partners:
                        for partner in sorted(partners):
                            self._record_join(
                                rule,
                                (rule.from_label, partner),
                                (label, key),
                                value,
                                call_id,
                            )
                    else:
                        self._record_dangling(rule, label, key, rule.from_label, value)
                    self._join_index[rule.identity]["to"].setdefault(value, set()).add(key)

    def _join_repo_gate(
        self, rule: JoinRule, label: str, props: Mapping[str, Any]
    ) -> bool:
        """Repository-role gates. SYNCED_FROM
        (Application.sync_revision -> Commit) matches only repositories with
        the configured "config" role and only an exact full SHA (40 hex,
        case-normalised) on both sides; the ImageTag -> Commit SHA join matches
        only non-config commits (app-role when roles are configured, every
        commit when none are)."""
        if rule.edge_type == "SYNCED_FROM":
            repo_name = rule.from_paths[0] if label == rule.from_label else rule.to_paths[0]
            rev_name = rule.from_paths[-1] if label == rule.from_label else rule.to_paths[-1]
            revision = props.get(rev_name)
            return (
                self.repositories.get(str(props.get(repo_name, "")).lower()) == "config"
                and isinstance(revision, str)
                and _FULL_SHA_RE.fullmatch(revision.lower()) is not None
            )
        if rule.edge_type == "BUILT_FROM" and label == "Commit":
            return self.repositories.get(str(props.get("repo", "")).lower()) != "config"
        return True

    def join_can_match(self, rule: JoinRule) -> bool:
        """Whether a role-gated join can match at all in this session. The
        partial route's type distances use only joinable type pairs, so a join
        that can never fire here (SYNCED_FROM without a configured config
        repository) must not shape them."""
        if rule.edge_type == "SYNCED_FROM":
            return any(role == "config" for role in self.repositories.values())
        return True

    @staticmethod
    def _has_merge_evidence(props: Mapping[str, Any]) -> bool:
        merged_at = props.get("merged_at")
        return isinstance(merged_at, str) and bool(merged_at)

    def _record_join(
        self,
        rule: JoinRule,
        from_node: tuple[str, str],
        to_node: tuple[str, str],
        value: str,
        call_id: str,
    ) -> None:
        from_label, from_key = from_node
        to_label, to_key = to_node
        pair = (rule.identity, from_label, from_key, to_label, to_key)
        if pair not in self._matched_pairs:
            self._matched_pairs.add(pair)
            self._matched[rule.identity] += 1
        marker = (pair, call_id)
        if marker not in self._join_edges_written:
            self._join_edges_written.add(marker)
            self.graph.upsert_edge(
                from_label,
                from_key,
                to_label,
                to_key,
                rule.edge_type,
                call_id,
                {"join_key": rule.key, "join_value": value},
                rule=rule.key,
                basis="join",
                match=(
                    "normalised:" + "+".join(rule.normalise)
                    if rule.normalise
                    else "exact"
                ),
            )
            self._current_edges.append(
                MappedEdge(
                    type=rule.edge_type,
                    from_label=from_label,
                    from_key=from_key,
                    to_label=to_label,
                    to_key=to_key,
                )
            )
        self._dangling = [
            entry
            for entry in self._dangling
            if not (entry.identity == rule.identity and entry.missing_value == value)
        ]

    def _record_dangling(
        self,
        rule: JoinRule,
        label: str,
        key: str,
        missing_label: str,
        value: str,
    ) -> None:
        entry = DanglingJoin(
            rule=rule.key,
            identity=rule.identity,
            node_label=label,
            node_key=key,
            missing_label=missing_label,
            missing_value=value,
            produced_by=self.mappings.producers.get(missing_label, "unknown"),
        )
        if entry not in self._dangling:
            self._dangling.append(entry)
