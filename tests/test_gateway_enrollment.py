# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def enrollment():
    assert (Path(__file__).parents[1] / "deploy/tailscale_enroll.py").exists(), "enrollment implementation missing"
    return importlib.import_module("deploy.tailscale_enroll")


POLICY = """// owner notes
{
  "tagOwners": {"tag:pi-gateway": ["autogroup:admin"]},
  "grants": [{"src": ["*"], "dst": ["*"], "ip": ["*"]},],
}
"""


def harness(monkeypatch, enrollment, *, enrolled=False, fail=None, synced=False, policy=POLICY):
    commands, requests = [], []
    posted = []

    def command(argv, *, input=None):
        commands.append((list(argv), input))
        if argv[0] == "pass" and argv[1] == "show":
            return "tskey-api-test-only"
        if argv[0] == "pass" and argv[1] == "insert":
            if fail == "vault" and "Enrollment/" in argv[-1]:
                raise enrollment.EnrollmentError("vault unavailable")
            return ""
        if argv[0] == "ssh" and argv[-1].endswith("tailscale-status"):
            return json.dumps({"enrolled": enrolled, "device_id": "a" * 32,
                               "policy_synced": synced, "routes": ["192.168.8.0/24"]})
        if argv[0] == "ssh" and argv[-1].endswith((" readvertise", " policy-synced")):
            return ""
        if argv[0] == "ssh" and argv[-1].endswith("enroll"):
            if fail == "ssh":
                raise enrollment.EnrollmentError("SSH failed")
            return ""
        pytest.fail(f"unexpected subprocess: {argv[0]}")

    def api(token, method, path, body=None):
        requests.append((token, method, path, body))
        if method == "POST":
            return {"id": "test-key-id", "key": "tskey-auth-test-only"}
        if path.endswith("/users"):
            return {"users": [{"loginName": "owner@example.com", "role": "owner"},
                              {"loginName": "member@example.com", "role": "member"}]}
        return {}

    def policy_get(token, tailnet):
        commands.append((["policy-get"], None))
        return policy, '"etag-1"'

    def policy_post(token, tailnet, document, etag):
        commands.append((["policy-post"], None))
        posted.append((document, etag))

    monkeypatch.setattr(enrollment, "command", command)
    monkeypatch.setattr(enrollment, "api", api)
    monkeypatch.setattr(enrollment, "policy_get", policy_get)
    monkeypatch.setattr(enrollment, "policy_post", policy_post)
    harness.posted = posted
    return commands, requests


def test_existing_identity_never_reads_vault_or_creates_key(enrollment, monkeypatch):
    commands, requests = harness(monkeypatch, enrollment, enrolled=True, synced=True)
    enrollment.enroll("pi@192.0.2.1", "192.0.2.1", "a" * 32, "example.net", "vault/api")
    assert len(commands) == 1
    assert not requests


def test_single_use_persistent_device_key_is_vaulted_then_sent_privately(enrollment, monkeypatch):
    commands, requests = harness(monkeypatch, enrollment)
    enrollment.enroll("pi@192.0.2.1", "192.0.2.1", "a" * 32, "example.net", "vault/api")
    payload = next(r[3] for r in requests if r[1] == "POST")
    assert payload["expirySeconds"] == 600
    assert payload["capabilities"]["devices"]["create"] == {
        "reusable": False, "ephemeral": False, "preauthorized": True, "tags": ["tag:pi-gateway"],
    }
    vault_index = next(i for i, (argv, _) in enumerate(commands)
                       if argv[:2] == ["pass", "insert"] and "Enrollment/" in argv[-1])
    ssh_index = next(i for i, (argv, _) in enumerate(commands) if argv[-1].endswith(" enroll"))
    assert vault_index < ssh_index
    assert commands[vault_index][0][-1] == "Keekar/Tailscale/Enrollment/" + "a" * 32
    assert commands[ssh_index][1] == "tskey-auth-test-only\n"
    assert all("tskey-" not in " ".join(argv) for argv, _ in commands)
    assert all("tskey-api" not in (stdin or "") for argv, stdin in commands if argv[0] == "ssh")


@pytest.mark.parametrize("failure", ["vault", "ssh"])
def test_failed_storage_or_enrollment_revokes_unused_key(enrollment, monkeypatch, failure):
    commands, requests = harness(monkeypatch, enrollment, fail=failure)
    with pytest.raises(enrollment.EnrollmentError):
        enrollment.enroll("pi@192.0.2.1", "192.0.2.1", "a" * 32, "example.net", "vault/api")
    assert requests[-1][1:3] == ("DELETE", "tailnet/example.net/keys/test-key-id")
    if failure == "vault":
        assert not any(argv[-1].endswith(" enroll") for argv, _ in commands)


def test_invalid_ssh_host_is_rejected_before_commands(enrollment, monkeypatch):
    commands, _ = harness(monkeypatch, enrollment)
    with pytest.raises(enrollment.EnrollmentError):
        enrollment.enroll("-oProxyCommand=bad", "pi", "a" * 32, "example.net", "vault/api")
    assert not commands


def test_policy_merge_is_additive_and_idempotent(enrollment):
    policy = enrollment.parse_hujson(POLICY)
    merged, changed = enrollment.policy_with_gateway(policy, "owner@example.com", ["192.168.8.0/24", "2001:db8::/64"])
    assert changed
    assert merged["tagOwners"]["tag:pi-gateway"] == ["autogroup:admin"]
    assert {"src": ["*"], "dst": ["*"], "ip": ["*"]} in merged["grants"]
    assert merged["autoApprovers"]["routes"]["2001:db8::/64"] == ["tag:pi-gateway"]
    assert merged["autoApprovers"]["exitNode"] == ["tag:pi-gateway"]
    assert {"action": "accept", "src": ["owner@example.com"], "dst": ["tag:pi-gateway"],
            "users": ["root"]} in merged["ssh"]
    assert enrollment.policy_with_gateway(merged, "owner@example.com", ["192.168.8.0/24", "2001:db8::/64"])[1] is False


def test_hujson_parser_keeps_comment_markers_inside_strings(enrollment):
    text = '{"a": "http://x/*y*/", // c\n /* b */ "b": [1, 2,],}'
    assert enrollment.parse_hujson(text) == {"a": "http://x/*y*/", "b": [1, 2]}


def test_enrolled_but_unsynced_backs_up_policy_then_readvertises(enrollment, monkeypatch):
    commands, requests = harness(monkeypatch, enrollment, enrolled=True)
    enrollment.enroll("pi@192.0.2.1", "192.0.2.1", "a" * 32, "-", "vault/api")
    names = [argv[0] if argv[0] != "ssh" else argv[-1].split()[-1] for argv, _ in commands]
    backup = next(i for i, (argv, _) in enumerate(commands)
                  if argv[:2] == ["pass", "insert"] and "PolicyBackup/" in argv[-1])
    assert commands[backup][1] == POLICY
    assert backup < names.index("policy-post") < names.index("readvertise") < names.index("policy-synced")
    assert harness.posted[0][1] == '"etag-1"'
    assert not any(r[1] == "POST" for r in requests)


def test_unchanged_policy_is_not_rewritten(enrollment, monkeypatch):
    merged, _ = enrollment.policy_with_gateway(enrollment.parse_hujson(POLICY), "owner@example.com", ["192.168.8.0/24"])
    commands, _ = harness(monkeypatch, enrollment, enrolled=True, policy=json.dumps(merged))
    enrollment.enroll("pi@192.0.2.1", "192.0.2.1", "a" * 32, "-", "vault/api")
    assert not harness.posted
    assert not any("PolicyBackup/" in argv[-1] for argv, _ in commands)
    assert any(argv[-1].endswith(" policy-synced") for argv, _ in commands)


def test_admin_login_override_must_be_an_email(enrollment, monkeypatch):
    harness(monkeypatch, enrollment, enrolled=True)
    with pytest.raises(enrollment.EnrollmentError, match="login"):
        enrollment.enroll("pi@192.0.2.1", "192.0.2.1", "a" * 32, "-", "vault/api", admin_login="not an email")
