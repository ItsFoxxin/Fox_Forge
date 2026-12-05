"""Trusted worker-host Docker supervisor. Never usable by the control-plane image.

No socket, bind mounts, key, token, Docker client or network is given to a sandbox.
The supervisor itself is privileged relative to its Docker daemon: isolate it on
a disposable worker VM. Docker alone is not a hostile-code security boundary.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from uuid import uuid4

from . import worker_protocol as p
from .security import require_execution_worker


def environment():
    return {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP"}}


class ContainerCleanupError(p.ProtocolError):
    """Removal of one exact owned container is unresolved: it may still be running.

    Neither a nonzero `docker rm`, a timeout, an unreachable daemon nor an ambiguous
    absence check proves that the container is gone. `container` and `reason` are
    bounded values kept for operator investigation; Docker output is never copied.
    """

    def __init__(self, container, reason, *, removed=(), unresolved=()):
        super().__init__(f"Container cleanup unresolved: {container}: {reason}")
        self.container, self.reason = container, reason
        self.removed, self.unresolved = list(removed), list(unresolved)


def _docker(exe, *args):
    """One bounded Docker CLI call. Returns (returncode, stdout) or None if indeterminate."""
    try:
        done = subprocess.run([exe, *args], capture_output=True, timeout=15, env=environment())
    except (OSError, subprocess.SubprocessError):
        return None
    return done.returncode, done.stdout


def verified_remove(exe, identity, selector):
    """Remove exactly one container and return "removed", or "absent" if proven absent.

    `identity` is a name/ID that the caller already matched to an owned pattern;
    `selector` is the exact `docker ps --filter` expression for that identity. Any
    other outcome raises ContainerCleanupError; absence is never inferred from a
    failed removal, failed inspection or unavailable daemon.
    """
    removal = _docker(exe, "rm", "-f", identity)
    if removal and removal[0] == 0:
        return "removed"
    failure = "removal_failed" if removal else "removal_indeterminate"
    listing = _docker(exe, "ps", "-aq", "--no-trunc", "--filter", selector)
    if listing is None or listing[0] != 0:
        raise ContainerCleanupError(identity, failure + "_absence_unverified")
    lines = listing[1].decode("ascii", errors="replace").split()
    if not lines:
        return "absent"
    if all(re.fullmatch(r"[0-9a-f]{64}", line) for line in lines):
        raise ContainerCleanupError(identity, failure + "_container_present")
    raise ContainerCleanupError(identity, failure + "_absence_ambiguous")


class DockerSandbox:
    def __init__(self, image="foxforge-worker:0.4.0", *, clock=time.time):
        require_execution_worker()
        if sys.platform != "linux":
            raise p.ProtocolError("The optional prototype supervisor requires a disposable Linux Docker host")
        if image != "foxforge-worker:0.4.0" and not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise p.ProtocolError("Use the reviewed local worker image or its immutable image ID")
        self.exe = shutil.which("docker")
        if not self.exe:
            raise p.ProtocolError("Optional Docker worker is unavailable; ordinary unit tests do not need it")
        inspected = subprocess.run([self.exe, "image", "inspect", image, "--format", "{{.Id}}"], capture_output=True, timeout=15, env=environment())
        self.image = inspected.stdout.decode("ascii", errors="replace").strip()
        if inspected.returncode or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image):
            raise p.ProtocolError("Build and review the local worker image before execution")
        self.clock = clock
        self.unresolved = {}  # container name -> bounded reason, never cleared by guesswork

    def command(self, assignment, name):
        budget = assignment["budgets"]
        return [self.exe, "run", "--pull=never", "--name", name, "--label", "foxforge.prototype=true",
                "--label", f"foxforge.expires_at={assignment['expires_at']}",
                "--read-only", "--user=11001:11001", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                "--network=none", "--log-driver=none", "--cpus=1", f"--memory={budget['memory_mb']}m",
                f"--memory-swap={budget['memory_mb']}m", f"--pids-limit={budget['pids']}",
                "--ulimit=nofile=128:128", "--ulimit=core=0:0",
                f"--tmpfs=/workspace:rw,noexec,nosuid,nodev,size={budget['disk_mb']}m,uid=11001,gid=11001,mode=0700",
                "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=4m,uid=11001,gid=11001,mode=0700",
                "-i", self.image]

    def remove(self, name):
        """Return "removed" or "absent"; raise ContainerCleanupError if unresolved.

        Repeating a cleanup is safe. Failures are remembered in `self.unresolved` until
        a later attempt verifies removal or absence.
        """
        require_execution_worker()
        if not isinstance(name, str) or not re.fullmatch(r"foxforge-fixture-[0-9a-f]{32}", name):
            raise p.ProtocolError("Refusing to remove an unowned container identity")
        # Only a random name this supervisor just allocated, never a model value.
        try:
            state = verified_remove(self.exe, name, f"name=^/{name}$")
        except ContainerCleanupError as error:
            self.unresolved[name] = error.reason
            raise
        self.unresolved.pop(name, None)
        return state

    def run(self, assignment, *, cancelled=lambda: False):
        """Run one fixture. Termination of the Docker CLI is never proof of container removal.

        Cleanup is verified (see `remove`). If it stays unresolved the result is
        `interrupted` / `cleanup_unresolved` with a `cleanup` record naming the exact
        container and the original outcome; execution evidence and artifacts are kept.
        """
        require_execution_worker()
        p.validate_assignment(assignment)
        name = "foxforge-fixture-" + uuid4().hex
        cap = assignment["budgets"]["output_bytes"]
        output, error = bytearray(), bytearray()
        output_lock = threading.Lock()
        overflow = threading.Event()
        state = {"process": None, "writer": None, "readers": [], "confirmed": None, "failure": None}
        def drain(pipe, saved):
            while True:
                data = pipe.read(4096)
                if not data:
                    break
                with output_lock:
                    available = max(0, cap - len(output) - len(error))
                    if len(data) > available:
                        overflow.set()
                    saved.extend(data[:available])
        def fail(reason, status="failed"):
            return {"status": status, "reason": reason, "evidence": [], "artifacts": {}}
        def attempt_removal():
            try:
                state["confirmed"], state["failure"] = self.remove(name), None
            except ContainerCleanupError as problem:
                state["failure"] = problem
        def stop_client():
            process = state["process"]
            if process is None:
                return
            try:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass  # the CLI is not the container; unresolved cleanup is reported separately
            writer = state["writer"]
            if writer:
                writer.join(timeout=2)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe:
                    pipe.close()
        def execute():
            try:
                process = state["process"] = subprocess.Popen(self.command(assignment, name), stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment())
                readers = state["readers"] = [threading.Thread(target=drain, args=(process.stdout, output), daemon=True),
                           threading.Thread(target=drain, args=(process.stderr, error), daemon=True)]
                for reader in readers:
                    reader.start()
                # Send a bounded resolved scope, never controller/worker signing keys.
                def send():
                    try:
                        process.stdin.write(p.canonical(assignment))
                        process.stdin.close()
                    except (OSError, ValueError):
                        pass
                state["writer"] = threading.Thread(target=send, daemon=True)
                state["writer"].start()
                while process.poll() is None:
                    if cancelled() or overflow.is_set() or self.clock() >= assignment["expires_at"]:
                        attempt_removal()  # killing only the Docker CLI would leave code running
                        stop_client()
                        for reader in readers:
                            reader.join(timeout=2)
                        return fail("operator_cancelled", "cancelled") if cancelled() else fail("output_limited") if overflow.is_set() else fail("lease_expired", "interrupted")
                    time.sleep(0.05)
                for reader in readers:
                    reader.join(timeout=2)
                if overflow.is_set():
                    return fail("output_limited")
                if process.returncode:
                    return fail("sandbox_failed")
                value = p.decode(bytes(output))
                p.fields(value, "status reason evidence artifacts")
                if not isinstance(value["artifacts"], dict) or len(value["artifacts"]) > 4:
                    raise p.ProtocolError("Malformed sandbox artifacts")
                value["artifacts"] = {key: base64.b64decode(body, validate=True) for key, body in value["artifacts"].items()}
                if sum(len(body) for body in value["artifacts"].values()) > assignment["budgets"]["artifact_bytes"]:
                    raise p.ProtocolError("Oversized artifacts")
                return value
            except (OSError, subprocess.SubprocessError, p.ProtocolError, ValueError, TypeError):
                return fail("sandbox_unavailable")
        outcome = None
        try:
            outcome = execute()
        finally:
            if state["confirmed"] is None:
                attempt_removal()  # repeated cleanup is safe; this also covers unexpected exceptions
            stop_client()
        failure = state["failure"]
        if state["confirmed"] is None and failure is not None:
            original_reason = outcome["reason"] if isinstance(outcome.get("reason"), str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", outcome["reason"]) else "unreported"
            status = outcome["status"] if outcome.get("status") in {"succeeded", "failed", "cancelled", "interrupted"} else "failed"
            return {"status": "interrupted", "reason": "cleanup_unresolved",
                    "evidence": outcome["evidence"], "artifacts": outcome["artifacts"],
                    "cleanup": {"state": "unresolved", "container": name, "detail": failure.reason,
                                "original_status": status, "original_reason": original_reason}}
        return outcome


def cleanup_expired():
    """Explicit worker-operator cleanup; only labelled, expired prototype containers.

    Every owned candidate is attempted. Returns the IDs whose removal was confirmed;
    raises ContainerCleanupError (with `.removed` and `.unresolved`) if any removal or
    absence could not be verified. Unrelated and unexpired containers are never touched.
    """
    require_execution_worker()
    exe = shutil.which("docker")
    if not exe:
        raise p.ProtocolError("Docker is unavailable")
    result = subprocess.run([exe, "ps", "-aq", "--filter=label=foxforge.prototype=true"], capture_output=True, text=True, check=True, timeout=15, env=environment())
    removed, unresolved = [], []
    for name in result.stdout.splitlines():
        if not re.fullmatch(r"[0-9a-f]{12,64}", name):
            raise p.ProtocolError("Invalid Docker identity")
        row = subprocess.run([exe, "inspect", name], capture_output=True, check=True, timeout=15, env=environment())
        labels = p.decode(row.stdout)[0]["Config"]["Labels"]
        expires = labels.get("foxforge.expires_at", "")
        if labels.get("foxforge.prototype") == "true" and expires.isdecimal() and int(expires) <= time.time():
            try:
                if verified_remove(exe, name, f"id={name}") == "removed":
                    removed.append(name)
            except ContainerCleanupError as problem:
                unresolved.append((name, problem.reason))
    if unresolved:
        raise ContainerCleanupError(unresolved[0][0], unresolved[0][1], removed=removed, unresolved=unresolved)
    return removed
