"""The scope-check GitHub rules for the credential-brokering route
(docs/design/credential-brokering.md, "Checker rules for GitHub tools"). One refusal
test per refused case plus the allowed create_branch -> push_files ->
create_pull_request sequence. Deterministic and with real validation logic:
live checks run against FixtureRepo, an in-memory repository that answers the
reader protocol (default_branch, branch_head, compare, path_modes) from commit
ancestry and tree diffs, so fixtures describe repository states — not canned
verdicts. No real GitHub calls."""

from __future__ import annotations

import json
import re
import stat
import threading
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization

from karto import scope_issuer
from karto.scope_check import (
    GithubApiReader,
    GithubDiffValidator,
    ScopeChecker,
    load_rules,
)

ROOT = Path(__file__).resolve().parents[1]
RULES_FILE = ROOT / "examples" / "scoped-gateway" / "github-scope-rules.yaml"
ISS, AUD = "karto-scope-issuer", "agentgateway"
REPO = "demo/shop"
BRANCH = "fix/scope-1"
# approved_paths is the signed PR's learned FILE set (P1-2: names, not trees).
GRANT = {
    "kind": "PullRequest", "api_version": None, "namespace": None,
    "name": "42", "actions": ["revert_pr"], "repo": REPO,
    "base_branch": "main", "approved_paths": ["src/app.py", "src/lib/a.py", "src/lib/b.py"],
}
CAP_FILES = [f"src/lib/f{i}.py" for i in range(21)]
GRANT_CAP = dict(GRANT, approved_paths=["src/app.py"] + CAP_FILES)


# -- the fixture repository ----------------------------------------------------


class FixtureRepo:
    """A tiny in-memory repository behind the same four-method reader
    protocol as GithubApiReader. compare() derives behind_by/ahead_by from
    commit ancestry and the file list from the merge-base tree diff, with
    GitHub's content-equality rename heuristic, so a test states what
    happened in the repository and the validator reasons over the result.
    add_mode() annotates a tree-entry mode — at every ref, or at one ref's tip
    only, which is how a test gives the fix branch a mode the base does not
    have; an unannotated file is 100644."""

    def __init__(self, default_branch="main"):
        self.default = default_branch
        self.commits: dict[str, tuple[tuple[str, ...], dict[str, str]]] = {}
        self.branches: dict[str, str] = {}
        self.modes: dict[str, str] = {}
        self.ref_modes: dict[str, dict[str, str]] = {}

    def add_commit(self, sha, parents=(), files=None):
        self.commits[sha] = (tuple(parents), dict(files or {}))
        return self

    def add_branch(self, ref, sha):
        self.branches[ref] = sha
        return self

    def add_mode(self, path, mode, ref=None):
        if ref is None:
            self.modes[path] = mode
        else:
            self.ref_modes.setdefault(ref, {})[path] = mode
        return self

    def default_branch(self, repo):
        return self.default

    def branch_head(self, repo, ref):
        return self.branches.get(ref)

    def _tip(self, ref):
        sha = self.branches.get(ref) or (ref if ref in self.commits else None)
        if sha is None:
            raise ValueError(f"fixture repository has no ref {ref}")
        return sha

    def _ancestors(self, sha):
        seen, stack = set(), [sha]
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            stack.extend(self.commits[c][0])
        return seen

    def _merge_base(self, a, b):
        anc_a, anc_b = self._ancestors(a), self._ancestors(b)
        common = anc_a & anc_b
        for c in sorted(common):
            if not any(c != d and c in self._ancestors(d) for d in common):
                return c
        return None

    def compare(self, repo, base, head):
        base_tip, head_tip = self._tip(base), self._tip(head)
        anc_base, anc_head = self._ancestors(base_tip), self._ancestors(head_tip)
        merge_base = self._merge_base(base_tip, head_tip)
        before = self.commits[merge_base][1] if merge_base else {}
        after = self.commits[head_tip][1]
        removed = {p: c for p, c in before.items() if p not in after}
        added = {p: c for p, c in after.items() if p not in before}
        renames = {}
        for old, content in sorted(removed.items()):
            for new in sorted(added):
                if added[new] == content and new not in renames.values():
                    renames[old] = new
                    break
        rename_target = {old: new for old, new in renames.items()}
        removed_end = set(rename_target)
        files = []
        for p in sorted(set(before) | set(after)):
            if p in rename_target:
                files.append({"filename": rename_target[p], "status": "renamed",
                              "previous_filename": p})
            elif p in removed_end:
                continue
            elif p not in before:
                files.append({"filename": p, "status": "added"})
            elif p not in after:
                files.append({"filename": p, "status": "removed"})
            elif before[p] != after[p]:
                files.append({"filename": p, "status": "modified"})
        return {
            "ahead_by": len(anc_head - anc_base),
            "behind_by": len(anc_base - anc_head),
            "files": files,
        }

    def path_modes(self, repo, ref, paths):
        """The recorded mode of every requested path at ref, None for a path the
        tree does not hold (a new file the push may create)."""
        tip = self._tip(ref)
        tree = self.commits[tip][1]
        return {p: self._mode_at(p, tip) if p in tree else None for p in set(paths)}

    def _mode_at(self, path, tip):
        for ref, per_path in self.ref_modes.items():
            if path in per_path and self._tip(ref) == tip:
                return per_path[path]
        return self.modes.get(path, "100644")


def _base_files():
    return {"src/app.py": "OLD", "src/lib/a.py": "A", "src/lib/b.py": "B",
            "docs/readme.md": "R"}


def _default_repo(cls=FixtureRepo):
    """main at m1; fix/scope-1 branched from m1 with one commit that
    modifies only src/app.py — the diff of the promised allowed sequence."""
    repo = cls(default_branch="main")
    repo.add_commit("m1", files=_base_files())
    repo.add_branch("main", "m1")
    repo.add_commit("c1", parents=("m1",), files={**_base_files(), "src/app.py": "NEW"})
    repo.add_branch(BRANCH, "c1")
    return repo


# -- the scripted transport reader ------------------------------------------------
#
# GithubApiReader with its HTTP transport replaced by a route table, so a test
# drives the REAL mode walker — its entry validation and its per-directory GETs —
# through the checker and counts exactly which routes were read.


_API = "/repos/demo/shop"
_REF_ROUTE = f"{_API}/git/ref/heads/fix%2Fscope-1"
_COMPARE_ROUTE = f"{_API}/compare/main...fix%2Fscope-1"
_DIR = {"path": "src", "type": "tree", "mode": "040000", "sha": "T1"}
_BLOB = {"path": "app.py", "type": "blob", "mode": "100644", "sha": "b1"}


class ScriptedReader(GithubApiReader):
    """The real reader minus the socket: every GET is recorded and answered from
    the table, so an unexpected read fails the test instead of quietly standing
    in as proof that a path does not exist."""

    def __init__(self, routes):
        super().__init__(token="t-scripted")
        self.routes = routes
        self.requested: list[str] = []

    def _get(self, path):
        self.requested.append(path)
        if path not in self.routes:
            raise AssertionError(f"unexpected github read: {path}")
        return self.routes[path]

    @property
    def tree_reads(self):
        return [p for p in self.requested if p.startswith(f"{_API}/git/trees/")]


def _tree(*entries):
    """A complete, non-truncated git-trees body holding exactly these entries."""
    return {"truncated": False, "tree": list(entries)}


def _broken(entry, *, drop=(), **overrides):
    """A copy of a valid tree entry with fields removed or replaced."""
    body = dict(entry)
    for field in drop:
        body.pop(field, None)
    body.update(overrides)
    return body


def _push_routes(trees):
    """Routes answering push_files verification of fix/scope-1 against main,
    where trees maps each treeish (a ref or a directory sha) to its body."""
    routes = {
        _REF_ROUTE: {"object": {"sha": "C1"}},
        _COMPARE_ROUTE: {"ahead_by": 1, "behind_by": 0,
                         "files": [{"filename": "src/app.py", "status": "modified"}]},
    }
    routes.update({f"{_API}/git/trees/{name}": body for name, body in trees.items()})
    return routes


# -- tokens, calls, checker ------------------------------------------------------


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    directory = tmp_path_factory.mktemp("scope-check-github-keys")
    return scope_issuer.keygen(directory)


def _token(keys, *, actions=None, generation=1, exp=None, jti="gh-jti", drop=(), **overrides):
    key_path, jwks_path = keys
    now = int(time.time())
    claims = {
        "iss": ISS, "aud": AUD, "sub": "fixer", "iat": now,
        "exp": now + 600 if exp is None else exp,
        "jti": jti, "scope_id": "scope-1", "run_id": "run-1", "generation": generation,
        "bundle_digest": "d" * 64, "mode": "manual",
        "resources": [], "actions": [dict(GRANT)] if actions is None else actions,
    }
    claims.update(overrides)
    for name in drop:
        claims.pop(name, None)
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    kid = json.loads(jwks_path.read_text())["keys"][0]["kid"]
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": kid})


def _call(tool, arguments):
    return json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }).encode()


def _read(owner="demo", repo="shop", path="src/app.py"):
    return _call("get_file_contents", {"owner": owner, "repo": repo, "path": path})


def _create_branch(branch=BRANCH, from_branch=None):
    args = {"owner": "demo", "repo": "shop", "branch": branch}
    if from_branch is not None:
        args["from_branch"] = from_branch
    return _call("create_branch", args)


def _push(paths, branch=BRANCH):
    files = [{"path": p, "content": "x"} for p in paths]
    return _call("push_files", {"owner": "demo", "repo": "shop", "branch": branch, "files": files})


def _pr(head=BRANCH, base="main"):
    return _call("create_pull_request",
                 {"owner": "demo", "repo": "shop", "title": "fix", "head": head, "base": base})


def _checker(keys, tmp_path, *, repo=None, validator="default", state="github-state.json"):
    """validator="default" wires the real GithubDiffValidator over a fixture
    repo; pass validator=None for the fail-closed test or your own reader."""
    _, jwks_path = keys
    path = tmp_path / "gh" / state if state else None
    if validator == "default":
        validator = GithubDiffValidator(repo if repo is not None else _default_repo())
    return ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE),
                        github_state_file=path, github_validator=validator)


def _recorded(tmp_path, key="run-1/scope-1"):
    state = tmp_path / "gh" / "github-state.json"
    if not state.exists():
        return None
    return json.loads(state.read_text())["scopes"].get(key)


# -- the allowed path --------------------------------------------------------------


def test_allowed_sequence_on_one_token(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    token = _token(keys)
    cases = [_read(), _create_branch(), _create_branch(from_branch="main"),
             _push(["src/app.py", "src/lib/a.py"]), _pr()]
    for body in cases:
        allow, reason, jti, tool = checker.decide(token, body)
        assert allow, reason  # one jti, multi-step: no single-use consumption
    assert jti == "gh-jti" and tool == "create_pull_request"
    # Reads keep working after the PR (the token is not consumed by writes).
    assert checker.decide(token, _read())[0]


def test_only_the_canonical_path_is_forwarded(keys, tmp_path):
    """The checker approves the exact string GitHub receives, so a path that
    only normalizes to an approved file is refused, not forwarded raw."""
    checker = _checker(keys, tmp_path)
    for raw in ("./src/app.py", "src/lib/./b.py", "src/lib/a.py/../a.py",
                "evil/../src/app.py", "src//app.py"):
        allow, reason, _, _ = checker.decide(_token(keys, jti=f"j-{raw}"), _push([raw]))
        assert not allow and "canonical" in reason, (raw, reason)
    allow, reason, _, _ = checker.decide(
        _token(keys), _push(["src/app.py", "src/lib/b.py", "src/lib/a.py"]))
    assert allow, reason


# -- P1-2 regression: a signed filename is never a subtree grant ---------------------


def test_approved_file_is_not_a_directory_grant(keys, tmp_path):
    # Codex reproduction: src/app.py/unapproved.py used to pass the prefix test.
    checker = _checker(keys, tmp_path)
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py/unapproved.py"]))
    assert not allow and "not an approved file" in reason
    # Pushing src/lib itself used to be allowed as a prefix entry (count=1).
    for path in ("src/lib", "src/lib/", "docs"):
        allow, reason, _, _ = checker.decide(_token(keys, jti=f"j-{path}"), _push([path]))
        assert not allow and "not an approved file" in reason, (path, reason)
    # Case differs from the signed name: Git trees are case-sensitive.
    allow, reason, _, _ = checker.decide(_token(keys, jti="j-case"), _push(["src/App.py"]))
    assert not allow and "not an approved file" in reason


def test_files_outside_approved_paths_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    allow, reason, _, _ = checker.decide(_token(keys), _push(["docs/readme.md"]))
    assert not allow and "not an approved file" in reason


# -- P1-3 regressions: trusted base required, writes rooted at it --------------------


def test_scope_without_base_branch_refused_for_every_write(keys, tmp_path):
    # Codex reproduction: a grant missing base_branch used to let
    # create_branch (from_branch omitted) and pushes through to the default.
    no_base = {k: v for k, v in GRANT.items() if k != "base_branch"}
    checker = _checker(keys, tmp_path)
    token = _token(keys, actions=[no_base])
    for body in (_create_branch(), _create_branch(from_branch="main"),
                 _push(["src/app.py"]), _pr()):
        allow, reason, _, _ = checker.decide(token, body)
        assert not allow and "trusted base_branch" in reason, reason


def test_create_branch_omitted_from_branch_requires_verified_default(keys, tmp_path):
    # base_branch=release, live default is main (the Codex reproduction case):
    # the pinned server resolves the omission to main, so it is refused
    # unless the read client verifies the live default equals the base.
    release = dict(GRANT, base_branch="release")
    token = _token(keys, actions=[release])
    repo = FixtureRepo(default_branch="main")
    repo.add_commit("m1", files=_base_files())
    repo.add_branch("main", "m1")
    repo.add_branch("release", "m1")
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(token, _create_branch())
    assert not allow and "default branch" in reason and "release" in reason
    allow, reason, _, _ = checker.decide(token, _create_branch(from_branch="main"))
    assert not allow and "from_branch" in reason
    assert checker.decide(token, _create_branch(from_branch="release"))[0]
    # With a verified release-default repository, omitting from_branch passes.
    repo2 = FixtureRepo(default_branch="release")
    repo2.add_commit("m1", files=_base_files())
    repo2.add_branch("release", "m1")
    checker2 = _checker(keys, tmp_path, repo=repo2, state="state2.json")
    assert checker2.decide(token, _create_branch())[0]


def test_push_to_missing_branch_refused(keys, tmp_path):
    # Codex reproduction: push_files auto-creates a missing branch from the
    # live default upstream; only create_branch may root the branch.
    repo = FixtureRepo(default_branch="main")
    repo.add_commit("m1", files=_base_files())
    repo.add_branch("main", "m1")
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py"]))
    assert not allow and "does not exist" in reason
    assert _recorded(tmp_path) is None  # nothing was recorded


def test_push_to_branch_not_rooted_at_base_refused(keys, tmp_path):
    # The fix branch was cut from develop while main moved on: it is behind
    # the trusted base tip, so neither pushes nor the PR may ride on it.
    repo = FixtureRepo(default_branch="main")
    repo.add_commit("m1", files=_base_files())
    repo.add_commit("d1", parents=("m1",), files={**_base_files(), "docs/readme.md": "D"})
    repo.add_commit("c1", parents=("d1",), files={**_base_files(), "docs/readme.md": "D", "src/app.py": "NEW"})
    repo.add_commit("m2", parents=("m1",), files={**_base_files(), "docs/readme.md": "M"})
    repo.add_branch("main", "m2")
    repo.add_branch("develop", "d1")
    repo.add_branch(BRANCH, "c1")
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py"]))
    assert not allow and "not rooted" in reason
    allow, reason, _, _ = checker.decide(_token(keys, jti="pr"), _pr())
    assert not allow and "not rooted" in reason


# -- P1-1 regressions: the live diff/ancestry validator ------------------------------


def _repo_with_tip(tip_files, *, branch_exists=True):
    """main at m1 plus fix branch with one commit whose tree is tip_files."""
    repo = FixtureRepo(default_branch="main")
    repo.add_commit("m1", files=_base_files())
    repo.add_branch("main", "m1")
    repo.add_commit("c1", parents=("m1",), files=tip_files)
    if branch_exists:
        repo.add_branch(BRANCH, "c1")
    return repo


def test_pr_diff_outside_approved_refused(keys, tmp_path):
    # The fixture branch's diff also touches docs/readme.md, which the signed
    # PR did not approve; push-level path checks cannot see this — only the
    # fetched diff can.
    repo = _repo_with_tip({**_base_files(), "src/app.py": "NEW", "docs/readme.md": "X"})
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys), _pr())
    assert not allow and "outside the approved files" in reason and "docs/readme.md" in reason
    # The refused PR recorded nothing; a clean repo's PR still opens on the
    # same state file.
    assert (_recorded(tmp_path) or {}).get("pr_opened") is not True
    clean = _checker(keys, tmp_path)
    assert clean.decide(_token(keys), _pr())[0]


def test_pr_rename_endpoints_checked(keys, tmp_path):
    # src/app.py -> src/renamed.py (same content): the rename TARGET is
    # outside the approved set, so the PR is refused on the diff.
    approved = dict(GRANT, approved_paths=["src/app.py", "src/renamed.py"])
    repo = _repo_with_tip({k: v for k, v in _base_files().items() if k != "src/app.py"}
                          | {"src/renamed.py": "OLD"})
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys, actions=[approved]), _pr())
    assert allow, reason  # both endpoints are in this scope's approved set
    # Unapproved target: refused naming the file the diff touches.
    checker2 = _checker(keys, tmp_path, repo=repo, state="state2.json")
    allow, reason, _, _ = checker2.decide(_token(keys), _pr())
    assert not allow and "touches src/renamed.py" in reason, reason
    # Unapproved source of an approved-looking target.
    approved_src = dict(GRANT, approved_paths=["src/renamed.py"])
    repo3 = _repo_with_tip({k: v for k, v in _base_files().items() if k != "src/lib/a.py"}
                           | {"src/lib/a2.py": "A"})
    checker3 = _checker(keys, tmp_path, repo=repo3, state="state3.json")
    allow, reason, _, _ = checker3.decide(
        _token(keys, actions=[approved_src], scope_id="scope-1"), _pr())
    assert not allow and ("rename source src/lib/a.py" in reason or "touches src/lib/a2.py" in reason)


def test_pr_diff_over_cap_refused(keys, tmp_path):
    files = dict(_base_files())
    for i in range(21):
        files[f"src/lib/f{i}.py"] = "N"
    repo = _repo_with_tip(files)
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys, actions=[GRANT_CAP]), _pr())
    assert not allow and "over the cap" in reason and "21 files" in reason


def test_pr_with_no_commits_ahead_refused(keys, tmp_path):
    # The branch exists but was just cut at the base: an empty PR.
    repo = FixtureRepo(default_branch="main")
    repo.add_commit("m1", files=_base_files())
    repo.add_branch("main", "m1")
    repo.add_branch(BRANCH, "m1")
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys), _pr())
    assert not allow and "no commits ahead" in reason


def test_pr_branch_missing_refused(keys, tmp_path):
    repo = _repo_with_tip({**_base_files(), "src/app.py": "NEW"}, branch_exists=False)
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys), _pr())
    assert not allow and "does not exist" in reason
    assert _recorded(tmp_path) is None


def test_pr_malformed_compare_refused(keys, tmp_path):
    class NoFilesReader:
        def default_branch(self, repo):
            return "main"

        def branch_head(self, repo, ref):
            return "c1"

        def compare(self, repo, base, head):
            return {"ahead_by": 2, "behind_by": 0}  # the real API always lists files

    checker = _checker(keys, tmp_path, validator=GithubDiffValidator(NoFilesReader()))
    allow, reason, _, _ = checker.decide(_token(keys), _pr())
    assert not allow and "changed-file set" in reason
    assert _recorded(tmp_path) is None


def test_unreachable_read_client_fails_closed(keys, tmp_path):
    class DownReader:
        def default_branch(self, repo):
            raise ConnectionError("api unreachable")

        def branch_head(self, repo, ref):
            raise ConnectionError("api unreachable")

        def compare(self, repo, base, head):
            raise ConnectionError("api unreachable")

    checker = _checker(keys, tmp_path, validator=GithubDiffValidator(DownReader()))
    token = _token(keys)
    for body, label in ((_create_branch(), "default-branch check"),
                        (_push(["src/app.py"]), "branch and file-mode verification"),
                        (_pr(), "diff verification")):
        allow, reason, _, _ = checker.decide(token, body)
        assert not allow and label in reason, (label, reason)
    assert _recorded(tmp_path) is None


def test_writes_without_wired_validator_fail_closed(keys, tmp_path):
    checker = _checker(keys, tmp_path, validator=None)
    token = _token(keys)
    for body in (_create_branch(), _push(["src/app.py"]), _pr()):
        allow, reason, _, _ = checker.decide(token, body)
        assert not allow and ("not wired" in reason or "no repository-read client" in reason), reason


# -- refused: repository / grant problems ----------------------------------------------


def test_other_repository_refused_for_every_tool(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    token = _token(keys)
    for body in (_read(repo="other"), _read(owner="other"),
                 _call("create_branch", {"owner": "other", "repo": "shop", "branch": BRANCH}),
                 _call("push_files", {"owner": "demo", "repo": "other", "branch": BRANCH,
                                      "files": [{"path": "src/app.py", "content": "x"}]}),
                 _call("create_pull_request", {"owner": "evil", "repo": "corp",
                                               "title": "t", "head": BRANCH, "base": "main"})):
        allow, reason, _, _ = checker.decide(token, body)
        assert not allow and "approved repository" in reason, reason


def test_ambiguous_repositories_refused(keys, tmp_path):
    actions = [dict(GRANT), dict(GRANT, name="43", repo="demo/other")]
    allow, reason, _, _ = _checker(keys, tmp_path).decide(
        _token(keys, actions=actions), _read())
    assert not allow and "repositories" in reason


def test_no_approved_repo_grant_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    for actions in (
        [],                                                        # reads-only scope
        [{**GRANT, "actions": []}],                                # revert_pr not approved
        [{k: v for k, v in GRANT.items() if k != "repo"}],         # repo missing
        [{**GRANT, "repo": ""}],                                   # repo empty
        [{**GRANT, "kind": "Deployment"}],                         # not a GitHub entry
    ):
        allow, reason, _, _ = checker.decide(_token(keys, actions=actions), _read())
        assert not allow and "approves no repository" in reason, reason


# -- refused: branch rules ---------------------------------------------------------------


def test_write_to_main_or_other_branch_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    token = _token(keys)
    for body in (_create_branch(branch="main"), _create_branch(branch="fix/other-scope"),
                 _push(["src/app.py"], branch="main"), _push(["src/app.py"], branch="editable")):
        allow, reason, _, _ = checker.decide(token, body)
        assert not allow and f"is not {BRANCH}" in reason, reason
    for body in (_pr(head="main"), _pr(base="dev")):
        allow, reason, _, _ = checker.decide(token, body)
        assert not allow, reason
    assert (_recorded(tmp_path) or {}).get("pr_opened") is not True


def test_unapproved_from_branch_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    allow, reason, _, _ = checker.decide(_token(keys), _create_branch(from_branch="develop"))
    assert not allow and "from_branch" in reason
    assert checker.decide(_token(keys), _create_branch(from_branch="main"))[0]


# -- refused: paths ------------------------------------------------------------------------


def test_path_traversal_and_absolute_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    for bad in ("../outside.py", "src/../../outside.py", "/etc/passwd", "", 42, None):
        allow, reason, _, _ = checker.decide(_token(keys, generation=7), _push([bad]))
        assert not allow, (bad, reason)


def test_github_dir_escape_after_normalization_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    for bad in (".github/workflows/ci.yml", "./.github/workflows/ci.yml",
                "src/../.github/secret", ".github"):
        allow, reason, _, _ = checker.decide(_token(keys), _push([bad]))
        assert not allow and ".github" in reason, (bad, reason)
    allow, reason, _, _ = checker.decide(
        _token(keys), _push(["src/app.py", "src/lib/../../.github/x"]))
    assert not allow and ".github" in reason
    assert (_recorded(tmp_path) or {}).get("files", []) == []


def test_empty_files_list_refused(keys, tmp_path):
    allow, reason, _, _ = _checker(keys, tmp_path).decide(
        _token(keys), _call("push_files",
                            {"owner": "demo", "repo": "shop", "branch": BRANCH, "files": []}))
    assert not allow and "non-empty" in reason


# -- refused: push_files would reset a file mode -----------------------------------------
#
# github-mcp-server v2.2.0 builds its Git tree with a hard-coded 100644 mode on
# every entry (pkg/github/repositories.go:1729), so a push onto an existing
# executable or symlink is a silent mode change riding along in the PR.


def test_push_over_executable_refused(keys, tmp_path):
    repo = _default_repo().add_mode("src/app.py", "100755")
    checker = _checker(keys, tmp_path, repo=repo)
    # A clean file alongside the executable saves nothing: the whole push is
    # refused, naming the path whose mode would go.
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/lib/b.py", "src/app.py"]))
    assert not allow, reason
    assert "push_files would reset src/app.py from 100755 to 100644" in reason, reason
    assert "src/lib/b.py" not in reason
    assert _recorded(tmp_path) is None  # refused before the gate spends the cap


def test_push_over_symlink_refused(keys, tmp_path):
    repo = _default_repo().add_mode("src/lib/a.py", "120000")
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/lib/a.py"]))
    assert not allow, reason
    assert "push_files would reset src/lib/a.py from 120000 to 100644" in reason


def test_push_existing_plain_blob_allowed(keys, tmp_path):
    repo = _default_repo().add_mode("src/app.py", "100644")
    allow, reason, _, _ = _checker(keys, tmp_path, repo=repo).decide(
        _token(keys), _push(["src/app.py", "src/lib/b.py"]))
    assert allow, reason


def test_push_new_file_allowed(keys, tmp_path):
    # A path the base tree does not hold has no mode for the push to reset.
    allow, reason, _, _ = _checker(keys, tmp_path).decide(
        _token(keys, actions=[GRANT_CAP]), _push(["src/app.py", "src/lib/f0.py"]))
    assert allow, reason


def test_push_unreachable_mode_read_refused(keys, tmp_path):
    # Fail closed like every other live check: a tree that cannot be read
    # proves nothing, and an unproven push is a refused push.
    class BlindModes(FixtureRepo):
        def path_modes(self, repo, ref, paths):
            raise ConnectionError("api unreachable")

    checker = _checker(keys, tmp_path, repo=_default_repo(BlindModes))
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py"]))
    assert not allow and "branch and file-mode verification failed (ConnectionError)" in reason, reason
    assert _recorded(tmp_path) is None


# -- refused: the destination tree differs from the signed base (PR #90 review P2) ---------
#
# push_files builds its new tree from the CURRENT head of the target branch, so
# the signed base is not the destination: a human chmod, another writer or a fix
# branch reused across attempts can hold an executable where the base holds a
# plain blob, and the push resets that mode inside the PR.


def test_push_over_destination_head_executable_refused(keys, tmp_path):
    repo = _default_repo().add_mode("src/app.py", "100644", ref="main")
    repo.add_mode("src/app.py", "100755", ref=BRANCH)
    checker = _checker(keys, tmp_path, repo=repo)
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py"]))
    assert not allow, reason
    assert "push_files would reset src/app.py from 100755 to 100644" in reason, reason
    assert "at c1" in reason  # names the destination head, not the base
    assert _recorded(tmp_path) is None


def test_push_after_destination_mode_change_refused(keys, tmp_path):
    # The first push is clean on both trees. Then a commit lands on the fix
    # branch making another approved path executable while main still holds it
    # as a plain blob, so only the destination lookup can see the change.
    repo = _default_repo()
    checker = _checker(keys, tmp_path, repo=repo)
    assert checker.decide(_token(keys), _push(["src/app.py"]))[0]
    repo.add_commit("c2", parents=("c1",), files={**_base_files(), "src/app.py": "NEW2"})
    repo.add_branch(BRANCH, "c2")
    repo.add_mode("src/lib/a.py", "100755", ref="c2")
    allow, reason, _, _ = checker.decide(
        _token(keys, jti="second"), _push(["src/lib/a.py"]))
    assert not allow, reason
    assert "reset src/lib/a.py from 100755 to 100644 at c2" in reason, reason
    assert _recorded(tmp_path)["files"] == ["src/app.py"]


# -- refused: a malformed tree listing proves nothing (PR #90 review P2) -------------------
#
# Only a complete listing whose entries are all well-formed proves that a path
# is absent. Before this, an entry missing its type, or a bare null in the
# listing, read as "no such file" and the push over a real executable was
# allowed — with no exception for the fail-closed handler to catch.


def test_reader_walks_valid_entry_types():
    # The table the walker accepts: what is well-formed stays evidence, and a
    # blob or a gitlink occupying a parent segment proves absence without being
    # followed into a subtree it does not have.
    reader = ScriptedReader(_push_routes({
        "mixed": _tree(
            _DIR,
            {"path": "build.sh", "type": "blob", "mode": "100755", "sha": "b2"},
            {"path": "link", "type": "blob", "mode": "120000", "sha": "l1"},
            {"path": "vendor", "type": "commit", "mode": "160000", "sha": "v1"},
            {"path": "plain", "type": "blob", "mode": "100644", "sha": "b3"},
        ),
        "T1": _tree(_broken(_BLOB, path="nested.py")),
    }))
    assert reader.path_modes(REPO, "mixed", [
        "build.sh", "link", "vendor", "plain", "gone.py",
        "src/nested.py", "plain/deeper.py", "vendor/inside.py",
    ]) == {
        "build.sh": "100755", "link": "120000", "vendor": "160000",
        "plain": "100644", "gone.py": None, "src/nested.py": "100644",
        "plain/deeper.py": None, "vendor/inside.py": None,
    }


_MALFORMED_ENTRIES = [
    pytest.param(None, "is not an object", id="null-entry"),
    pytest.param("src", "is not an object", id="string-entry"),
    pytest.param(_broken(_DIR, drop=("path",)), "carries no valid path", id="no-path"),
    pytest.param(_broken(_DIR, drop=("type",)), "carries no valid type", id="no-type"),
    pytest.param(_broken(_DIR, drop=("mode",)), "carries no valid mode", id="no-mode"),
    pytest.param(_broken(_DIR, drop=("sha",)), "carries no valid sha", id="no-sha"),
    pytest.param(_broken(_DIR, mode=""), "carries no valid mode", id="empty-mode"),
    pytest.param(_broken(_DIR, type="Tree"), "is type Tree in mode", id="capitalized-type"),
    pytest.param(_broken(_DIR, type="blob"), "is type blob in mode 040000", id="dir-mode-as-blob"),
    pytest.param(_broken(_BLOB, mode="040000"), "is type blob in mode 040000", id="dir-mode-on-leaf"),
    pytest.param(_broken(_BLOB, type="commit"), "is type commit in mode 100644", id="gitlink-mode"),
    pytest.param(_broken(_BLOB, type="symlink"), "is type symlink", id="unknown-type"),
]


@pytest.mark.parametrize("entry, fragment", _MALFORMED_ENTRIES)
def test_reader_refuses_malformed_tree_entries(entry, fragment):
    # src/app.py must never come back as None (a new file) from a listing the
    # walker cannot read, whatever the malformed entry's own name is.
    reader = ScriptedReader(_push_routes({
        "main": _tree(entry),
        "T1": _tree(_BLOB),
        "C1": _tree(_DIR),
    }))
    with pytest.raises(ValueError, match=re.escape(fragment)):
        reader.path_modes(REPO, "main", ["src/app.py"])


@pytest.mark.parametrize("trees", [
    pytest.param({"main": _tree(None), "C1": _tree(_DIR)}, id="null-entry-on-base"),
    pytest.param({"main": _tree(_broken(_DIR, drop=("type",))), "C1": _tree(_DIR)},
                 id="ancestor-without-type"),
    pytest.param({"main": _tree(_DIR), "T1": _tree(_BLOB), "C1": _tree(None)},
                 id="malformed-at-destination-head"),
])
def test_push_malformed_tree_listing_refused(keys, tmp_path, trees):
    # The review's reproductions through the real checker and the real mode
    # walker: each used to answer "that path is new" and allow the push.
    checker = _checker(keys, tmp_path,
                       validator=GithubDiffValidator(ScriptedReader(_push_routes(trees))))
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py"]))
    assert not allow, reason
    assert "branch and file-mode verification failed (ValueError)" in reason, reason
    assert _recorded(tmp_path) is None


def test_push_absent_path_in_wellformed_listing_allowed(keys, tmp_path):
    # The other side of the rule, so the fix is not "deny everything": complete
    # listings of valid entries that do not hold the name prove a new file.
    reader = ScriptedReader(_push_routes({
        "main": _tree(_DIR),
        "T1": _tree(_broken(_BLOB, path="other.py")),
        "C1": _tree(_DIR),
    }))
    checker = _checker(keys, tmp_path, validator=GithubDiffValidator(reader))
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py"]))
    assert allow, reason
    # Both trees are walked — base and destination head — directory by directory.
    assert reader.tree_reads == [
        f"{_API}/git/trees/main", f"{_API}/git/trees/T1",
        f"{_API}/git/trees/C1", f"{_API}/git/trees/T1",
    ]
    assert _recorded(tmp_path)["files"] == ["src/app.py"]


# -- refused: cumulative push cap ------------------------------------------------------------


def test_cumulative_cap_across_pushes(keys, tmp_path):
    checker = _checker(keys, tmp_path, repo=_repo_with_tip(
        {**_base_files(), "src/app.py": "NEW", **{p: "N" for p in CAP_FILES}}))
    token = _token(keys, actions=[GRANT_CAP])
    assert checker.decide(token, _push(CAP_FILES[:15]))[0]
    allow, reason, _, _ = checker.decide(token, _push(CAP_FILES[15:21]))
    assert not allow and "21 unique files" in reason and "cap of 20" in reason
    # Re-pushing already-counted files adds nothing and stays allowed.
    assert checker.decide(token, _push(CAP_FILES[:5]))[0]
    # Five more land exactly on the cap; one more crosses it.
    assert checker.decide(token, _push(CAP_FILES[15:20]))[0]
    allow, reason, _, _ = checker.decide(token, _push([CAP_FILES[20]]))
    assert not allow and "21 unique files" in reason


def test_oversized_push_refused_before_any_tree_read(keys, tmp_path):
    # PR #90 review P2: 100 approved files in 100 directories used to cost 101
    # tree GETs before the cap got to refuse them. A push over the per-call cap
    # is decidable from the request alone, so it must read nothing at all.
    paths = [f"src/d{i}/f.py" for i in range(100)]
    grant = dict(GRANT, approved_paths=paths)
    reader = ScriptedReader(_push_routes({"main": _tree(_BLOB), "C1": _tree(_BLOB)}))
    checker = _checker(keys, tmp_path, validator=GithubDiffValidator(reader))
    allow, reason, _, _ = checker.decide(_token(keys, actions=[grant]), _push(paths))
    assert not allow and "100 files in one push exceeds the cap of 20" in reason, reason
    assert reader.requested == []
    assert _recorded(tmp_path) is None


def test_cumulative_cap_preflight_refused_before_tree_reads(keys, tmp_path):
    # A scope that has already spent its 20 files is refused off the recorded
    # state rather than off a fresh tree walk; the gate under the state lock
    # stays the authority, it just no longer gets reached.
    state = tmp_path / "gh" / "github-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.parent.chmod(0o700)
    state.write_text(json.dumps({"scopes": {"run-1/scope-1": {
        "generation": 1, "files": sorted(CAP_FILES[:20]), "pr_opened": False}}}))
    state.chmod(0o600)
    reader = ScriptedReader(_push_routes({"main": _tree(_DIR), "C1": _tree(_DIR)}))
    checker = _checker(keys, tmp_path, validator=GithubDiffValidator(reader))
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py"]))
    assert not allow and "21 unique files" in reason and "cap of 20" in reason, reason
    assert reader.requested == []
    assert _recorded(tmp_path)["files"] == sorted(CAP_FILES[:20])


# -- refused: expired and wrong-generation tokens ----------------------------------------------


def test_expired_token_refused(keys, tmp_path):
    allow, reason, _, _ = _checker(keys, tmp_path).decide(
        _token(keys, exp=int(time.time()) - 10), _create_branch())
    assert not allow and reason.startswith("token refused")


def test_missing_or_bad_generation_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    for overrides, drop in (({"generation": 0}, ()), ({"generation": "1"}, ()), ({}, ("generation",))):
        allow, reason, _, _ = checker.decide(
            _token(keys, **overrides, drop=drop), _create_branch())
        assert not allow and "generation claim" in reason, reason
    # Reads do not require a generation (the doc table checks only the repository).
    assert checker.decide(_token(keys, drop=("generation",)), _read())[0]


def test_wrong_generation_replay_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    assert checker.decide(_token(keys, generation=1), _create_branch())[0]
    assert checker.decide(_token(keys, generation=1, jti="second"), _push(["src/app.py"]))[0]
    allow, reason, _, _ = checker.decide(_token(keys, generation=2, jti="other-gen"), _create_branch())
    assert not allow and "in-progress generation 1" in reason, reason
    assert checker.decide(_token(keys, generation=1, jti="pr"), _pr())[0]
    allow, reason, _, _ = checker.decide(_token(keys, generation=1, jti="again"), _pr())
    assert not allow and "already open" in reason


# -- refused: second PR, in all three forms -----------------------------------------------


def test_second_pr_same_token_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    token = _token(keys)
    assert checker.decide(token, _pr())[0]
    allow, reason, _, _ = checker.decide(token, _pr())
    assert not allow and "already open" in reason


def test_second_pr_reissued_token_refused(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    assert checker.decide(_token(keys, jti="first"), _pr())[0]
    allow, reason, _, _ = checker.decide(_token(keys, jti="reissued"), _pr())
    assert not allow and "already open" in reason
    allow, reason, _, _ = checker.decide(_token(keys, jti="pusher"), _push(["src/app.py"]))
    assert not allow and "already open" in reason


def test_second_pr_after_sidecar_restart_refused(keys, tmp_path):
    state = tmp_path / "gh" / "github-state.json"
    first = _checker(keys, tmp_path)
    assert first.decide(_token(keys), _push(["src/app.py"]))[0]
    assert first.decide(_token(keys, jti="pr-jti"), _pr())[0]
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    second = _checker(keys, tmp_path)
    allow, reason, _, _ = second.decide(_token(keys, jti="post-restart"), _pr())
    assert not allow and "already open" in reason
    allow, _, _, _ = second.decide(_token(keys, jti="post-restart-2"), _push(["src/lib/a.py"]))
    assert not allow and "already open" in reason
    other = _token(keys, scope_id="scope-2", jti="other-scope")
    assert second.decide(other, _create_branch(branch="fix/scope-2"))[0]


# -- P2-4 regression: one durable state file has one exclusive owner --------------------------


def test_two_checkers_one_state_file_admit_one_pr(keys, tmp_path):
    # Codex reproduction: two checker instances sharing --github-state-file
    # used to admit 2/2 PR calls; the flock-guarded transaction admits one.
    a = _checker(keys, tmp_path)
    b = _checker(keys, tmp_path)
    results = [a.decide(_token(keys, jti="pr-a"), _pr())[0],
               b.decide(_token(keys, jti="pr-b"), _pr())[0]]
    assert sum(results) == 1, results


def test_two_checkers_share_the_cumulative_cap(keys, tmp_path):
    # Codex reproduction: 20 files through checker A, then one new file
    # through checker B used to pass and clobber the recorded set.
    repo = _repo_with_tip({**_base_files(), "src/app.py": "NEW", **{p: "N" for p in CAP_FILES}})
    a = _checker(keys, tmp_path, repo=repo)
    b = _checker(keys, tmp_path, repo=repo)
    token = _token(keys, actions=[GRANT_CAP])
    assert a.decide(token, _push(CAP_FILES[:20]))[0]
    allow, reason, _, _ = b.decide(token, _push([CAP_FILES[20]]))
    assert not allow and "21 unique files" in reason, reason
    assert _recorded(tmp_path)["files"] == sorted(CAP_FILES[:20])


def test_concurrent_pr_calls_admit_one(keys, tmp_path):
    checker = _checker(keys, tmp_path)
    tokens = [_token(keys, jti=f"conc-{i}") for i in range(10)]
    results: list[bool] = []
    barrier = threading.Barrier(10)

    def call(token):
        barrier.wait()
        results.append(checker.decide(token, _pr())[0])

    threads = [threading.Thread(target=call, args=(t,)) for t in tokens]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(results) == 1
    assert _recorded(tmp_path)["pr_opened"] is True


def test_wider_lock_file_refused(keys, tmp_path):
    state = tmp_path / "gh" / "github-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    lock = state.with_name(state.name + ".lock")
    lock.write_text("")
    lock.chmod(0o666)
    allow, reason, _, _ = _checker(keys, tmp_path).decide(_token(keys), _create_branch())
    assert not allow and "state transaction failed" in reason


# -- state durability and fail-closed behaviour ---------------------------------------------


def test_github_write_without_state_file_refused(keys, tmp_path):
    _, jwks_path = keys
    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE),
                           github_validator=GithubDiffValidator(_default_repo()))
    allow, reason, _, _ = checker.decide(_token(keys), _create_branch())
    assert not allow and "github-state-file" in reason
    assert checker.decide(_token(keys), _read())[0]


def test_preexisting_permissive_github_state_refused(keys, tmp_path):
    _, jwks_path = keys
    state = tmp_path / "gh" / "github-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text('{"scopes": {}}')
    state.chmod(0o666)
    with pytest.raises(ValueError, match="0600"):
        ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), github_state_file=state)


def test_malformed_github_state_refused(keys, tmp_path):
    _, jwks_path = keys
    state = tmp_path / "gh" / "github-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    for bad in ('{"scopes": {"run-1/scope-1": {"generation": 0, "files": [], "pr_opened": false}}}',
                '{"scopes": []}', 'not json'):
        state.write_text(bad)
        with pytest.raises(ValueError):
            ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), github_state_file=state)


def test_github_state_write_failure_denies_and_rolls_back(keys, tmp_path, monkeypatch):
    checker = _checker(keys, tmp_path)
    assert checker.decide(_token(keys), _create_branch())[0]
    import os as _os

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(_os, "replace", boom)
    allow, reason, _, _ = checker.decide(_token(keys), _push(["src/app.py"]))
    assert not allow and "state record failed" in reason
    # The refused push persisted nothing: reload shows the prior file set.
    assert _recorded(tmp_path)["files"] == []
    assert checker._github_state.scopes["run-1/scope-1"]["files"] == []
    monkeypatch.undo()
    assert checker.decide(_token(keys), _push(["src/app.py"]))[0]


# -- the live transport reader -----------------------------------------------------------------


def test_github_api_reader_protocol():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen_paths: list[str] = []
    seen_auth: list[str] = []

    # GitHub routes match the RAW path segments; the repository separator
    # must survive as a slash and ref slashes may be percent-encoded.
    # /repos/demo%2Fshop/... (the PR #88 review bug) lands in no key here,
    # exactly like live GitHub 404ing it.
    body = {
        "/repos/demo/shop": {"default_branch": "main"},
        "/repos/demo/shop/git/ref/heads/fix%2Fscope-1": {"object": {"sha": "abc123"}},
        "/repos/demo/shop/compare/main...fix%2Fscope-1": {
            "ahead_by": 1, "behind_by": 0, "files": [{"filename": "src/app.py", "status": "modified"}]},
        "/repos/demo/shop/git/trees/main": {
            "truncated": False,
            "tree": [{"path": "src", "mode": "040000", "type": "tree", "sha": "T1"},
                     {"path": "build.sh", "mode": "100755", "type": "blob", "sha": "b0"}]},
        "/repos/demo/shop/git/trees/T1": {
            "truncated": False,
            "tree": [{"path": "app.py", "mode": "100644", "type": "blob", "sha": "b1"}]},
        "/repos/demo/shop/git/trees/big": {"truncated": True, "tree": []},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_auth.append(self.headers.get("Authorization", ""))
            seen_paths.append(self.path)
            if self.path not in body:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b'{"message": "Not Found"}')
                return
            payload = json.dumps(body[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        reader = GithubApiReader(f"http://127.0.0.1:{server.server_port}", token="t-123")
        assert reader.default_branch(REPO) == "main"
        assert reader.branch_head(REPO, BRANCH) == "abc123"
        assert reader.branch_head(REPO, "nope") is None  # 404 -> missing branch
        comparison = reader.compare(REPO, "main", BRANCH)
        assert comparison["behind_by"] == 0 and comparison["files"]
        # The mode walk: one request per directory holding a pushed path,
        # reused across the sibling lookups below, a path the tree does not hold
        # reported as None, and a truncated tree raising rather than silently
        # answering "no entry here".
        assert reader.path_modes(REPO, "main", ["src/app.py", "src/gone.py",
                                                "build.sh", "other/x.py"]) == {
            "src/app.py": "100644", "build.sh": "100755",
            "src/gone.py": None, "other/x.py": None}
        with pytest.raises(ValueError, match="truncated"):
            reader.path_modes(REPO, "big", ["x.py"])
        assert seen_auth and all(h == "Bearer t-123" for h in seen_auth)
        assert seen_paths == [
            "/repos/demo/shop",
            "/repos/demo/shop/git/ref/heads/fix%2Fscope-1",
            "/repos/demo/shop/git/ref/heads/nope",
            "/repos/demo/shop/compare/main...fix%2Fscope-1",
            "/repos/demo/shop/git/trees/main",
            "/repos/demo/shop/git/trees/T1",
            "/repos/demo/shop/git/trees/big",
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_reader_rejects_malformed_repository():
    reader = GithubApiReader(token=None)
    for bad in ("demo", "", "demo/shop/extra", "/shop", "demo/"):
        with pytest.raises(ValueError, match="owner/repository"):
            reader.default_branch(bad)


# -- rules file ---------------------------------------------------------------------------------


def test_shipped_github_rules_load():
    rules = load_rules(RULES_FILE)
    assert rules == {
        "get_file_contents": {"github": "read"},
        "create_branch": {"github": "create_branch"},
        "push_files": {"github": "push_files"},
        "create_pull_request": {"github": "create_pull_request"},
    }


def test_malformed_github_rules_refuse(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text("tools:\n  t:\n    github: merge\n")
    with pytest.raises(ValueError, match="github verb"):
        load_rules(path)
    path.write_text("tools:\n  t:\n    github: read\n    namespace_arg: ns\n")
    with pytest.raises(ValueError, match="must not carry"):
        load_rules(path)
    path.write_text("tools:\n  t:\n    github: 7\n")
    with pytest.raises(ValueError, match="github verb"):
        load_rules(path)
