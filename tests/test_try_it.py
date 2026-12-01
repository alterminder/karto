"""Exhaustive and browser checks for the self-contained docs/try-it.html page."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TRY_IT = ROOT / "docs" / "try-it.html"
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


def _extract_logic_script(html: str) -> str:
    match = re.search(
        r'<script\s+id="karto-try-it-logic">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match, 'docs/try-it.html must contain <script id="karto-try-it-logic">'
    return match.group(1)


def _run_node(js_code: str) -> dict:
    node = shutil.which("node")
    assert node, "node is required to execute the try-it.html path table check"
    proc = subprocess.run(
        [node, "-e", js_code],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"Node check failed:\n{proc.stderr}\n{proc.stdout}"
    return json.loads(proc.stdout)


def _run_chrome_file_driver(driver_js: str, tmp_path: Path, hash_fragment: str = "") -> dict:
    """Open a copy of docs/try-it.html via file:// in headless Chrome with a test
    driver appended, wait for its JSON <pre id="browser-result">, and kill Chrome."""
    page_copy = tmp_path / "try-it.html"
    page_html = TRY_IT.read_text(encoding="utf-8").replace(
        "</body>",
        f"<script>{driver_js}</script></body>",
    )
    page_copy.write_text(page_html, encoding="utf-8")
    url = page_copy.resolve().as_uri() + hash_fragment

    chunks: list[bytes] = []
    err: list[bytes] = []
    dumped = threading.Event()

    def drain_out():
        while chunk := proc.stdout.read1(1 << 16):
            chunks.append(chunk)
            if re.search(rb'<pre id="browser-result">.*?</pre>', b"".join(chunks), re.DOTALL):
                break
        dumped.set()

    def drain_err():
        err.append(proc.stderr.read())

    readers = [threading.Thread(target=f, daemon=True) for f in (drain_out, drain_err)]
    proc = subprocess.Popen(
        [
            str(CHROME),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            f"--user-data-dir={tempfile.mkdtemp(dir=tmp_path)}",
            "--window-size=1280,900",
            "--virtual-time-budget=4000",
            "--dump-dom",
            url,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    for t in readers:
        t.start()
    complete = dumped.wait(40)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()
    for t in readers:
        t.join(timeout=5)

    stdout = b"".join(chunks).decode("utf-8", "replace")
    stderr = b"".join(err).decode("utf-8", "replace")
    diag = f"Chrome exit code {proc.returncode}: {stderr}\n--- stdout ---\n{stdout}"
    assert complete, f"Chrome produced no result dump within 40s.\n{diag}"
    match = re.search(r'<pre id="browser-result">(.*?)</pre>', stdout, re.DOTALL)
    assert match, f"Chrome produced no complete result dump.\n{diag}"
    return json.loads(html_lib.unescape(match.group(1)))


def test_try_it_is_self_contained_and_accessible_markup():
    html = TRY_IT.read_text(encoding="utf-8")

    # No external scripts, stylesheets, fonts, images, or trackers.
    assert not re.search(r"<script[^>]+src=", html, re.IGNORECASE)
    assert not re.search(
        r"<link[^>]+href=[\"'](?:https?:|/|//)", html, re.IGNORECASE
    )
    assert not re.search(r"@import\s+url\(", html, re.IGNORECASE)
    assert not re.search(r"<img[^>]+src=[\"']https?://", html, re.IGNORECASE)

    # Accessible structure: light color-scheme meta, fieldsets/legends, aria-live results.
    assert '<meta name="color-scheme" content="light">' in html
    assert "prefers-color-scheme: dark" not in html
    assert html.count("<fieldset") >= 3
    assert html.count("<legend>") >= 3
    assert 'aria-live="polite"' in html

    # Never publish ports to all host interfaces or recommend `down -v`.
    assert not re.search(r"-p\s+(?:8765|8000):", html)
    assert "down -v" not in html

    # README links to docs/try-it.html near the top of "Run it (judge route)".
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    judge_idx = readme.index("## Run it (judge route)")
    link_idx = readme.index("docs/try-it.html", judge_idx)
    assert link_idx - judge_idx < 300


def test_try_it_all_input_combinations_yield_valid_path_with_steps():
    script_src = _extract_logic_script(TRY_IT.read_text(encoding="utf-8"))
    harness = r"""
const vm = require('vm');
const scriptSrc = %s;
const sandbox = { URLSearchParams };
vm.runInNewContext(scriptSrc, sandbox);
const api = sandbox.KARTO_TRY_IT;
if (!api) throw new Error('KARTO_TRY_IT export missing');

const expectedPaths = ['A0', 'A1', 'A1+', 'A2', 'B', 'C', 'D', 'E'];
const seenPaths = {};
let total = 0;

for (let mask = 0; mask < (1 << api.HAVE_KEYS.length); mask++) {
  const base = {};
  api.HAVE_KEYS.forEach((k, i) => { base[k] = Boolean(mask & (1 << i)); });
  for (const gateway of api.GATEWAY_VALUES) {
    for (const want of api.WANT_VALUES) {
      total += 1;
      const state = { ...base, gateway, want };
      const plan = api.buildPlan(state);

      if (!expectedPaths.includes(plan.pathId)) {
        throw new Error('Unexpected pathId: ' + plan.pathId);
      }
      if (!plan.name || !plan.timeEstimate || !plan.summary) {
        throw new Error('Missing header fields for ' + JSON.stringify(state));
      }
      if (!Array.isArray(plan.steps) || plan.steps.length < 1) {
        throw new Error('Path has <1 step for ' + JSON.stringify(state));
      }
      const allCommands = [];
      for (const step of plan.steps) {
        if (!step.title || typeof step.title !== 'string') {
          throw new Error('Step missing title for ' + JSON.stringify(state));
        }
        for (const cmd of (step.commands || [])) {
          if (!cmd.code || !cmd.code.trim()) {
            throw new Error('Empty command in ' + plan.pathId);
          }
          // Every Docker port publication must bind loopback 127.0.0.1.
          if (/-p\s+(?:8765|8000):/.test(cmd.code)) {
            throw new Error('Unbound Docker port in ' + plan.pathId + ': ' + cmd.code);
          }
          if (/down\s+-v/.test(cmd.code)) {
            throw new Error('Forbidden down -v in ' + plan.pathId);
          }
          allCommands.push(cmd.code);
        }
      }
      if (!Array.isArray(plan.willSee) || plan.willSee.length < 1) {
        throw new Error('Missing willSee for ' + plan.pathId);
      }
      if (!Array.isArray(plan.wontSee) || plan.wontSee.length < 1) {
        throw new Error('Missing wontSee for ' + plan.pathId);
      }
      if (!plan.reachedGoal && (!Array.isArray(plan.missing) || plan.missing.length < 1)) {
        throw new Error('Fallback must list missing prereqs for ' + JSON.stringify(state));
      }

      // Shortest feasible routing invariants.
      const hasRuntime = state.docker || state.uv;
      if (!hasRuntime && plan.pathId !== 'A0') {
        throw new Error('No runtime must route to A0, got ' + plan.pathId);
      }
      if (hasRuntime && want === 'replay' && plan.pathId !== 'A1') {
        throw new Error('Runtime + replay must route to A1, got ' + plan.pathId);
      }
      if (hasRuntime && state.agent && want === 'agent-demo' && plan.pathId !== 'A2') {
        throw new Error('Runtime + agent + agent-demo must route to A2, got ' + plan.pathId);
      }
      if (state.docker && state.k8s && state.agent && gateway === 'none' && want === 'own-cluster' && plan.pathId !== 'B') {
        throw new Error('Docker + k8s + agent + none + own-cluster must route to B, got ' + plan.pathId);
      }
      if (hasRuntime && state.k8s && state.agent && gateway === 'agentgateway' && want === 'own-cluster' && plan.pathId !== 'C') {
        throw new Error('agentgateway + k8s + agent + own-cluster must route to C, got ' + plan.pathId);
      }
      if (hasRuntime && state.k8s && state.agent && gateway === 'agentgateway' && want === 'full-loop' && plan.pathId !== 'D') {
        throw new Error('agentgateway + k8s + agent + full-loop must route to D, got ' + plan.pathId);
      }
      if (hasRuntime && state.k8s && state.agent && gateway === 'other' && want === 'own-cluster' && plan.pathId !== 'E') {
        throw new Error('other gateway + k8s + agent + own-cluster must route to E, got ' + plan.pathId);
      }

      // Docker-only Path D must never emit bare host `karto ` commands.
      if (plan.pathId === 'D' && state.docker && !state.uv) {
        for (const code of allCommands) {
          if (/^(?:uv run )?karto\s/m.test(code)) {
            throw new Error('Docker-only Path D emitted host karto command: ' + code);
          }
        }
      }

      // Hash serialization must round-trip losslessly for every combination.
      const hash = api.serializeHash(state);
      const parsed = api.parseHash(hash);
      for (const k of [...api.HAVE_KEYS, 'gateway', 'want']) {
        if (parsed[k] !== state[k]) {
          throw new Error('Hash round-trip mismatch on ' + k + ' for ' + JSON.stringify(state));
        }
      }

      // Non-state anchor fragments must not be mistaken for picker state.
      if (api.isStateHash('#result') || api.isStateHash('#result-heading')) {
        throw new Error('In-page anchor wrongly treated as picker state hash');
      }

      seenPaths[plan.pathId] = (seenPaths[plan.pathId] || 0) + 1;
    }
  }
}

// Canonical checks.
const checks = {
  A0: api.buildPlan({ docker: false, uv: false, agent: false, k8s: false, github: false, grafana: false, gateway: 'none', want: 'replay' }),
  A0_published: api.buildPlan({ docker: false, uv: false, agent: false, k8s: false, github: false, grafana: false, gateway: 'none', want: 'replay' }, { staticReplayUrl: 'https://alterminder.github.io/karto/' }),
  A1: api.buildPlan({ docker: true, uv: false, agent: false, k8s: false, github: false, grafana: false, gateway: 'none', want: 'replay' }),
  A1_plus: api.buildPlan({ docker: true, uv: false, agent: false, k8s: false, github: false, grafana: false, gateway: 'none', want: 'full-loop' }),
  A2: api.buildPlan({ docker: false, uv: true, agent: true, k8s: false, github: false, grafana: false, gateway: 'none', want: 'agent-demo' }),
  B: api.buildPlan({ docker: true, uv: false, agent: true, k8s: true, github: true, grafana: false, gateway: 'none', want: 'own-cluster' }),
  C: api.buildPlan({ docker: true, uv: false, agent: true, k8s: true, github: true, grafana: true, gateway: 'agentgateway', want: 'own-cluster' }),
  D_uv: api.buildPlan({ docker: true, uv: true, agent: true, k8s: true, github: true, grafana: true, gateway: 'agentgateway', want: 'full-loop' }),
  D_docker_only: api.buildPlan({ docker: true, uv: false, agent: true, k8s: true, github: true, grafana: false, gateway: 'agentgateway', want: 'full-loop' }),
  E: api.buildPlan({ docker: true, uv: false, agent: true, k8s: true, github: false, grafana: false, gateway: 'other', want: 'own-cluster' }),
};

// Verify one-line release image switch via both runtime option and single-constant toggle.
const relA1 = api.buildPlan(
  { docker: true, uv: false, agent: false, k8s: false, github: false, grafana: false, gateway: 'none', want: 'replay' },
  { dockerImage: api.RELEASE_IMAGE }
);
const relB = api.buildPlan(
  { docker: true, uv: false, agent: true, k8s: true, github: false, grafana: false, gateway: 'none', want: 'own-cluster' },
  { dockerImage: api.RELEASE_IMAGE }
);
const switchedSrc = scriptSrc.replace(
  /const DOCKER_IMAGE = [^;]+;/,
  'const DOCKER_IMAGE = RELEASE_IMAGE;'
);
const switchedSandbox = { URLSearchParams };
vm.runInNewContext(switchedSrc, switchedSandbox);
const switchedA1 = switchedSandbox.KARTO_TRY_IT.buildPlan({
  docker: true, uv: false, agent: false, k8s: false, github: false, grafana: false, gateway: 'none', want: 'replay',
});

console.log(JSON.stringify({
  total,
  seenPaths,
  checks: Object.fromEntries(Object.entries(checks).map(([k, v]) => [k, {
    pathId: v.pathId,
    reachedGoal: v.reachedGoal,
    missing: v.missing,
    commands: v.steps.flatMap((s) => (s.commands || []).map((c) => c.code)),
    details: v.steps.map((s) => s.detail || '').filter(Boolean),
    notes: v.steps.map((s) => s.note || '').filter(Boolean),
    willSee: v.willSee,
    wontSee: v.wontSee,
    links: v.links.map((l) => l.href),
  }])),
  releaseA1Commands: relA1.steps.flatMap((s) => (s.commands || []).map((c) => c.code)),
  releaseBCommands: relB.steps.flatMap((s) => (s.commands || []).map((c) => c.code)),
  switchedA1Commands: switchedA1.steps.flatMap((s) => (s.commands || []).map((c) => c.code)),
  releaseImage: api.RELEASE_IMAGE,
  dockerImage: api.DOCKER_IMAGE,
}));
""" % json.dumps(script_src)

    result = _run_node(harness)

    # 2^6 * 3 * 4 = 768 total combinations, all 8 paths reachable.
    assert result["total"] == 768
    assert set(result["seenPaths"].keys()) == {"A0", "A1", "A1+", "A2", "B", "C", "D", "E"}

    checks = result["checks"]

    # A0 is honest about pending publication until STATIC_REPLAY_URL is set.
    assert checks["A0"]["pathId"] == "A0"
    assert checks["A0"]["reachedGoal"] is False
    assert checks["A0"]["missing"]
    assert checks["A0_published"]["reachedGoal"] is True

    # A1 binds loopback 127.0.0.1:8765:8765 and offers uvx alternative.
    assert checks["A1"]["pathId"] == "A1"
    assert any("docker build -t karto:dev ." in c for c in checks["A1"]["commands"])
    assert any(
        "docker run --rm -p 127.0.0.1:8765:8765" in c and "karto:dev" in c
        for c in checks["A1"]["commands"]
    )
    assert any("uvx --from" in c for c in checks["A1"]["commands"])

    # A1+ binds loopback, runs --fixer, and accurately describes stub writer vs real agentgateway.
    assert checks["A1_plus"]["pathId"] == "A1+"
    # The Docker command must match the merged README's --fixer quick start exactly.
    readme_fixer_cmd = "docker run --rm -p 127.0.0.1:8765:8765 karto:dev demo --fixer"
    assert readme_fixer_cmd in (ROOT / "README.md").read_text(encoding="utf-8")
    assert readme_fixer_cmd in checks["A1_plus"]["commands"]
    wont_a1_plus = " ".join(checks["A1_plus"]["wontSee"]).lower()
    assert "stub writer" in wont_a1_plus
    assert "no live agentgateway" not in wont_a1_plus

    # A2 uses karto serve and mentions repository pin.
    assert checks["A2"]["pathId"] == "A2"
    assert any("karto serve" in c for c in checks["A2"]["commands"])

    # B uses compose.yaml --profile k8s, proxy-k8s logs, minikube flatten/KUBECONFIG_PATH, and native Linux/cloud notes.
    assert checks["B"]["pathId"] == "B"
    assert any("docker compose --profile k8s up" in c for c in checks["B"]["commands"])
    assert any("docker compose logs proxy-k8s" in c for c in checks["B"]["commands"])
    assert not any("docker compose logs proxy\n" in c or c.endswith("docker compose logs proxy") for c in checks["B"]["commands"])
    assert any(
        "kubectl config view --context=minikube --minify --raw --flatten" in c
        and 'KUBECONFIG_PATH="$tmp"' in c
        and "mktemp" in c
        for c in checks["B"]["commands"]
    )
    assert any("GITHUB_PERSONAL_ACCESS_TOKEN" in c and "KARTO_REPOSITORY" in c for c in checks["B"]["commands"])
    assert any("http://127.0.0.1:8000/mcp" in c for c in checks["B"]["commands"])
    b_notes_and_details = " ".join(checks["B"]["notes"] + checks["B"]["details"])
    assert "Docker Desktop" in b_notes_and_details
    assert "Native Linux" in b_notes_and_details
    assert "EKS" in b_notes_and_details and "GKE" in b_notes_and_details and "AKS" in b_notes_and_details
    # compose.yaml + k8s profile are merged (#74): no stale availability caveat.
    assert "PR #74" not in b_notes_and_details
    assert "land with" not in b_notes_and_details
    # The native Linux/cloud fallback is host-only: a containerized proxy cannot
    # reach the host-only 127.0.0.1:8081 upstream, and the loopback viewer needs
    # no admin token (proxy-k8s is not running on that route).
    assert "or plain `docker compose up`" not in b_notes_and_details
    assert "run both servers natively on the host" in b_notes_and_details
    assert "cannot reach the host-only `127.0.0.1:8081` upstream" in b_notes_and_details
    assert "no admin token is required" in b_notes_and_details

    # C links to agentgateway section.
    assert checks["C"]["pathId"] == "C"
    assert any("recommended-behind-agentgateway" in href for href in checks["C"]["links"])

    # D (uv and Docker-only) align audience agentgateway-scoped, port 8085, manual policy, and repository pin.
    for key in ("D_uv", "D_docker_only"):
        d = checks[key]
        assert d["pathId"] == "D"
        joined_cmds = "\n".join(d["commands"])
        assert "proxy.scoped.yaml" in joined_cmds
        assert "mode: manual" in joined_cmds
        assert "--policy manual-policy.yaml" in joined_cmds or "--policy /etc/scope/manual-policy.yaml" in joined_cmds
        assert "--policy examples/scoped-gateway/policy.yaml" not in joined_cmds
        assert "--audience agentgateway-scoped" in joined_cmds
        assert "--audience agentgateway " not in joined_cmds
        assert "--port 8085" in joined_cmds
        assert "issue-token --keygen" in joined_cmds
        assert "scope-check" in joined_cmds
        assert any("graph-scoped-gateway-access.md" in href for href in d["links"])
        assert any("network namespace" in text.lower() for text in d["details"] + d["notes"])

    # Docker-only D mounts karto-evidence + karto-data and shares agentgateway network namespace.
    d_docker_cmds = "\n".join(checks["D_docker_only"]["commands"])
    assert "karto-evidence:/app/evidence" in d_docker_cmds
    assert "--network container:" in d_docker_cmds
    assert "/app/evidence/<run>/handoff/<scope_id>" in d_docker_cmds

    # E explicitly notes untested gateway caveat.
    assert checks["E"]["pathId"] == "E"
    assert any("untested" in t.lower() for t in checks["E"]["notes"] + checks["E"]["wontSee"])

    # One-line release image switch removes docker build and uses the GHCR image.
    assert result["dockerImage"] == "karto:dev"
    assert result["releaseImage"] == "ghcr.io/alterminder/karto:latest"
    for cmds in (result["releaseA1Commands"], result["switchedA1Commands"]):
        assert not any("docker build" in c for c in cmds)
        assert any("ghcr.io/alterminder/karto:latest" in c for c in cmds)
    assert "docker compose --profile k8s up" in result["releaseBCommands"]


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_try_it_real_browser_rendering_skip_link_and_copy(tmp_path):
    driver = r"""
    (async () => {
      const readState = () => ({
        badge: document.getElementById('path-badge').textContent.trim(),
        heading: document.getElementById('result-heading').textContent.trim(),
        time: document.getElementById('time-badge').textContent.trim(),
        hash: window.location.hash,
        banner: (document.querySelector('#result-body .banner') || {}).textContent || '',
        commands: Array.from(document.querySelectorAll('#result-body .cmd-block code')).map((n) => n.textContent),
        checkedHave: ['docker', 'uv', 'agent', 'k8s', 'github', 'grafana'].filter(
          (k) => document.getElementById('have-' + k).checked
        ),
        gateway: document.querySelector('input[name="gateway"]:checked').value,
        want: document.querySelector('input[name="want"]:checked').value,
      });

      // 1. Initial deep-linked Path D (uv + docker) rendered DOM.
      const initialD = readState();

      // 2. Switch to Docker-only Path D (uncheck uv).
      document.getElementById('have-uv').click();
      const dockerOnlyD = readState();

      // 3. Switch to Path E, then activate keyboard Skip link and ensure state survives.
      document.getElementById('gw-other').click();
      document.getElementById('want-own-cluster').click();
      const beforeSkip = readState();
      const skip = document.getElementById('skip-to-steps');
      skip.focus();
      skip.click();
      const afterSkip = readState();
      const activeIdAfterSkip = document.activeElement ? document.activeElement.id : '';

      // 4. Simulate direct hashchange to #result (e.g., anchor jump without click handler).
      window.location.hash = '#result';
      window.dispatchEvent(new HashChangeEvent('hashchange'));
      const afterAnchorHashChange = readState();

      // 5. Missing-runtime fallback for full-loop -> Path A0 with banner.
      ['docker', 'uv', 'agent', 'k8s', 'github', 'grafana'].forEach((k) => {
        const box = document.getElementById('have-' + k);
        if (box.checked) box.click();
      });
      document.getElementById('gw-none').click();
      document.getElementById('want-full-loop').click();
      const missingRuntime = readState();

      // 6. Intercept clipboard and verify copy button copies exact command text.
      document.getElementById('have-docker').click();
      document.getElementById('want-replay').click();
      let copiedText = null;
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: { writeText: async (text) => { copiedText = text; } },
      });
      const firstCopyBtn = document.querySelector('#result-body button.copy-button');
      const expectedCopy = document.getElementById(firstCopyBtn.getAttribute('commandfor')).textContent.trim();
      firstCopyBtn.click();
      await new Promise((r) => setTimeout(r, 50));
      const copyTip = firstCopyBtn.nextElementSibling.textContent.trim();
      const hasCopiedAttr = firstCopyBtn.hasAttribute('data-copied');

      const out = document.createElement('pre');
      out.id = 'browser-result';
      out.textContent = JSON.stringify({
        initialD,
        dockerOnlyD,
        beforeSkip,
        afterSkip,
        activeIdAfterSkip,
        afterAnchorHashChange,
        missingRuntime,
        copiedText,
        expectedCopy,
        copyTip,
        hasCopiedAttr,
      });
      document.body.appendChild(out);
    })();
    """
    res = _run_chrome_file_driver(
        driver,
        tmp_path,
        hash_fragment="#have=docker,uv,agent,k8s,github&gw=agentgateway&want=full-loop",
    )

    # 1. Path D rendered DOM nodes (not raw HTML script substrings).
    assert res["initialD"]["badge"] == "Path D"
    assert res["initialD"]["heading"] == "Full loop: agentgateway + scoped fixer"
    d_cmds = "\n".join(res["initialD"]["commands"])
    assert "uv run karto issue-token --keygen keys/" in d_cmds
    assert "--audience agentgateway-scoped" in d_cmds
    assert "--port 8085" in d_cmds
    assert "mode: manual" in d_cmds
    assert "proxy.scoped.yaml" in d_cmds

    # 2. Docker-only Path D renders container commands only.
    assert res["dockerOnlyD"]["badge"] == "Path D"
    docker_d_cmds = "\n".join(res["dockerOnlyD"]["commands"])
    assert "docker run --rm -v karto-data:/app/data" in docker_d_cmds
    assert "--network container:" in docker_d_cmds
    assert "uv run karto" not in docker_d_cmds

    # 3. Skip link moves focus to #result-heading WITHOUT erasing Path E selections or hash.
    assert res["beforeSkip"]["badge"] == "Path E"
    assert res["afterSkip"]["badge"] == "Path E"
    assert res["afterSkip"]["checkedHave"] == res["beforeSkip"]["checkedHave"]
    assert res["afterSkip"]["gateway"] == "other"
    assert res["afterSkip"]["want"] == "own-cluster"
    assert res["afterSkip"]["hash"] == res["beforeSkip"]["hash"]
    assert res["activeIdAfterSkip"] == "result-heading"

    # 4. Direct #result hashchange also preserves rendered Path E state.
    assert res["afterAnchorHashChange"]["badge"] == "Path E"
    assert res["afterAnchorHashChange"]["gateway"] == "other"

    # 5. Missing-runtime fallback renders Path A0 with missing-prereqs banner.
    assert res["missingRuntime"]["badge"] == "Path A0"
    assert "Missing for your selected goal" in res["missingRuntime"]["banner"]
    assert "Docker or uv / Python" in res["missingRuntime"]["banner"]

    # 6. Copy button copies exact displayed command and announces feedback.
    assert res["copiedText"] == res["expectedCopy"]
    assert "docker build -t karto:dev ." in res["copiedText"]
    assert res["hasCopiedAttr"] is True
    assert res["copyTip"] == "Copied"


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_try_it_fresh_anchor_urls_render_default_plan(tmp_path):
    """Opening try-it.html#result / #result-heading fresh must render the
    default plan first, then treat the anchor as navigation (not return
    before the initial render)."""
    driver = r"""
    (() => {
      const out = document.createElement('pre');
      out.id = 'browser-result';
      out.textContent = JSON.stringify({
        badge: document.getElementById('path-badge').textContent.trim(),
        heading: document.getElementById('result-heading').textContent.trim(),
        hash: window.location.hash,
        resultChildren: document.getElementById('result-body').children.length,
        commands: Array.from(document.querySelectorAll('#result-body .cmd-block code')).map((n) => n.textContent),
        checkedHave: ['docker', 'uv', 'agent', 'k8s', 'github', 'grafana'].filter(
          (k) => document.getElementById('have-' + k).checked
        ),
        gateway: document.querySelector('input[name="gateway"]:checked').value,
        want: document.querySelector('input[name="want"]:checked').value,
        activeId: document.activeElement ? document.activeElement.id : '',
      });
      document.body.appendChild(out);
    })();
    """
    for fragment, focus_id in (("#result", None), ("#result-heading", "result-heading")):
        res = _run_chrome_file_driver(driver, tmp_path, hash_fragment=fragment)
        assert res["hash"] == fragment
        assert res["badge"] == "Path A1"
        assert res["heading"] == "Local demo replay"
        assert res["resultChildren"] > 0
        assert res["commands"], f"fresh {fragment} URL rendered no commands"
        assert any("docker run --rm -p 127.0.0.1:8765:8765" in c for c in res["commands"])
        assert res["checkedHave"] == ["docker"]
        assert res["gateway"] == "none"
        assert res["want"] == "replay"
        if focus_id:
            assert res["activeId"] == focus_id
