import base64
import copy
import hashlib
import io
import json
import re
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from foxforge import worker_protocol as p
from foxforge.control_plane import ControlPlane
from foxforge.storage_ops import backup, verify_directory
from foxforge.control_plane import ControlPlaneError
from foxforge.worker_controller import ArtifactPersistenceError, WorkerController
from foxforge.worker_demo import exercise
from foxforge.worker_docker import ContainerCleanupError, DockerSandbox, cleanup_expired, environment
from foxforge.worker_fixture import PROFILE_DIGEST, repository
from foxforge.worker_runtime import WorkerRuntime


@pytest.fixture
def context(tmp_path):
    controller_key, worker_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    clock = [2000000000]
    cp = ControlPlane(tmp_path / "foxforge.db")
    c = WorkerController(cp, controller_key, trusted_actor_ids={17}, clock=lambda: clock[0])
    identity = {"worker_id": "test_worker", "public_key": p.public_key(worker_key), "capabilities": ["quality.assurance"], "concurrency": 1}
    c.register(p.sign(identity, "test_worker", worker_key), trusted_public_key=p.public_key(worker_key))
    raw = c.issue_fixture("test_worker", actor_id=17)
    assignment = p.verify(raw, "controller", p.public_key(controller_key))
    return c, controller_key, worker_key, clock, assignment, raw


def event(context, kind="accepted", *, sequence=1, data=None, usage=None):
    c, ck, wk, clock, a, raw = context
    value = {"kind": kind, "assignment_id": a["assignment_id"], "attempt_id": a["attempt_id"], "worker_id": a["worker_id"],
             "assignment_digest": p.digest(a), "sequence": sequence, "usage": usage or {"requests": 0, "tokens": 0},
             "data": data or {"checkpoint": "accepted"}}
    return p.sign(value, a["worker_id"], wk)


class SuccessSandbox:
    calls = 0
    def run(self, assignment, *, cancelled):
        self.calls += 1
        return {"status": "succeeded", "reason": "validated", "evidence": [
            {"operation": "validation.execute", "target": "calculator-tests", "parameters_digest": "a"*64, "outcome": "succeeded"}],
            "artifacts": {"validation.txt": b"Ran 2 tests\nOK\n"}}


def test_real_signatures_reject_forgery_and_envelope_changes(context):
    c, ck, wk, clock, a, raw = context
    outer = p.decode(raw)
    outer["payload"]["budgets"]["tokens"] += 1
    with pytest.raises(p.ProtocolError, match="Unauthenticated"):
        p.verify(p.canonical(outer), "controller", p.public_key(ck))
    with pytest.raises(p.ProtocolError):
        c.ingest(p.sign(p.decode(event(context))["payload"], "test_worker", Ed25519PrivateKey.generate()))
    assert c.attempt(a["attempt_id"])["state"] == "issued"


@pytest.mark.parametrize("mutate", [
    lambda a: a.update(extra="injected"), lambda a: a.update(task_id="task_live_issue"),
    lambda a: a.update(capability="infrastructure.admin"), lambda a: a.update(kind={}),
    lambda a: a.update(policy_version=True), lambda a: a.update(operations=["shell.execute"]),
    lambda a: a.update(read_paths=["../secret"]), lambda a: a.update(write_paths=["/etc/passwd"]),
    lambda a: a["repository"].update(id=True), lambda a: a["repository"].update(base_sha="dev"),
    lambda a: a["approval"].update(action="plan"), lambda a: a["approval"].update(repository_id=2),
    lambda a: a["budgets"].update(tokens=4097), lambda a: a.update(expires_at=a["issued_at"]+301),
    lambda a: a["parameters"].update(command="rm"), lambda a: a.update(operations=["workspace.write"]),
])
def test_assignment_cannot_expand_scope_or_budget(context, mutate):
    a = copy.deepcopy(context[4])
    mutate(a)
    with pytest.raises(p.ProtocolError):
        p.validate_assignment(a)


@pytest.mark.parametrize("raw", [b'{"a":1,"a":2}', b'{"a":NaN}', b"[", b'"'+b"x"*65536+b'"', b"\xff", b"["*2000], ids=["duplicate", "nan", "truncated", "oversized", "encoding", "depth"])
def test_bad_or_oversized_wire_json(raw):
    with pytest.raises(p.ProtocolError):
        p.decode(raw)


def test_identity_registration_is_not_self_authorization(context):
    c, ck, wk, clock, a, raw = context
    key = Ed25519PrivateKey.generate()
    identity = {"worker_id": "rogue", "public_key": p.public_key(key), "capabilities": ["quality.assurance"], "concurrency": 1}
    with pytest.raises(p.ProtocolError):
        c.register(p.sign(identity, "rogue", key), trusted_public_key=p.public_key(wk))
    with pytest.raises(p.ProtocolError):
        c.issue_fixture("rogue", actor_id=17)
    with pytest.raises(p.ProtocolError):
        c.issue_fixture("test_worker", actor_id=999)


def test_duplicate_acceptance_and_global_capacity(context):
    c, ck, wk, clock, a, raw = context
    assert c.ingest(event(context)) == "accepted"
    with pytest.raises(p.ProtocolError, match="Replay"):
        c.ingest(event(context))
    with pytest.raises(p.ProtocolError, match="concurrency"):
        c.issue_fixture("test_worker", actor_id=17)
    assert c.attempt(a["attempt_id"])["sequence"] == 1


def test_expired_attempt_cannot_complete_or_replay_after_restart(context):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    clock[0] = a["expires_at"]
    with pytest.raises(p.ProtocolError, match="expired"):
        c.ingest(event(context, "checkpoint", sequence=2, data={"checkpoint": "sandbox_finished"}))
    reopened = WorkerController(ControlPlane(c.store.path), ck, trusted_actor_ids={17}, clock=lambda: clock[0])
    assert reopened.recover_expired() == [a["attempt_id"]]
    assert reopened.attempt(a["attempt_id"])["state"] == "interrupted"
    assert reopened.recover_expired() == []


def test_cancel_is_signed_scoped_and_invalidates_late_results(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    cancel = c.cancel(a["attempt_id"], actor_id=17)
    runtime = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    assert runtime.cancellation(cancel, a)
    with pytest.raises(p.ProtocolError):
        runtime.cancellation(p.sign(p.decode(cancel)["payload"], "controller", wk), a)
    with pytest.raises(p.ProtocolError):
        c.ingest(event(context, "checkpoint", sequence=2, data={"checkpoint": "sandbox_finished"}))
    assert c.attempt(a["attempt_id"])["state"] == "cancelled"


def test_runtime_success_durable_artifacts_and_duplicate_prevention(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    runtime = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    sandbox = SuccessSandbox()
    assert runtime.run(raw, sandbox, c.ingest) == "succeeded"
    persisted = c.attempt(a["attempt_id"])
    assert persisted["requests"] == 1 and persisted["tokens"] == 200
    artifact = tmp_path / "artifacts" / a["task_id"] / a["attempt_id"] / "validation.txt"
    assert artifact.read_bytes() == b"Ran 2 tests\nOK\n"
    reopened = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    with pytest.raises(p.ProtocolError, match="Replayed"):
        reopened.run(raw, sandbox, c.ingest)
    assert sandbox.calls == 1
    copy_dir = tmp_path.parent / (tmp_path.name + "-backup")
    backup(tmp_path, copy_dir)
    assert verify_directory(copy_dir)["counts"]["worker_attempts_v1"] == 1
    assert verify_directory(copy_dir)["counts"]["worker_events_v1"] >= 4


def test_worker_crash_reserves_attempt_and_never_restarts_it(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    class Crash:
        def run(self, *args, **kwargs):
            raise OSError("synthetic crash")
    runtime = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    with pytest.raises(OSError):
        runtime.run(raw, Crash(), c.ingest)
    assert c.attempt(a["attempt_id"])["state"] == "accepted"
    with pytest.raises(p.ProtocolError, match="Replayed"):
        runtime.run(raw, SuccessSandbox(), c.ingest)


def test_artifact_forgery_is_rejected_without_completing_task(context):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    data = {"status": "failed", "reason": "validation_failed", "artifacts": [{"path": "result.txt", "sha256": "0"*64, "size": 4}]}
    with pytest.raises(p.ProtocolError, match="integrity"):
        c.ingest(event(context, "failure", sequence=2, data=data), artifacts={"result.txt": b"fake"})
    assert c.attempt(a["attempt_id"])["sequence"] == 1


def test_unauthorized_tool_evidence_and_budget_reset_are_rejected(context):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    evidence = {"operation": "workspace.write", "target": "calculator.py", "parameters_digest": "a"*64, "outcome": "succeeded"}
    with pytest.raises(p.ProtocolError, match="scope"):
        c.ingest(event(context, "tool", sequence=2, data=evidence))
    evidence["outcome"] = "denied"
    c.ingest(event(context, "tool", sequence=2, data=evidence, usage={"requests": 1, "tokens": 200}))
    with pytest.raises(p.ProtocolError, match="accounting"):
        c.ingest(event(context, "checkpoint", sequence=3, data={"checkpoint": "sandbox_finished"}))
    with pytest.raises(p.ProtocolError, match="accounting"):
        c.ingest(event(context, "checkpoint", sequence=3, data={"checkpoint": "sandbox_finished"}, usage={"requests": 2, "tokens": 600}))


@pytest.mark.parametrize("scenario,expected", [("unavailable", "inference_unavailable"), ("success", "inference_budget")])
def test_unavailable_inference_and_empty_budget_never_launch_sandbox(tmp_path, scenario, expected):
    class Forbidden:
        def run(self, *a, **kw):
            pytest.fail("Sandbox must not launch")
    if scenario == "unavailable":
        result = exercise(tmp_path / "demo", Forbidden(), scenario=scenario)
        assert result["state"] == "failed" and result["requests"] == 0
        assert result["result"]["data"]["reason"] == expected
    else:
        ck, wk = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        cp = ControlPlane(tmp_path / "foxforge.db")
        c = WorkerController(cp, ck, trusted_actor_ids={1})
        identity = {"worker_id": "worker", "public_key": p.public_key(wk), "capabilities": ["quality.assurance"], "concurrency": 1}
        c.register(p.sign(identity, "worker", wk), trusted_public_key=p.public_key(wk))
        raw = c.issue_fixture("worker", actor_id=1, budgets={**p.MAXIMA, "requests": 0})
        runtime = WorkerRuntime("worker", wk, p.public_key(ck), tmp_path / "inbox.db")
        assert runtime.run(raw, Forbidden(), c.ingest) == "failed"


def test_sandbox_command_has_no_mounts_network_credentials_or_privileges(context, monkeypatch):
    sandbox = DockerSandbox.__new__(DockerSandbox)
    sandbox.exe, sandbox.image = "docker", "sha256:" + "a"*64
    command = sandbox.command(context[4], "foxforge-fixture-test")
    assert "--network=none" in command and "--read-only" in command and "--cap-drop=ALL" in command
    assert "--pull=never" in command
    assert "--user=11001:11001" in command and "--log-driver=none" in command
    assert not any(x in command for x in ("-v", "--volume", "--mount", "--privileged", "--env-file", "-e"))
    assert any(x.startswith("--memory=") for x in command) and any(x.startswith("--pids-limit=") for x in command)
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-inherited")
    monkeypatch.setenv("DOCKER_HOST", "unapproved-host")
    assert "OPENAI_API_KEY" not in environment() and "DOCKER_HOST" not in environment()


def test_control_plane_mode_rejects_all_new_execution_paths(tmp_path, monkeypatch):
    from foxforge import worker_sandbox
    monkeypatch.setenv("FOXFORGE_CONTROL_PLANE_ONLY", "1")
    with pytest.raises(RuntimeError, match="control-plane"):
        DockerSandbox()
    with pytest.raises(RuntimeError, match="control-plane"):
        WorkerRuntime("x", None, "a"*64, tmp_path / "must-not-exist.db")
    with pytest.raises(RuntimeError, match="control-plane"):
        exercise(tmp_path / "must-not-exist", SuccessSandbox())
    assert worker_sandbox.main() == 2
    assert not (tmp_path / "must-not-exist").exists()


def test_fixture_revision_is_immutable_and_sha_shaped():
    value = repository()
    assert value == repository() and len(value["base_sha"]) == 40
    assert value["name"] == "foxforge-fixtures/calculator"


def test_worker_rejects_a_changed_fixture_before_execution(context, tmp_path, monkeypatch):
    from foxforge import worker_fixture
    c, ck, wk, clock, a, raw = context
    runtime = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    monkeypatch.setitem(worker_fixture.FILES, "calculator.py", b"raise RuntimeError('changed fixture')\n")
    with pytest.raises(p.ProtocolError, match="fixture"):
        runtime.run(raw, SuccessSandbox(), c.ingest)
    assert c.attempt(a["attempt_id"])["state"] == "issued"


@pytest.mark.parametrize("name", ["../file", "/etc/passwd", "C:/file", "CON", "aux.txt", "file.", ".git/config", "a//b"])
def test_scoped_paths_are_portable_and_cannot_escape(name):
    with pytest.raises(p.ProtocolError):
        p.path(name)


def test_rejected_messages_are_audited_without_untrusted_payload(context):
    c, *_ = context
    with pytest.raises(p.ProtocolError):
        c.ingest(b'{"untrusted":"do-not-log-me"}')
    with c.store.connect() as db:
        row = db.execute("SELECT outcome,detail_json FROM audit_events WHERE event_type='worker.message_rejected'").fetchone()
    assert row["outcome"] == "denied" and "do-not-log-me" not in row["detail_json"]


def test_result_requires_independent_validation_step_and_matching_attempt(context):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    data = {"status": "succeeded", "reason": "validated", "artifacts": []}
    with pytest.raises(p.ProtocolError, match="validation evidence"):
        c.ingest(event(context, "result", sequence=2, data=data))
    value = p.decode(event(context))["payload"]
    value["attempt_id"] = "attempt_stale"
    with pytest.raises(p.ProtocolError, match="Unknown attempt"):
        c.ingest(p.sign(value, "test_worker", wk))


def test_cancel_before_launch_does_not_invoke_sandbox(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    sandbox = SuccessSandbox()
    runtime = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    assert runtime.run(raw, sandbox, c.ingest, cancelled=lambda: True) == "cancelled"
    assert sandbox.calls == 0 and c.attempt(a["attempt_id"])["state"] == "cancelled"


def test_failure_does_not_cancel_an_unrelated_worker(context):
    c, ck, wk, clock, a, raw = context
    other_key = Ed25519PrivateKey.generate()
    c.concurrency = 2
    identity = {"worker_id": "other", "public_key": p.public_key(other_key), "capabilities": ["quality.assurance"], "concurrency": 1}
    c.register(p.sign(identity, "other", other_key), trusted_public_key=p.public_key(other_key))
    other_raw = c.issue_fixture("other", actor_id=17)
    other = p.verify(other_raw, "controller", p.public_key(ck))
    c.ingest(event(context))
    c.ingest(event(context, "failure", sequence=2, data={"status": "failed", "reason": "inference_unavailable", "artifacts": []}))
    assert c.attempt(other["attempt_id"])["state"] == "issued"


def test_cleanup_cannot_remove_unrelated_container(monkeypatch):
    sandbox = DockerSandbox.__new__(DockerSandbox)
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: pytest.fail("Unowned container must never reach Docker"))
    with pytest.raises(p.ProtocolError, match="unowned"):
        sandbox.remove("another-project-container")


# ---- FF5-SEC-001: verified container removal (mocked Docker CLI; no daemon is touched) ----

ID64 = "a" * 64
NAME = "foxforge-fixture-" + "0" * 32


def done(code=0, out=b""):
    return subprocess.CompletedProcess([], code, out, b"")


class FakeDocker:
    """Scripted `docker` CLI. Each command maps to results (or exceptions); the last repeats."""
    def __init__(self, **script):
        self.script, self.calls = {k: list(v) for k, v in script.items()}, []
    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv[1:]))
        queue = self.script[argv[1]]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        return item
    def removals(self):
        return [call for call in self.calls if call[0] == "rm"]


def docker_box(monkeypatch, **script):
    box = DockerSandbox.__new__(DockerSandbox)
    box.exe, box.image, box.clock, box.unresolved = "docker", "sha256:" + "0" * 64, (lambda: 0), {}
    fake = FakeDocker(**script)
    monkeypatch.setattr("subprocess.run", fake)
    return box, fake


class FakeProcess:
    def __init__(self, stdout=b"", code=0, hang=False):
        self.stdin, self.stdout, self.stderr = io.BytesIO(), io.BytesIO(stdout), io.BytesIO()
        self.returncode, self.code, self.killed = (None if hang else code), code, False
    def poll(self):
        return self.returncode
    def kill(self):
        self.killed, self.returncode = True, -9
    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("docker", timeout)
        return self.returncode


def launch(monkeypatch, process):
    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: process)
    return process


SUCCESS_OUTPUT = json.dumps({"status": "succeeded", "reason": "validated", "evidence": [
    {"operation": "validation.execute", "target": "calculator-tests", "parameters_digest": "a" * 64, "outcome": "succeeded"}],
    "artifacts": {"validation.txt": base64.b64encode(b"Ran 2 tests\nOK\n").decode()}}).encode()

RM_OK = [done(0, NAME.encode())]
RM_FAILED = [done(1, b"")]
PS_ABSENT = [done(0, b"")]
PS_PRESENT = [done(0, ID64.encode() + b"\n")]


@pytest.mark.parametrize("script,state,reason", [
    (dict(rm=[done(1)], ps=[done(0, b"")]), "absent", None),
    (dict(rm=[subprocess.TimeoutExpired("docker", 15)], ps=[done(0, b"")]), "absent", None),
    (dict(rm=RM_OK, ps=PS_PRESENT), "removed", None),
    (dict(rm=RM_FAILED, ps=PS_PRESENT), None, "removal_failed_container_present"),
    (dict(rm=[subprocess.TimeoutExpired("docker", 15)], ps=[subprocess.TimeoutExpired("docker", 15)]), None, "removal_indeterminate_absence_unverified"),
    (dict(rm=[OSError("daemon")], ps=[OSError("daemon")]), None, "removal_indeterminate_absence_unverified"),
    (dict(rm=RM_FAILED, ps=[done(1, b"Cannot connect to the Docker daemon")]), None, "removal_failed_absence_unverified"),
    (dict(rm=RM_FAILED, ps=[done(0, b"not-an-id")]), None, "removal_failed_absence_ambiguous"),
], ids=["already-absent", "rm-timeout-but-absent", "removed", "nonzero-still-present", "timeout-unverified",
        "daemon-unavailable", "failed-absence-check", "ambiguous-absence"])
def test_removal_is_verified_and_never_inferred(monkeypatch, script, state, reason):
    box, fake = docker_box(monkeypatch, **script)
    if reason is None:
        assert box.remove(NAME) == state and not box.unresolved
    else:
        with pytest.raises(ContainerCleanupError) as caught:
            box.remove(NAME)
        assert caught.value.container == NAME and caught.value.reason == reason
        assert box.unresolved == {NAME: reason}
    assert all(call[-1] == NAME or call[0] == "ps" for call in fake.calls)
    assert any(call[:2] == ["rm", "-f"] for call in fake.calls)


def test_repeated_cleanup_is_safe_and_clears_only_on_verification(monkeypatch):
    box, fake = docker_box(monkeypatch, rm=[done(1), done(1), done(0)], ps=[done(1), done(0, b""), done(0, b"")])
    with pytest.raises(ContainerCleanupError):
        box.remove(NAME)
    assert NAME in box.unresolved
    assert box.remove(NAME) == "absent" and not box.unresolved   # absence now independently verified
    assert box.remove(NAME) == "removed"                         # repeating never fails or widens scope
    assert {tuple(call[-1:]) for call in fake.removals()} == {(NAME,)}


@pytest.mark.parametrize("identity", ["another-project-container", "foxforge-fixture-" + "g" * 32, "foxforge-fixture-" + "0" * 31,
                                     NAME + "x", "x" + NAME, NAME + "\n", "", None, "$(id)"])
def test_invalid_or_unrelated_identities_never_reach_docker(monkeypatch, identity):
    box, fake = docker_box(monkeypatch, rm=RM_OK, ps=PS_ABSENT)
    with pytest.raises(p.ProtocolError, match="unowned"):
        box.remove(identity)
    assert fake.calls == [] and not box.unresolved


def run_box(monkeypatch, context, process, script, **options):
    box, fake = docker_box(monkeypatch, **script)
    launch(monkeypatch, process)
    for key, value in options.items():
        setattr(box, key, value)
    return box, fake, context[4]


def test_success_with_verified_cleanup_is_reported_normally(monkeypatch, context):
    box, fake, a = run_box(monkeypatch, context, FakeProcess(SUCCESS_OUTPUT), dict(rm=RM_OK, ps=PS_ABSENT))
    result = box.run(a)
    assert result["status"] == "succeeded" and "cleanup" not in result and len(fake.removals()) == 1


def test_success_cannot_conceal_unresolved_cleanup_and_keeps_evidence(monkeypatch, context):
    box, fake, a = run_box(monkeypatch, context, FakeProcess(SUCCESS_OUTPUT), dict(rm=RM_FAILED, ps=PS_PRESENT))
    result = box.run(a)
    assert result["status"] == "interrupted" and result["reason"] == "cleanup_unresolved"
    assert result["evidence"][0]["outcome"] == "succeeded" and result["artifacts"] == {"validation.txt": b"Ran 2 tests\nOK\n"}
    cleanup = result["cleanup"]
    assert re.fullmatch(r"foxforge-fixture-[0-9a-f]{32}", cleanup["container"]) and box.unresolved == {cleanup["container"]: cleanup["detail"]}
    assert (cleanup["original_status"], cleanup["original_reason"]) == ("succeeded", "validated")
    assert len(fake.removals()) == 1          # one verified attempt; no unbounded retry


@pytest.mark.parametrize("option,status,reason", [("cancelled", "cancelled", "operator_cancelled"),
                                                   ("expired", "interrupted", "lease_expired"), ("overflow", "failed", "output_limited")])
def test_abort_paths_report_verified_or_unresolved_cleanup(monkeypatch, context, option, status, reason):
    a = context[4]
    def build(script):
        stdout = b"x" * 40000 if option == "overflow" else b""
        process = FakeProcess(stdout, hang=True)
        return run_box(monkeypatch, context, process, script, clock=(lambda: a["expires_at"]) if option == "expired" else (lambda: 0)) + (process,)
    flag = (lambda: option == "cancelled")
    box, fake, a, process = build(dict(rm=RM_OK, ps=PS_ABSENT))
    result = box.run(a, cancelled=flag)
    assert (result["status"], result["reason"]) == (status, reason) and "cleanup" not in result and process.killed
    box, fake, a, process = build(dict(rm=RM_FAILED, ps=PS_PRESENT))
    result = box.run(a, cancelled=flag)
    # killing the Docker CLI happened, yet it is not represented as container termination
    assert process.killed and (result["status"], result["reason"]) == ("interrupted", "cleanup_unresolved")
    assert (result["cleanup"]["original_status"], result["cleanup"]["original_reason"]) == (status, reason)
    assert result["cleanup"]["container"] in box.unresolved and len(fake.removals()) == 2   # abort attempt + one final bounded retry


def test_cleanup_failure_after_sandbox_error_still_reports_unresolved(monkeypatch, context):
    box, fake, a = run_box(monkeypatch, context, FakeProcess(b"not json"), dict(rm=[OSError("daemon")], ps=[OSError("daemon")]))
    result = box.run(a)
    assert result["reason"] == "cleanup_unresolved" and result["cleanup"]["original_reason"] == "sandbox_unavailable"
    assert result["cleanup"]["detail"] == "removal_indeterminate_absence_unverified"


def listing_docker(monkeypatch, labels, rm, absent=()):
    calls = []
    def fake(argv, **kwargs):
        calls.append(list(argv[1:]))
        if argv[1] == "ps" and any(x.startswith("--filter=label") for x in argv):
            return subprocess.CompletedProcess(argv, 0, "\n".join(labels) + "\n", "")
        if argv[1] == "inspect":
            expires = labels[argv[2]]
            return done(0, json.dumps([{"Config": {"Labels": {"foxforge.prototype": "true", "foxforge.expires_at": expires}}}]).encode())
        if argv[1] == "rm":
            return done(0, b"") if rm(argv[-1]) else done(1, b"")
        return done(0, b"" if argv[-1].split("=")[-1] in absent else ID64.encode())
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("shutil.which", lambda name: "docker")
    return calls


def test_container_surviving_its_supervisor_is_recoverable_only_when_owned_and_expired(monkeypatch):
    survivor, other, fresh = "1" * 12, "2" * 12, "3" * 12
    labels = {survivor: "1", other: "1", fresh: str(int(time.time()) + 3600)}
    calls = listing_docker(monkeypatch, labels, rm=lambda ident: ident == survivor, absent=())
    with pytest.raises(ContainerCleanupError) as caught:
        cleanup_expired()
    assert caught.value.removed == [survivor] and [x[0] for x in caught.value.unresolved] == [other]
    assert not any(call[0] == "rm" and call[-1] == fresh for call in calls)     # unexpired is never touched
    calls = listing_docker(monkeypatch, {survivor: "1"}, rm=lambda ident: True)
    assert cleanup_expired() == [survivor]
    calls = listing_docker(monkeypatch, {survivor: "1"}, rm=lambda ident: False, absent=(survivor,))
    assert cleanup_expired() == []                                               # proven absent, not "removed"
    monkeypatch.setattr("subprocess.run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "not-an-id\n", ""))
    with pytest.raises(p.ProtocolError, match="Invalid Docker identity"):
        cleanup_expired()


class UnresolvedSandbox:
    def __init__(self, hook=None):
        self.hook = hook
    def run(self, assignment, *, cancelled):
        if self.hook:
            self.hook()
        return {"status": "interrupted", "reason": "cleanup_unresolved", "artifacts": {"validation.txt": b"Ran 2 tests\nOK\n"},
                "evidence": [{"operation": "validation.execute", "target": "calculator-tests", "parameters_digest": "a"*64, "outcome": "succeeded"}],
                "cleanup": {"state": "unresolved", "container": NAME, "detail": "removal_failed_container_present",
                            "original_status": "succeeded", "original_reason": "validated"}}


def test_runtime_records_unresolved_container_and_attempt_stays_uncertain(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    runtime = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    assert runtime.run(raw, UnresolvedSandbox(), c.ingest) == "interrupted"
    attempt = c.attempt(a["attempt_id"])
    assert attempt["state"] == "interrupted" and json.loads(attempt["result_json"])["data"]["reason"] == "cleanup_unresolved"
    assert attempt["tokens"] == 200 and attempt["requests"] == 1               # reservation is never refunded
    assert runtime.unresolved_cleanups() == [{"attempt_id": a["attempt_id"], "container": NAME, "detail": "removal_failed_container_present",
                                              "original_status": "succeeded", "original_reason": "validated"}]
    with pytest.raises(p.ProtocolError, match="Replayed"):                    # never restarted
        runtime.run(raw, SuccessSandbox(), c.ingest)
    assert c.reconcile_artifacts()["consistent"]


def test_cleanup_failure_during_operator_cancel_keeps_identity_and_is_not_a_termination_ack(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    runtime = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    sandbox = UnresolvedSandbox(hook=lambda: c.cancel(a["attempt_id"], actor_id=17))
    with pytest.raises(p.ProtocolError):
        runtime.run(raw, sandbox, c.ingest)            # late terminal event is rejected: logical cancel only
    assert c.attempt(a["attempt_id"])["state"] == "cancelled"
    assert [row["container"] for row in runtime.unresolved_cleanups()] == [NAME]   # physical state remains unresolved


@pytest.mark.parametrize("mutate", [lambda r: r["cleanup"].update(container="other-project-db"), lambda r: r["cleanup"].update(state="removed"),
                                    lambda r: r["cleanup"].update(extra=1), lambda r: r.update(status="succeeded"),
                                    lambda r: r["cleanup"].update(original_reason="Bad Reason")])
def test_runtime_rejects_malformed_or_downgraded_cleanup_reports(context, tmp_path, mutate):
    c, ck, wk, clock, a, raw = context
    class Bad(UnresolvedSandbox):
        def run(self, *args, **kwargs):
            result = super().run(*args, **kwargs)
            mutate(result)
            return result
    runtime = WorkerRuntime("test_worker", wk, p.public_key(ck), tmp_path / "inbox.db", clock=lambda: clock[0])
    with pytest.raises(p.ProtocolError):
        runtime.run(raw, Bad(), c.ingest)
    assert c.attempt(a["attempt_id"])["state"] == "accepted"


# ---- FF5-SEC-002: staged artifacts and committed-state reconciliation ----

def terminal(context, *artifacts, kind="failure", sequence=2):
    """A terminal event plus its artifact bytes. artifacts: (name, bytes) pairs."""
    refs = [{"path": n, "sha256": hashlib.sha256(b).hexdigest(), "size": len(b)} for n, b in artifacts]
    status = "succeeded" if kind == "result" else "failed"
    return event(context, kind, sequence=sequence, data={"status": status, "reason": "validated" if kind == "result" else "validation_failed", "artifacts": refs}), dict(artifacts)


def tree(tmp_path):
    root = tmp_path / "artifacts"
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()} if root.exists() else {}


BODY = b"Ran 2 tests\nOK\n"


def test_successful_persistence_commits_then_promotes_and_reconciles(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY), ("second.txt", b"more"))
    assert c.ingest(message, artifacts=files) == "failed"
    base = f"{a['task_id']}/{a['attempt_id']}"
    assert set(tree(tmp_path)) == {f"{base}/validation.txt", f"{base}/second.txt", f"{base}/.manifest.json"}   # nothing left in staging
    assert not any(".staging" in name for name in tree(tmp_path))
    report = c.reconcile_artifacts()
    assert report["committed"] == [a["attempt_id"]] and report["consistent"]
    assert verify_directory(tmp_path)["counts"]["worker_attempts_v1"] == 1


def test_failure_before_any_artifact_is_written_leaves_no_trace(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY))
    files["validation.txt"] = b"forged content"
    with pytest.raises(p.ProtocolError, match="integrity"):
        c.ingest(message, artifacts=files)
    assert not (tmp_path / "artifacts").exists() and c.attempt(a["attempt_id"])["state"] == "accepted"
    assert c.reconcile_artifacts()["consistent"]


def test_partial_staging_failure_is_identifiable_preserved_and_retryable(context, tmp_path, monkeypatch):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY), ("second.txt", b"more"))
    real, count = WorkerController._write_new, [0]
    def flaky(target, body):
        count[0] += 1
        if count[0] == 3:
            raise OSError("disk full")
        return real(target, body)
    monkeypatch.setattr(WorkerController, "_write_new", staticmethod(flaky))
    with pytest.raises(ArtifactPersistenceError):
        c.ingest(message, artifacts=files)
    assert c.attempt(a["attempt_id"])["state"] == "accepted" and c.attempt(a["attempt_id"])["result_json"] is None
    staged = {name.split("/", 2)[-1] for name in tree(tmp_path)}
    assert ".manifest.json" in staged and "validation.txt" not in staged                       # incomplete, identifiable
    report = c.reconcile_artifacts()
    assert report["orphaned_staging"] == [a["attempt_id"]] and not report["consistent"] and report["committed"] == []
    with c.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='worker.message_rejected'").fetchone()[0] == 1
    before = tree(tmp_path)
    assert c.reconcile_artifacts() == report and tree(tmp_path) == before                   # repeat is safe, deletes nothing
    monkeypatch.undo()
    assert c.ingest(message, artifacts=files) == "failed"                                  # identical staged files tolerated
    assert c.reconcile_artifacts()["committed"] == [a["attempt_id"]]


def test_sqlite_rollback_after_filesystem_staging_leaves_uncommitted_evidence(context, tmp_path, monkeypatch):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY))
    real = c._audit
    def broken(db, name, *args, **kwargs):
        if name == "failure":
            raise sqlite3.OperationalError("simulated commit failure")
        return real(db, name, *args, **kwargs)
    monkeypatch.setattr(c, "_audit", broken)
    with pytest.raises(sqlite3.OperationalError):
        c.ingest(message, artifacts=files)
    attempt = c.attempt(a["attempt_id"])
    assert attempt["state"] == "accepted" and attempt["result_json"] is None and attempt["sequence"] == 1
    assert list(tree(tmp_path)) and all(".staging/" + a["attempt_id"] in name for name in tree(tmp_path))   # never committed evidence
    report = c.reconcile_artifacts()
    assert report["orphaned_staging"] == [a["attempt_id"]] and report["orphaned_committed"] == []
    assert c.reconcile_artifacts(promote=True)["promoted"] == []                                  # never adopts uncommitted files
    assert tree(tmp_path)
    monkeypatch.undo()
    assert c.ingest(message, artifacts=files) == "failed" and c.reconcile_artifacts()["consistent"]


def test_interruption_between_commit_and_promotion_is_pending_then_explicitly_recoverable(context, tmp_path, monkeypatch):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY))
    monkeypatch.setattr(WorkerController, "_promote", lambda self, task, attempt: (_ for _ in ()).throw(OSError("interrupted")))
    assert c.ingest(message, artifacts=files) == "failed"          # the committed result is real; evidence is still staged
    with c.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='worker.artifact_promotion_pending'").fetchone()[0] == 1
    report = c.reconcile_artifacts()
    assert report["pending_promotion"] == [a["attempt_id"]] and not report["consistent"] and report["committed"] == []
    with pytest.raises(ControlPlaneError, match="missing"):
        verify_directory(tmp_path)                                  # staged files are not committed evidence for backups
    with pytest.raises(ControlPlaneError):
        backup(tmp_path, tmp_path.parent / (tmp_path.name + "-bad"))
    monkeypatch.undo()
    assert c.reconcile_artifacts() == report                       # report-only by default
    promoted = c.reconcile_artifacts(promote=True)
    assert promoted["promoted"] == [a["attempt_id"]] and promoted["consistent"]
    again = c.reconcile_artifacts(promote=True)
    assert again["promoted"] == [] and again["committed"] == [a["attempt_id"]] and again["consistent"]
    assert verify_directory(tmp_path)["counts"]["worker_events_v1"] == 2


def test_orphans_are_detected_and_preserved_never_deleted_or_adopted(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    root = tmp_path / "artifacts"
    (root / ".staging" / "attempt_ghost").mkdir(parents=True)
    (root / ".staging" / "attempt_ghost" / "validation.txt").write_bytes(b"uncertain")
    (root / "fixture_ghost" / "attempt_other").mkdir(parents=True)
    (root / "fixture_ghost" / "attempt_other" / "result.txt").write_bytes(b"also uncertain")
    (root / "core-task-id").mkdir()                                   # legacy planning artifacts are not worker evidence
    (root / "core-task-id" / "plan.md").write_bytes(b"plan")
    before = tree(tmp_path)
    report = c.reconcile_artifacts(promote=True)
    assert report["orphaned_staging"] == ["attempt_ghost"] and report["orphaned_committed"] == ["fixture_ghost/attempt_other"]
    assert not report["consistent"] and tree(tmp_path) == before and c.reconcile_artifacts(promote=True) == report


def committed_attempt(context):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY))
    c.ingest(message, artifacts=files)
    return c, a, c.store.path.parent / "artifacts" / a["task_id"] / a["attempt_id"]


def test_missing_and_mismatched_committed_artifacts_are_detected(context, tmp_path):
    c, a, directory = committed_attempt(context)
    target = directory / "validation.txt"
    target.write_bytes(b"Ran 2 tests\nXX\n")                          # same size, different digest
    report = c.reconcile_artifacts()
    assert report["mismatched"] == [a["attempt_id"]] and report["details"][a["attempt_id"]] == ["mismatched"]
    with pytest.raises(ControlPlaneError, match="missing or do not match"):
        verify_directory(tmp_path)
    target.write_bytes(BODY)
    assert c.reconcile_artifacts()["consistent"]
    target.unlink()
    report = c.reconcile_artifacts()
    assert report["missing"] == [a["attempt_id"]] and not report["consistent"]
    with pytest.raises(ControlPlaneError):
        verify_directory(tmp_path)


def test_corrupt_manifest_extra_files_and_symlinks_are_inconsistent(context, tmp_path):
    c, a, directory = committed_attempt(context)
    (directory / "extra.txt").write_bytes(b"unreferenced")
    assert c.reconcile_artifacts()["inconsistent"] == [a["attempt_id"]]
    (directory / "extra.txt").unlink()
    (directory / ".manifest.json").write_bytes(b"{}")
    assert c.reconcile_artifacts()["details"][a["attempt_id"]] == ["manifest_mismatch"]
    (directory / ".manifest.json").unlink()
    (directory / ".manifest.json").symlink_to(directory / "validation.txt")
    assert c.reconcile_artifacts()["inconsistent"] == [a["attempt_id"]]


def test_conflicting_existing_evidence_is_refused_and_preserved(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY))
    committed = tmp_path / "artifacts" / a["task_id"] / a["attempt_id"]
    committed.mkdir(parents=True)
    (committed / "validation.txt").write_bytes(b"conflicting")
    for existing in ("conflicting", BODY):                                      # even identical bytes are never silently adopted
        (committed / "validation.txt").write_bytes(existing if isinstance(existing, bytes) else existing.encode())
        with pytest.raises(ArtifactPersistenceError, match="unrelated evidence"):
            c.ingest(message, artifacts=files)
        assert (committed / "validation.txt").read_bytes() == (existing if isinstance(existing, bytes) else existing.encode())
    assert c.attempt(a["attempt_id"])["state"] == "accepted"
    committed.joinpath("validation.txt").unlink()
    committed.rmdir()
    staging = tmp_path / "artifacts" / ".staging" / a["attempt_id"]
    staging.mkdir(parents=True)
    (staging / "validation.txt").write_bytes(b"conflicting staged")
    with pytest.raises(ArtifactPersistenceError, match="staged"):
        c.ingest(message, artifacts=files)
    assert (staging / "validation.txt").read_bytes() == b"conflicting staged" and c.attempt(a["attempt_id"])["state"] == "accepted"


def test_symlinked_artifact_directories_are_refused(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY))
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts" / ".staging").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ArtifactPersistenceError, match="symlink"):
        c.ingest(message, artifacts=files)
    assert not list(outside.iterdir()) and c.reconcile_artifacts()["inconsistent"] == [".staging"]


def test_terminal_validation_precedes_staging_and_replay_is_still_refused(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY), kind="result")
    with pytest.raises(p.ProtocolError, match="validation evidence"):
        c.ingest(message, artifacts=files)                              # success without validation evidence
    assert not (tmp_path / "artifacts").exists()
    failure, files = terminal(context, ("validation.txt", BODY))
    assert c.ingest(failure, artifacts=files) == "failed"
    before = tree(tmp_path)
    with pytest.raises(p.ProtocolError, match="already completed"):
        c.ingest(failure, artifacts=files)
    assert tree(tmp_path) == before


def test_orphaned_staging_is_backed_up_and_verified_but_not_committed(context, tmp_path):
    c, ck, wk, clock, a, raw = context
    (tmp_path / "artifacts" / ".staging" / "attempt_ghost").mkdir(parents=True)
    (tmp_path / "artifacts" / ".staging" / "attempt_ghost" / "validation.txt").write_bytes(b"uncertain")
    copy_dir = tmp_path.parent / (tmp_path.name + "-orphan-backup")
    backup(tmp_path, copy_dir)
    assert (copy_dir / "artifacts" / ".staging" / "attempt_ghost" / "validation.txt").read_bytes() == b"uncertain"
    assert verify_directory(copy_dir)["counts"]["worker_attempts_v1"] == 1


# ---- Associated regression coverage for existing contracts ----

def test_independent_connections_cannot_bypass_capacity(tmp_path):
    ck = Ed25519PrivateKey.generate()
    keys = {name: Ed25519PrivateKey.generate() for name in ("w1", "w2", "w3", "w4")}
    first = WorkerController(ControlPlane(tmp_path / "foxforge.db"), ck, trusted_actor_ids={1}, concurrency=2)
    for name, key in keys.items():
        first.register(p.sign({"worker_id": name, "public_key": p.public_key(key), "capabilities": ["quality.assurance"], "concurrency": 1}, name, key),
                       trusted_public_key=p.public_key(key))
    controllers = [first] + [WorkerController(ControlPlane(tmp_path / "foxforge.db"), ck, trusted_actor_ids={1}, concurrency=2) for _ in range(3)]
    barrier, outcomes = threading.Barrier(4), []
    def issue(controller, name):
        barrier.wait()
        try:
            controller.issue_fixture(name, actor_id=1)
            outcomes.append("issued")
        except p.ProtocolError as error:
            outcomes.append(str(error))
    threads = [threading.Thread(target=issue, args=(controller, name)) for controller, name in zip(controllers, keys)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("issued") == 2 and outcomes.count("Worker concurrency limit reached") == 2
    with first.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM worker_attempts_v1").fetchone()[0] == 2
    # One worker may hold only one lease, even when independent controllers race for it.
    same = [WorkerController(ControlPlane(tmp_path / "foxforge.db"), ck, trusted_actor_ids={1}, concurrency=4) for _ in range(2)]
    barrier, outcomes = threading.Barrier(2), []
    threads = [threading.Thread(target=issue, args=(controller, "w3")) for controller in same]
    [t.start() for t in threads]
    [t.join() for t in threads]
    with first.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM worker_attempts_v1 WHERE worker_id='w3'").fetchone()[0] == 1


def test_revoked_worker_cannot_submit_new_events_and_revocation_is_not_remote_termination(context):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    with c.store.transaction() as db:                      # operator revocation of the registered identity
        db.execute("UPDATE workers_v1 SET active=0 WHERE id='test_worker'")
    with pytest.raises(p.ProtocolError, match="revoked"):
        c.ingest(event(context, "checkpoint", sequence=2, data={"checkpoint": "sandbox_starting"}))
    with pytest.raises(p.ProtocolError, match="revoked"):
        c.ingest(event(context, "failure", sequence=2, data={"status": "failed", "reason": "late", "artifacts": []}))
    attempt = c.attempt(a["attempt_id"])
    # Revocation neither cancels nor terminates anything: the lease stays uncertain until expiry recovery.
    assert attempt["state"] == "accepted" and attempt["sequence"] == 1
    clock[0] = a["expires_at"]
    assert c.recover_expired() == [a["attempt_id"]] and c.attempt(a["attempt_id"])["state"] == "interrupted"


def test_uncertain_attempts_are_not_restarted_or_refunded(context):
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    c.ingest(event(context, "checkpoint", sequence=2, usage={"requests": 1, "tokens": 200}, data={"checkpoint": "sandbox_starting"}))
    clock[0] = a["expires_at"] + 1
    assert c.recover_expired() == [a["attempt_id"]]
    attempt = c.attempt(a["attempt_id"])
    assert attempt["state"] == "interrupted" and (attempt["requests"], attempt["tokens"]) == (1, 200)
    assert c.recover_expired() == []
    with c.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM worker_attempts_v1").fetchone()[0] == 1   # no automatic replacement attempt


def test_planning_artifacts_including_plan_html_share_the_root_without_misclassification(context, tmp_path):
    from foxforge.review_artifacts import write_artifacts
    from tests.test_review_artifacts import PLAN, TASK, TELEMETRY
    c, ck, wk, clock, a, raw = context
    c.ingest(event(context))
    message, files = terminal(context, ("validation.txt", BODY))
    c.ingest(message, artifacts=files)
    # Planning task directories live beside worker evidence under the same artifacts root.
    full = tmp_path / "artifacts" / "task_planfull"
    partial = tmp_path / "artifacts" / "task_planpartial"
    full.mkdir(parents=True), partial.mkdir(parents=True)
    assert write_artifacts(full, TASK, PLAN, {"commit": "a" * 40}, TELEMETRY) == []
    write_artifacts(partial, TASK, PLAN, {"commit": "a" * 40}, TELEMETRY)
    (partial / "plan.html").unlink()  # optional HTML absent
    report = c.reconcile_artifacts()
    assert report["consistent"] and report["committed"] == [a["attempt_id"]]
    assert not report["orphaned_committed"] and not report["inconsistent"] and not report["orphaned_staging"]
    assert (full / "plan.html").is_file()
    copy_dir = tmp_path.parent / (tmp_path.name + "-plan-backup")
    backup(tmp_path, copy_dir)
    assert (copy_dir / "artifacts" / "task_planfull" / "plan.html").read_bytes() == (full / "plan.html").read_bytes()
    assert verify_directory(copy_dir)["counts"]["worker_attempts_v1"] == 1
