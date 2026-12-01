from __future__ import annotations

from collections.abc import Sequence
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .mapper import (
    TOO_DEEP,
    MappingError,
    _parse_join,
    _parse_path,
    _parse_tool,
    _parse_types,
    _split_expression,
    load_yaml,
)
from .resources import bundled_replay_dir, checkout_replay_dir, resolve_replay_config

Issue = tuple[str, int, str]


@dataclass
class _Document:
    path: Path
    data: dict
    lines: dict[tuple, int] = field(default_factory=dict)

    def issue(self, location: tuple, message: str) -> Issue:
        while location not in self.lines and location:
            location = location[:-1]
        return str(self.path), self.lines.get(location, 1), " ".join(message.split())


class _SourceLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        alias = self.peek_event() if self.check_event(yaml.AliasEvent) else None
        node = super().compose_node(parent, index)
        if alias is not None:
            # Keep the alias occurrence without changing its anchor's source mark.
            node = copy(node)
            node.start_mark = alias.start_mark
        return node


def _read(path: Path, issues: list[Issue]) -> _Document | None:
    try:
        if not path.is_file():
            raise MappingError("file does not exist or is not a regular file")
        text = path.read_text(encoding="utf-8")
        root = yaml.compose(text, Loader=_SourceLoader)
        if not isinstance(root, yaml.MappingNode):
            raise MappingError("file must contain a mapping")
        document = _Document(path, {})
        duplicates: list[tuple[tuple, str, int]] = []
        invalid_keys = False

        def walk(node: yaml.Node, location: tuple, ancestors: set[int]) -> None:
            nonlocal invalid_keys
            if id(node) in ancestors:
                raise MappingError("recursive YAML alias")
            document.lines.setdefault(location, node.start_mark.line + 1)
            ancestors = ancestors | {id(node)}
            if isinstance(node, yaml.MappingNode):
                seen = set()
                for key, value in node.value:
                    if not isinstance(key, yaml.ScalarNode) or key.tag not in {
                        "tag:yaml.org,2002:str", "tag:yaml.org,2002:merge",
                    }:
                        message = "mapping keys must be strings"
                        if isinstance(key, yaml.ScalarNode):
                            message += f"; quote {key.value!r}"
                        issues.append((str(path), key.start_mark.line + 1, message))
                        invalid_keys = True
                        continue
                    name = key.value
                    child = (*location, name)
                    document.lines[child] = key.start_mark.line + 1
                    if name in seen:
                        duplicates.append((location, name, key.start_mark.line + 1))
                    seen.add(name)
                    walk(value, child, ancestors)
            elif isinstance(node, yaml.SequenceNode):
                for index, child in enumerate(node.value):
                    walk(child, (*location, index), ancestors)

        walk(root, (), set())
        if invalid_keys:
            return None
        document.data = load_yaml(text)
        if not isinstance(document.data, dict):
            raise MappingError("file must contain a mapping")
        for location, name, line in duplicates:
            identity = f"{document.data.get('server', '?')}.{name}"
            message = (
                f"duplicate rule id {identity!r}" if location == ("tools",)
                else f"duplicate YAML key {name!r}"
            )
            issues.append((str(path), line, message))
        return document
    except yaml.YAMLError as error:
        mark = getattr(error, "context_mark", None) or getattr(error, "problem_mark", None)
        issues.append((str(path), mark.line + 1 if mark else 1, "invalid YAML"))
    except (OSError, UnicodeError, ValueError, *TOO_DEEP) as error:
        issues.append((str(path), 1, " ".join(str(error).split())))
    return None


def _check_set(inputs: Sequence[str | Path]) -> list[Issue]:
    issues: list[Issue] = []
    paths: dict[Path, Path] = {}
    for value in inputs:
        path = Path(value)
        candidates = sorted({*path.glob("*.yaml"), *path.glob("*.yml")}) if path.is_dir() else [path]
        if not candidates:
            issues.append((str(path), 1, "no mapping files found"))
        for candidate in candidates:
            if candidate.is_symlink():
                issues.append((str(candidate), 1, "mapping must be a regular file, not a symlink"))
            else:
                paths.setdefault(candidate.resolve(), candidate)
    documents = [doc for path in paths.values() if (doc := _read(path, issues)) is not None]
    types = {}
    declared_by = {}
    servers = set()
    for doc in documents:
        server = doc.data.get("server")
        if not isinstance(server, str) or not server:
            issues.append(doc.issue(("server",), "mapping needs a server name"))
        elif server in servers:
            issues.append(doc.issue(("server",), f"duplicate server id {server!r}"))
        else:
            servers.add(server)
        raw_types = doc.data.get("types", {})
        if raw_types is None:
            raw_types = {}
        if not isinstance(raw_types, dict):
            issues.append(doc.issue(("types",), "types must be a mapping"))
            continue
        for name, entry in raw_types.items():
            try:
                types.update(_parse_types({name: entry}, "types", declared_by, str(doc.path)))
            except (ValueError, TypeError) as error:
                issues.append(doc.issue(("types", name), str(error)))

    properties: dict[str, set[str]] = {}
    joins = []
    for doc in documents:
        tools = doc.data.get("tools", {})
        if tools is None:
            tools = {}
        if not isinstance(tools, dict):
            issues.append(doc.issue(("tools",), "tools must be a mapping"))
            tools = {}
        for name, raw in tools.items():
            variants = raw if isinstance(raw, list) else [raw]
            seen_selectors = set()
            first_spec = None
            identity = f"{doc.data.get('server', '?')}.{name}"
            if not variants:
                issues.append(doc.issue(("tools", name), "tool must have at least one mapping"))
            for index, variant in enumerate(variants):
                location = ("tools", name, index) if isinstance(raw, list) else ("tools", name)
                try:
                    spec = _parse_tool(f"tools.{name}", variant, types)
                except (ValueError, TypeError, IndexError) as error:
                    issues.append(doc.issue(location, str(error)))
                    continue
                if first_spec and (spec.source, spec.each) != (first_spec.source, first_spec.each):
                    issues.append(doc.issue(location, "variants must share source and each"))
                first_spec = first_spec or spec
                selector = tuple(sorted(spec.when or ()))
                if selector in seen_selectors:
                    issues.append(doc.issue(location, f"duplicate rule id {identity!r} (same variant selector)"))
                seen_selectors.add(selector)
                produced = set(spec.props) | set(spec.root_props)
                if spec.time:
                    produced.add("time")
                declared = types.get(spec.node)
                if "time" in produced and (spec.time_meaning or (declared and declared.time_meaning)):
                    produced.add("time_meaning")
                if spec.node in {"Commit", "PullRequest"}:
                    # The mapper injects repository provenance from tool arguments.
                    produced.add("repo")
                properties.setdefault(spec.node, set()).update(produced)
                seen_edges = []
                for edge_index, edge in enumerate(spec.edges):
                    edge_location = (*location, "edges", edge_index)
                    if edge in seen_edges:
                        edge_id = f"{identity}:{edge.type} -> {edge.to_label}"
                        issues.append(doc.issue(edge_location, f"duplicate edge id {edge_id!r}"))
                    seen_edges.append(edge)
                    target = properties.setdefault(edge.to_label, set())
                    target.update(edge.props)
                    if edge.time:
                        target.add("time")
                    declared = types.get(edge.to_label)
                    if "time" in target and declared and declared.time_meaning:
                        target.add("time_meaning")
                    if edge.to_label in {"Commit", "PullRequest"}:
                        target.add("repo")
        raw_joins = doc.data.get("joins", [])
        if raw_joins is None:
            raw_joins = []
        if not isinstance(raw_joins, list):
            issues.append(doc.issue(("joins",), "joins must be a list"))
            continue
        for index, raw in enumerate(raw_joins):
            location = ("joins", index)
            try:
                joins.append((doc, location, _parse_join(raw, index, types)))
            except (ValueError, TypeError, IndexError) as error:
                issues.append(doc.issue(location, str(error)))

    for doc in documents:
        raw_types = doc.data.get("types") or {}
        if isinstance(raw_types, dict):
            for name in raw_types:
                if name in types and name not in properties:
                    issues.append(doc.issue(("types", name), f"node type {name!r} has no producer"))
    seen_joins = set()
    for doc, location, join in joins:
        if join.identity in seen_joins:
            issues.append(doc.issue(location, f"duplicate join rule id {join.key!r} ({join.edge_type})"))
        seen_joins.add(join.identity)
        for side, label, paths in (
            ("from", join.from_label, join.from_paths), ("to", join.to_label, join.to_paths),
        ):
            if label not in properties:
                issues.append(doc.issue((*location, side), f"join endpoint type {label!r} has no producer"))
                continue
            for expression in paths:
                try:
                    path, _ = _split_expression(expression)
                    tokens = _parse_path(path)
                except MappingError as error:
                    issues.append(doc.issue((*location, side), str(error)))
                    continue
                if not tokens or tokens[0][0] != "field" or tokens[0][1] not in properties[label] \
                        or any(kind == "field" for kind, _ in tokens[1:]):
                    issues.append(doc.issue(
                        (*location, side),
                        f"join key field {f'{label}.{expression}'!r} is not extracted by any mapping",
                    ))
    return issues


def check_mappings(paths: Sequence[str | Path], *, config: str | Path | None = None) -> int:
    issues: list[Issue] = []
    if paths:
        issues.extend(_check_set(paths))
    else:
        shipped = checkout_replay_dir() or bundled_replay_dir()
        directories = [shipped / "mappings"] if shipped is not None else []
        config_path = Path(config) if config is not None else Path("proxy.yaml")
        try:
            config_path, _ = resolve_replay_config(config)
            document = _read(config_path, issues)
            if document is not None:
                directory = document.data.get("mappings")
                if not isinstance(directory, str) or not directory:
                    issues.append(document.issue(("mappings",), "config needs a mappings directory"))
                else:
                    directories.append(config_path.parent / directory)
        except OSError as error:
            issues.append((str(config_path), 1, " ".join(str(error).split())))
        for directory in dict.fromkeys(path.resolve() for path in directories):
            issues.extend(_check_set([directory]))
    for path, line, message in sorted(set(issues)):
        print(f"{path}:{line}: {message}")
    return 1 if issues else 0
