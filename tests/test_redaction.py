import copy
import json
from pathlib import Path

import pytest

from karto.mapper import parse_payload
from karto.redact import redact, redact_text

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
DIGEST = "c7761e58969f7edd498186641b2021e8477e1bcd230de4cf3435242da4a40d14"
UUID = "6f1c2a3e-4b5d-4e7f-8a9b-0c1d2e3f4a5b"


def fixture_payload(relative):
    data = json.loads((FIXTURES / relative).read_text(encoding="utf-8"))
    return parse_payload(data["content"][0]["text"])


def checkout_pod(payload):
    return next(
        pod
        for pod in payload
        if pod["metadata"]["namespace"] == "shop"
        and pod["metadata"]["name"] == "checkout-7f9c"
    )


def test_pod_fixture_drops_token_and_secret_fields():
    payload = fixture_payload("kubernetes/pods_list.json")
    redacted = redact(payload)
    pod = checkout_pod(redacted)

    blob = json.dumps(redacted)
    assert TOKEN not in blob
    assert "ghp_" not in blob
    assert "secretRef" not in blob
    assert "demo.io/ci-token" not in blob

    env = {item["name"]: item for item in pod["spec"]["containers"][0]["env"]}
    assert "GITHUB_TOKEN" in env
    assert "value" not in env["GITHUB_TOKEN"]
    assert pod["spec"]["containers"][0]["envFrom"] == [{}]


def test_join_keys_survive_redaction():
    payload = fixture_payload("kubernetes/pods_list.json")
    original = checkout_pod(payload)
    redacted = checkout_pod(redact(payload))

    image = original["spec"]["containers"][0]["image"]
    image_id = original["status"]["containerStatuses"][0]["imageID"]
    assert redacted["spec"]["containers"][0]["image"] == image
    assert redacted["status"]["containerStatuses"][0]["imageID"] == image_id
    assert redacted["metadata"]["uid"] == UUID
    assert SHA in image
    assert DIGEST in image_id

    # v2.1.0 pull requests carry 40-hex head/base SHAs (no merge_commit_sha).
    original_prs = fixture_payload("github/list_pull_requests.json")
    prs = redact(original_prs)
    assert [pr["head"]["sha"] for pr in prs] == [
        pr["head"]["sha"] for pr in original_prs
    ]
    assert all(len(pr["head"]["sha"]) == 40 for pr in prs)


def test_v_prefixed_full_sha_image_tag_survives_redaction():
    # Fix #5: a full 40-hex SHA with a ``v`` prefix inside an image tag is a join
    # key and must not be redacted, in objects and in free text.
    vsha = "v" + SHA
    image = f"ghcr.io/demo/shop-checkout:{vsha}"
    assert redact({"image": image}) == {"image": image}
    assert redact_text(image) == image
    assert redact_text(f"running {vsha} now") == f"running {vsha} now"
    # Two distinct v-SHAs stay distinct (no shared placeholder).
    other = "v8bfb4e1aa590eab8f08f837b97acf5803a5737ed"
    assert redact_text(f"{vsha} {other}") == f"{vsha} {other}"


def test_pem_block_body_is_fully_redacted():
    # Fix #2: the whole PEM block, header through body to END, is removed.
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA7Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7\n"
        "Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7Zx9Qw8Er7Ty6Ui5Op4As\n"
        "-----END RSA PRIVATE KEY-----"
    )
    assert redact({"key_material": pem}) == {}
    cleaned = redact_text(f"before {pem} after")
    assert "BEGIN RSA PRIVATE KEY" not in cleaned
    assert "MIIEowIBAAKCAQEA" not in cleaned
    assert "END RSA PRIVATE KEY" not in cleaned
    assert cleaned == "before [REDACTED] after"
    # An unterminated block is redacted to end-of-string rather than leaking.
    partial = "-----BEGIN OPENSSH PRIVATE KEY-----\nabcdefbody"
    assert redact_text(partial) == "[REDACTED]"


def test_bearer_token_without_length_floor_is_redacted():
    # Fix #2: ``Bearer <token>`` matches even when the token is short.
    for token in ("abcdefgh", "ab", "x"):
        text = f"Authorization: Bearer {token}"
        assert redact({"message": text}) == {}
        assert redact_text(text) == "Authorization: [REDACTED]"


def test_alpha_only_high_entropy_value_is_redacted():
    # Fix #2: the entropy check no longer requires a digit, so a letters-only
    # random secret is still redacted, while join keys stay exempt.
    alpha = "wQeRtYuIoPaSdFgHjKlZxCvBnMqWeRtYuIoPaSdFgHjKlZxCvBnM"
    assert redact({"message": alpha}) == {}
    assert redact_text(alpha) == "[REDACTED]"
    assert redact({"sha": SHA}) == {"sha": SHA}


def test_secret_field_names_are_case_insensitive():
    payload = {
        "API_KEY": "one",
        "accessToken": "two",
        "dbPassword": "three",
        "clientSecret": "four",
        "awsCredential": "five",
        "name": "kept",
        "sha": SHA,
    }
    redacted = redact(payload)
    assert set(redacted) == {"name", "sha"}
    assert redacted["sha"] == SHA


def test_auth_and_short_password_field_names_are_dropped_but_author_is_kept():
    payload = {
        "authorization": "Basic YWRtaW46aHVudGVyMg==",
        "auth": "user:Sup3rS3cret",
        "basic_auth": "u:p",
        "passwd": "hunter22",
        "db_pwd": "hunter22",
        "author": "Ada",
        "authored_at": "2026-12-01",
    }
    assert set(redact(payload)) == {"author", "authored_at"}


def test_secret_value_patterns_are_redacted():
    values = {
        "ghp": "ghp_" + "a" * 24,
        "gho": "gho_" + "b" * 24,
        "ghs": "ghs_" + "c" * 24,
        "pat": "github_pat_" + "d" * 24,
        "aws": "AKIAIOSFODNN7EXAMPLE",
        "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abc123def456",
        "pem": "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA",
        "bearer": "Bearer abcdefghijklmnopqrstuvwxyz",
        "random": "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7",
    }
    redacted = redact(values)
    assert all(value not in json.dumps(redacted) for value in values.values())
    assert redacted == {}


def test_digest_uuid_and_sha_are_not_high_entropy_secrets():
    for value in (SHA, SHA.upper(), DIGEST, f"sha256:{DIGEST}", UUID):
        assert redact({"value": value}) == {"value": value}
        assert redact_text(value) == value


def test_redact_text_keeps_context_and_join_keys():
    text = f"why did {TOKEN} break PR 42 at {SHA}?"
    cleaned = redact_text(text)
    assert TOKEN not in cleaned
    assert SHA in cleaned
    assert "PR 42" in cleaned
    assert "[REDACTED]" in cleaned


def test_redaction_does_not_mutate_the_input():
    payload = fixture_payload("kubernetes/pods_list.json")
    before = copy.deepcopy(payload)
    redact(payload)
    assert payload == before


def test_merge_branch_path_survives_entropy_redaction():
    # Round-2 fix #2: the owner/branch path of a standard merge first line is
    # public repo structure the mapper needs; the entropy heuristic must not
    # erase it, while body lines stay fully redacted.
    message = (
        "Merge pull request #42 from demo/checkout-tax-rounding-implementation"
    )
    assert redact({"message": message}) == {"message": message}
    assert redact_text(message) == message
    assert redact_text("Merge pull request #42 from maya/checkout-tax") == (
        "Merge pull request #42 from maya/checkout-tax"
    )
    secret = "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7"
    assert redact_text(f"{message}\n\n{secret}") == f"{message}\n\n[REDACTED]"
    # A long squash subject loses the subject but keeps the (#N) suffix.
    assert redact_text("refactor/checkout/rounding/implementation (#42)") == (
        "[REDACTED] (#42)"
    )


def test_merge_branch_exemption_is_exact_and_first_line_only():
    secret = "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7"
    # Trailing prose breaks the exact form: normal redaction applies.
    assert redact_text(f"Merge pull request #42 from demo/{secret} trailing") == (
        "Merge pull request #42 from [REDACTED] trailing"
    )
    # A second line gets no exemption.
    assert redact_text(f"subject\nMerge pull request #42 from demo/{secret}") == (
        "subject\nMerge pull request #42 from [REDACTED]"
    )


def test_merge_branch_still_loses_explicit_credentials():
    # The exemption never keeps a recognised credential format.
    token = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    message = f"Merge pull request #42 from demo/{token}"
    assert redact_text(message) == "Merge pull request #42 from demo/[REDACTED]"
    # A dict field containing an explicit credential is dropped wholesale.
    assert redact({"message": message}) == {}


# Review c4f8fb4 blocker 1: the redaction exemptions must be field-scoped and
# exact. An unregistered credential that merely looks like a long snake_case
# identifier must never survive, in an ordinary property or in a Kubernetes
# secretName reference.
UNREGISTERED = "n7f2q8z5b1x9c3v6m4k0j2h8g5d1s7a9_p6w3e8r2t5y0u4i1o9"


def test_unregistered_snake_case_credentials_are_redacted():
    assert redact({"message": UNREGISTERED}) == {}
    assert redact_text(UNREGISTERED) == "[REDACTED]"
    certificate = {
        "apiVersion": "cert-manager.io/v1",
        "kind": "Certificate",
        "spec": {"secretName": UNREGISTERED, "dnsNames": ["payments.demo"]},
    }
    cleaned = redact(certificate)
    assert "secretName" not in cleaned["spec"]
    assert UNREGISTERED not in json.dumps(cleaned)


def test_secret_name_references_survive_only_as_bounded_kubernetes_names():
    # The reviewed shape: a valid Kubernetes object name in exactly secretName.
    certificate = {"spec": {"secretName": "payments-tls"}}
    assert redact(certificate) == certificate
    # Not a Kubernetes name (underscores), or over the 253-character bound.
    assert redact({"spec": {"secretName": "not_a_k8s_name"}}) == {"spec": {}}
    assert redact({"spec": {"secretName": "a" * 254}}) == {"spec": {}}
    # A valid-shaped name still loses to entropy: the reference-name exemption
    # never keeps credential-shaped values.
    assert redact({"spec": {"secretName": "x7q2m9k4t8r1y6u3i5o0p2a4s6d8f0g1h2j"}}) == {"spec": {}}
    # Only the exact secretName field; other secret-looking names stay dropped.
    assert redact({"apiSecretName": "payments-tls"}) == {}


def test_reviewed_metric_names_survive_only_in_the_name_label():
    from karto.redact import REVIEWED_METRIC_NAMES

    for name in REVIEWED_METRIC_NAMES:
        series = {"metric": {"__name__": name, "pod": "payments-9a1b"}}
        assert redact({"data": [{"metric": series["metric"]}]})["data"][0]["metric"] == series["metric"]
        # The same value outside its metric-name context is still a secret.
        assert redact({"message": name}) == {}
    # Unreviewed names follow the normal rules again.
    other = "some_other_really_long_snake_case_metric_name"
    assert redact({"metric": {"__name__": other}}) == {"metric": {}}


def test_kubernetes_object_names_survive_entropy_redaction():
    # Live handoff-brief case: a namespace/name key and a long generated pod
    # name are public structure, not secrets, in free text and in values.
    key = "mcgp-demo/checkout-c5d468fff-bfz7l"
    pod = "kubernetes-mcp-writer-645954c84c-52z2m"
    text = f"Restart the checkout pod {key} (delete it)"
    assert redact_text(text) == text
    assert redact_text(f"pod {pod} crashed") == f"pod {pod} crashed"
    assert redact({"message": text}) == {"message": text}
    assert redact({"pod": key}) == {"pod": key}
    assert redact({"pod": pod}) == {"pod": pod}
    assert redact([key, pod]) == [key, pod]
    # The segment bound applies to namespace and name separately: the slash
    # must not glue them into one over-long segment.
    monitoring = f"monitoring/{pod}"
    assert redact_text(monitoring) == monitoring
    assert redact_text(f"pod {monitoring} crashed") == f"pod {monitoring} crashed"
    assert redact({"pod": monitoring}) == {"pod": monitoring}
    assert redact([monitoring]) == [monitoring]
    metadata = {"metadata": {"namespace": "mcgp-demo", "name": pod}}
    assert redact(metadata) == metadata
    dotted = "checkout-c5d468fff-bfz7l.mcgp-demo.svc.cluster.local"
    assert redact_text(f"service {dotted} is up") == f"service {dotted} is up"
    assert redact({"host": dotted}) == {"host": dotted}


def test_generated_kubernetes_name_shapes_survive_entropy_redaction():
    # Real generated suffixes: 9- and 10-char pod-template hashes, a 5-char
    # pod suffix, StatefulSet ordinals, 8-digit CronJob timestamps, and
    # all-letter namespace labels.
    for value in (
        "payments-checkout-c5d468fff-bfz7l",
        "kubernetes-mcp-writer-645954c84c-52z2m",
        "kubernetes-mcp-writer-stateful-0",
        "checkout-report-generator-28471234",
        "longhorn-system/checkout-c5d468fff-bfz7l",
        "cert-manager/checkout-c5d468fff-bfz7l",
    ):
        assert redact_text(value) == value
        assert redact({"pod": value}) == {"pod": value}
        assert redact([value]) == [value]


def test_kubernetes_name_exemption_keeps_credential_shapes_redacted():
    for value in (
        # Lowercase runs without separators (and not SHAs) stay candidates.
        "k7x2m9q4t8r1y6u3i5o0p2a4s6d8f0g1h2j3w5z7",
        "abcdefghijklmnopqrstuvwxyzabcdef",
        # A hyphen/dot segment longer than 20 characters.
        "svc-k7x2m9q4t8r1y6u3i5o0p2a4s6d8f0g1",
        # Dashed base32 and non-hex UUID-style credentials: digit-bearing
        # segments longer than the 10 characters real generated suffixes use.
        "jbswy3dpehpk3pxp-mfrggzdfmztwq2lk-nbxxe3de",
        "g7x2m9q4-t8r1-y6u3-i5o0-p2a4s6d8f0g1",
        # Mixed case, '_', '=' and uppercase break the DNS-1123 shape.
        "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7",
        "kubernetes-mcp-writer-645954c84c-52z2m_x",
        "kubernetes-mcp-writer-645954c84c-52z2m=",
        "Kubernetes-mcp-writer-645954c84c-52z2m",
    ):
        assert redact_text(value) == "[REDACTED]"
        assert redact({"message": value}) == {}


def test_kubernetes_name_exemption_respects_length_bounds():
    base = "k7x2m9q4t8r1y6u3i5o0p2a4s6d8f0g1h2j3w5z7"
    segmented = "-".join(base[i:i + 10] for i in range(0, len(base), 10))
    assert redact_text(segmented) == segmented
    over_name = "-".join([segmented] * 7)  # 307 chars, past the 253 bound
    assert redact_text(over_name) == "[REDACTED]"
    over_namespace = "-".join([segmented] * 4)  # 175 chars, past the 63 bound
    assert redact_text(f"{over_namespace}/checkout-c5d468fff-bfz7l") == "[REDACTED]"


def test_kubernetes_name_exemption_still_loses_explicit_credentials():
    pod = "kubernetes-mcp-writer-645954c84c-52z2m"
    text = f"pod {pod} uses {TOKEN}"
    assert redact_text(text) == f"pod {pod} uses [REDACTED]"
    assert redact({"message": f"{pod} {TOKEN}"}) == {}


def test_registered_secret_with_kubernetes_name_shape_is_still_scrubbed():
    from karto.redact import register_secret

    # The exemption's ceiling: this credential is shaped exactly like a DNS
    # name with short hyphenated segments, so only registration catches it.
    secret = "checkout-session-signing-key-prod-2026"
    register_secret(secret)
    assert redact_text(secret) == "[REDACTED]"
    assert redact_text(f"key {secret} leaked") == "key [REDACTED] leaked"
    assert redact({"message": secret}) == {"message": "[REDACTED]"}


def test_reviewed_metric_names_are_the_mapped_series():
    from karto.mapper import _CONTAINER_METRIC_UNITS
    from karto.redact import REVIEWED_METRIC_NAMES

    assert REVIEWED_METRIC_NAMES == set(_CONTAINER_METRIC_UNITS)


# Regression found in a live OOMKill drill:
# Before this fix, redact_text() replaced the proxy's own 32-hex scope_id/run_id,
# Prometheus metric names in free text, and multi-segment repo file paths with
# [REDACTED].
DRILL_SCOPE_ID = "bf9954d8b37044fd9bdf5c1503a7d022"
DRILL_RUN_ID = "b52b17b2a72a4980946e51a46281094f"
DRILL_BRIEF_LINES_AFTER = (
    # brief.md:34 — before: "(pod cgroup [REDACTED] jumped from 33.29 MiB to 142.74 MiB ...)"
    "mcgp-demo/checkout-c5d468fff-6r27l restarted twice between 2026-11-19T17:26:30Z "
    "and 17:26:43Z due to container OOMKilled (exitCode 137) against its 128Mi memory "
    "limit (pod cgroup container_memory_max_usage_bytes jumped from 33.29 MiB to "
    "142.74 MiB while node claw-worker retained ~10.7 GiB MemAvailable).",
    # brief.md:37 — before: "- Scope ID: [REDACTED] (generation 1, run_id [REDACTED])"
    f"- Scope ID: {DRILL_SCOPE_ID} (generation 1, run_id {DRILL_RUN_ID})",
    # brief.md:42 — before: "... only touched [REDACTED]* and should not be reverted."
    "Similarly, ArgoCD's latest homelab sync commit "
    "f657d68eb49014982a8dc3fe7b852256bf6a1f66 (PR #311) only touched "
    "infrastructure/mcp-context-graph/* and should not be reverted.",
    # brief.md:54 — before: "... in alterminder/homelab ([REDACTED].yaml) via PR ..."
    "3. If memory spikes >128Mi are expected for checkout, raise "
    "spec.template.spec.containers[0].resources.limits.memory from 128Mi to 256Mi "
    "in alterminder/homelab (applications/mcgp-demo/deployment.yaml) via PR and "
    "let ArgoCD (argocd/mcgp-demo) sync:",
    # brief.md:56 — before: "   # edit [REDACTED].yaml: limits.memory 128Mi -> 256Mi"
    "   # edit applications/mcgp-demo/deployment.yaml: limits.memory 128Mi -> 256Mi",
    # brief.md:57 — before: "   git add [REDACTED].yaml"
    "   git add applications/mcgp-demo/deployment.yaml",
)
DRILL_BRIEF_LINES_BEFORE = (
    "mcgp-demo/checkout-c5d468fff-6r27l restarted twice between 2026-11-19T17:26:30Z "
    "and 17:26:43Z due to container OOMKilled (exitCode 137) against its 128Mi memory "
    "limit (pod cgroup [REDACTED] jumped from 33.29 MiB to "
    "142.74 MiB while node claw-worker retained ~10.7 GiB MemAvailable).",
    "- Scope ID: [REDACTED] (generation 1, run_id [REDACTED])",
    "Similarly, ArgoCD's latest homelab sync commit "
    "f657d68eb49014982a8dc3fe7b852256bf6a1f66 (PR #311) only touched "
    "[REDACTED]* and should not be reverted.",
    "3. If memory spikes >128Mi are expected for checkout, raise "
    "spec.template.spec.containers[0].resources.limits.memory from 128Mi to 256Mi "
    "in alterminder/homelab ([REDACTED].yaml) via PR and "
    "let ArgoCD (argocd/mcgp-demo) sync:",
    "   # edit [REDACTED].yaml: limits.memory 128Mi -> 256Mi",
    "   git add [REDACTED].yaml",
)


def test_drill_brief_lines_survive_redaction():
    for before, after in zip(DRILL_BRIEF_LINES_BEFORE, DRILL_BRIEF_LINES_AFTER, strict=True):
        assert "[REDACTED]" in before
        assert "[REDACTED]" not in after
        cleaned = redact_text(after, allowed_ids=(DRILL_SCOPE_ID, DRILL_RUN_ID))
        assert cleaned == after


def test_minted_ids_pass_by_exact_value_only():
    from karto.redact import register_minted_id, register_secret

    minted_call_id = "1368ceab67534d5fa26429b9e90448ac"
    unminted_hex = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    assert redact_text(unminted_hex) == "[REDACTED]"
    assert redact({"token_hex": unminted_hex}) == {}
    # Without allowed_ids or registration, even the drill's 32-hex IDs stay redacted.
    assert redact_text(DRILL_SCOPE_ID) == "[REDACTED]"
    assert redact_text(DRILL_RUN_ID) == "[REDACTED]"

    assert register_minted_id(minted_call_id) == minted_call_id
    assert redact_text(f"call_id {minted_call_id} recorded") == f"call_id {minted_call_id} recorded"
    assert redact({"call_id": minted_call_id}) == {"call_id": minted_call_id}
    # A different 32-hex string is still redacted (no broad 32-hex rule).
    assert redact_text(f"call_id {minted_call_id} secret {unminted_hex}") == (
        f"call_id {minted_call_id} secret [REDACTED]"
    )
    # Non-32-hex strings cannot sneak in through register_minted_id or allowed_ids.
    secret = "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7"
    register_minted_id(secret)
    assert redact_text(secret, allowed_ids=(secret,)) == "[REDACTED]"
    # Registered known secrets still win even if they happen to be 32-hex.
    secret_hex = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
    register_secret(secret_hex)
    assert redact_text(secret_hex, allowed_ids=(secret_hex,)) == "[REDACTED]"


def test_snake_case_metric_names_survive_in_free_text():
    for name in (
        "container_memory_max_usage_bytes",
        "container_memory_working_set_bytes",
        "container_cpu_usage_seconds_total",
        "kube_pod_container_status_restarts_total",
        "prometheus_tsdb_head_samples_appended_total",
        "container_fs_reads_bytes_total",
        "http_server_request_duration_seconds_bucket",
        "http_server_request_duration_seconds",
        "http_server_request_duration_count",
        "http_server_request_duration_sum",
        "http_server_request_success_ratio",
        "http_server_transport_connection_info",
        "http_server_request_duration_created",
    ):
        assert redact_text(name) == name
        assert redact_text(f"metric {name} spiked") == f"metric {name} spiked"
        assert redact({"message": f"metric {name} spiked"}) == {
            "message": f"metric {name} spiked"
        }

    # Underscore passphrases without a Prometheus metric suffix, digits,
    # consonant gibberish, uppercase, or overlong segments stay redacted.
    for suspect in (
        "correct_horse_battery_staple_orange",
        "abcdefghijklmnop_qrstuvwxyzabcdef",
        "metric_with_1234567890_digits_total",
        "qxzjkvbwmfnrtypl_cvbnmkljhgfdsaqw_total",
        "zxcvbnm_qwerty_asdfgh_jklmnp_qrstvw_total",
        "ab_cd_ef_gh_ij_kl_mn_op_qr_st_uv_wx_total",
        "Container_Memory_Max_Usage_Bytes_Total",
        "prefix_abcdefghijklmnopqrstuvwxyz_total",
    ):
        assert redact_text(suspect) == "[REDACTED]"


def test_repo_file_paths_survive_entropy_redaction():
    for path in (
        "applications/mcgp-demo/deployment.yaml",
        "infrastructure/mcp-context-graph/",
        "infrastructure/mcp-context-graph/*",
        "applications/checkout/deployment.yaml",
        "clusters/homelab-k8s/overlays/full/",
    ):
        assert redact_text(path) == path
        assert redact_text(f"git add {path}") == f"git add {path}"
    assert redact({"path": "applications/mcgp-demo/deployment.yaml"}) == {
        "path": "applications/mcgp-demo/deployment.yaml"
    }
    assert redact({"dir": "infrastructure/mcp-context-graph/"}) == {
        "dir": "infrastructure/mcp-context-graph/"
    }


def test_negative_secrets_remain_redacted_after_brief_exemptions():
    unminted_hex = "4f8a2c6e1b9d0375a2e4c8f1b6d90375"
    slash_secret_b64 = "aB3/dE6fG9/hI2jK5lM8nO1pQ4rS7tU0vW3xY6z="
    slash_secret_trailing = "a1b2c3d4/e5f6g7h8/i9j0k1l2/m3n4o5p6/"
    slash_secret_lower = "apps/k7x2m9q4t8r1y6u3i5o0p/deployment.yaml"
    slash_secret_long_alpha = "apps/qwertyuiopasdfghjklzxcvbnm/deployment.yaml"
    slash_secret_double = "applications//mcgp-demo/deployment.yaml"
    aws_key = "AKIAIOSFODNN7EXAMPLE"
    gh_token = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    gh_pat = "github_pat_11ABCDEFG0123456789_abcdefghijklmnop"
    jwt_token = (
        "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9"
        ".eyJzdWIiOiJmaXhlciIsImV4cCI6OTk5OTk5OTk5OX0"
        ".sig1234567890abcdef"
    )

    for secret in (
        unminted_hex,
        slash_secret_b64,
        slash_secret_trailing,
        aws_key,
        gh_token,
        gh_pat,
        jwt_token,
    ):
        assert redact_text(secret, allowed_ids=(DRILL_SCOPE_ID, DRILL_RUN_ID)) == "[REDACTED]"
        assert redact({"message": secret}) == {}

    assert redact_text(slash_secret_lower) == "[REDACTED].yaml"
    assert redact_text(slash_secret_long_alpha) == "[REDACTED].yaml"
    assert redact_text(slash_secret_double) == "[REDACTED].yaml"


@pytest.fixture
def forwarded(monkeypatch):
    from karto import redact as redact_module

    monkeypatch.setattr(redact_module, "_forwarded_seen", set())
    monkeypatch.setattr(redact_module, "_forwarded_buckets", [])
    monkeypatch.setattr(redact_module, "_forwarded_open", [])
    monkeypatch.setattr(redact_module, "_forwarded_open_count", 0)
    monkeypatch.setattr(redact_module, "_forwarded_open_re", None)
    return redact_module


def test_forwarded_basic_credential_scrubs_raw_decoded_and_url_forms(forwarded):
    import base64
    from urllib.parse import quote, quote_plus

    from karto.config import credential_forms

    password = "p@ss w0rd+one/two"
    value = "Basic " + base64.b64encode(f"demo:{password}".encode()).decode()
    forwarded.register_forwarded_secret(credential_forms(value))
    for text in (value, f"demo:{password}", password, quote(password, safe=""), quote_plus(password)):
        assert forwarded.scrub_known(f"leak {text} end") == "leak [REDACTED] end"
    assert forwarded.redact({"message": f"upstream said {password}"}) == {"message": "upstream said [REDACTED]"}


def test_forwarded_registration_deduplicates(forwarded):
    forwarded.register_secret("configured-passphrase-two")
    forwarded.register_forwarded_secret("configured-passphrase-two")
    forwarded.register_forwarded_secret("rotated-token-dedupe-abcdefgh")
    forwarded.register_forwarded_secret("rotated-token-dedupe-abcdefgh")
    assert forwarded._forwarded_seen == {"rotated-token-dedupe-abcdefgh"}
    assert forwarded._forwarded_open_count == 1
    assert forwarded.scrub_known("configured-passphrase-two") == "[REDACTED]"


def test_forwarded_rotation_retains_every_value_and_configured_secrets(forwarded):
    forwarded.register_secret("configured-passphrase-one")
    tokens = [f"rotated-token-{i:04d}-abcdefgh" for i in range(300)]
    for token in tokens:
        forwarded.register_forwarded_secret(token)
    # Nothing is evicted: the first value is still scrubbed after 300 rotations.
    assert forwarded._forwarded_seen == set(tokens)
    assert forwarded.scrub_known(tokens[0]) == "[REDACTED]"
    assert forwarded.scrub_known(tokens[-1]) == "[REDACTED]"
    assert forwarded.scrub_known("configured-passphrase-one") == "[REDACTED]"


def test_forwarded_buckets_are_append_only(forwarded):
    for index in range(forwarded._FORWARDED_CHUNK):
        forwarded.register_forwarded_secret(f"rotated-token-{index:04d}-abcdefgh")
    sealed = list(forwarded._forwarded_buckets)
    assert len(sealed) == 1
    for index in range(forwarded._FORWARDED_CHUNK, 3 * forwarded._FORWARDED_CHUNK):
        forwarded.register_forwarded_secret(f"rotated-token-{index:04d}-abcdefgh")
    assert forwarded._forwarded_buckets[:1] == sealed
    assert forwarded._forwarded_buckets[0] is sealed[0]
    assert len(forwarded._forwarded_buckets) == 3
    assert forwarded.scrub_known("rotated-token-0000-abcdefgh") == "[REDACTED]"


def test_forwarded_capture_cost_stays_flat_over_rotation(forwarded):
    import time

    permanent_before = forwarded._known_re
    batches = []
    sealed_before = None
    for batch in range(5):
        if batch == 4:
            sealed_before = list(forwarded._forwarded_buckets)
        start = time.perf_counter()
        for index in range(100):
            forwarded.register_forwarded_secret(f"rotated-token-{batch * 100 + index:04d}-abcdefgh")
        batches.append(time.perf_counter() - start)
    # Rotation never rebuilds the permanent pattern or any sealed bucket.
    assert forwarded._known_re is permanent_before
    assert forwarded._forwarded_buckets[: len(sealed_before)] == sealed_before
    assert all(a is b for a, b in zip(forwarded._forwarded_buckets, sealed_before))
    assert batches[-1] <= max(batches[0] * 3, 0.05), batches
    assert forwarded.scrub_known("rotated-token-0000-abcdefgh") == "[REDACTED]"
    assert forwarded.scrub_known("rotated-token-0499-abcdefgh") == "[REDACTED]"


def test_forwarded_superstring_matches_longest_first(forwarded):
    forwarded.register_forwarded_secret("secret-token-1234")
    forwarded.register_forwarded_secret("secret-token-1234-extended")
    assert forwarded.scrub_known("leak secret-token-1234-extended end") == "leak [REDACTED] end"
    assert forwarded.scrub_known("leak secret-token-1234 end") == "leak [REDACTED] end"


def test_forwarded_superstring_matches_longest_first_across_buckets(forwarded):
    forwarded.register_forwarded_secret("secret-token-1234")
    for index in range(forwarded._FORWARDED_CHUNK):
        forwarded.register_forwarded_secret(f"filler-token-{index:04d}-abcdefgh")
    forwarded.register_forwarded_secret("secret-token-1234-extended")
    assert len(forwarded._forwarded_buckets) >= 1
    assert forwarded.scrub_known("leak secret-token-1234-extended end") == "leak [REDACTED] end"
    forwarded.register_forwarded_secret("another-token-5678")
    forwarded.register_forwarded_secret("another-token-5678-extended")
    assert forwarded.scrub_known("leak another-token-5678-extended end") == "leak [REDACTED] end"


def test_pinned_call_forms_scrub_until_the_call_ends(forwarded):
    forwarded.pin_credential_forms(["pinned-passphrase-value"])
    assert forwarded.scrub_known("pinned-passphrase-value") == "pinned-passphrase-value"
    token = forwarded.begin_pinned_call()
    try:
        forwarded.pin_credential_forms(["pinned-passphrase-value"])
        assert forwarded.scrub_known("leak pinned-passphrase-value end") == "leak [REDACTED] end"
    finally:
        forwarded.end_pinned_call(token)
    assert forwarded.scrub_known("pinned-passphrase-value") == "pinned-passphrase-value"


def test_stdio_env_credentials_are_scrubbed(tmp_path, monkeypatch):
    """A token handed to a stdio upstream through env: is redacted like a
    header credential, so an upstream error that echoes it stays clean."""
    import yaml

    from karto.config import load_settings, mcp_config

    token = "Grafana-svc-account-Tok3n"
    monkeypatch.setenv("KARTO_TEST_SERVICE_TOKEN", token)
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump({
        "mappings": str(Path(__file__).resolve().parents[1] / "mappings"),
        "upstreams": {"grafana": {
            "prefix": "grafana",
            "command": ["python", "-m", "karto.stubs.fixtures", "grafana"],
            "env": ["KARTO_TEST_SERVICE_TOKEN"],
        }},
    }), encoding="utf-8")
    mcp_config(load_settings(config))
    assert token not in redact_text(f"upstream error: bad token {token}")
