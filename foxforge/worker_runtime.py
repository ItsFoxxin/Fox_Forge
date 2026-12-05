"""Authenticated mock-runtime adapter for synthetic tasks on a worker host.

Private worker signing keys stay in the supervisor, outside the sandbox. The
independent worker inbox only prevents replay; it cannot authorize any new work.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import worker_protocol as p
from .security import require_execution_worker
from .worker_fixture import PROFILE_DIGEST, repository


class WorkerRuntime:
    def __init__(self, worker_id, signing_key, controller_public_key: str, inbox: Path, *, clock=time.time):
        require_execution_worker()
        p.identifier(worker_id)
        p.sha256(controller_public_key)
        if inbox.is_symlink():
            raise p.ProtocolError("Worker inbox symlinks are forbidden")
        self.worker_id, self.key, self.controller, self.inbox, self.clock = worker_id, signing_key, controller_public_key, inbox, clock
        with closing(sqlite3.connect(inbox)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS receipts(assignment_id TEXT PRIMARY KEY, attempt_id TEXT UNIQUE, digest TEXT NOT NULL, state TEXT NOT NULL)")
            # Additive operator record of containers whose removal could not be verified.
            # Rows are evidence for investigation; nothing here deletes or retries them.
            db.execute("CREATE TABLE IF NOT EXISTS cleanup_unresolved(attempt_id TEXT PRIMARY KEY, container TEXT NOT NULL, "
                       "detail TEXT NOT NULL, original_status TEXT NOT NULL, original_reason TEXT NOT NULL)")
            db.commit()

    def unresolved_cleanups(self):
        """Containers that may still be running after an attempt; for explicit operator recovery."""
        with closing(sqlite3.connect(self.inbox)) as db:
            rows = db.execute("SELECT attempt_id,container,detail,original_status,original_reason FROM cleanup_unresolved ORDER BY attempt_id").fetchall()
        return [dict(zip(("attempt_id", "container", "detail", "original_status", "original_reason"), row)) for row in rows]

    def _record_cleanup(self, attempt_id, value):
        p.fields(value, "state container detail original_status original_reason")
        if (value["state"] != "unresolved" or not isinstance(value["container"], str)
                or not re.fullmatch(r"foxforge-fixture-[0-9a-f]{32}", value["container"])
                or value["original_status"] not in {"succeeded", "failed", "cancelled", "interrupted"}):
            raise p.ProtocolError("Malformed cleanup record")
        p.identifier(value["detail"])
        p.identifier(value["original_reason"])
        with closing(sqlite3.connect(self.inbox)) as db:
            db.execute("INSERT OR IGNORE INTO cleanup_unresolved VALUES (?,?,?,?,?)",
                       (attempt_id, value["container"], value["detail"], value["original_status"], value["original_reason"]))
            db.commit()  # durable before any terminal event can be rejected or lost

    def run(self, signed_assignment: bytes, sandbox, emit, *, cancelled=lambda: False):
        require_execution_worker()
        assignment = p.verify(signed_assignment, "controller", self.controller)
        p.validate_assignment(assignment)
        if (assignment["worker_id"] != self.worker_id or assignment["repository"] != repository()
            or assignment["profile_digest"] != PROFILE_DIGEST or not assignment["issued_at"] <= self.clock() < assignment["expires_at"]
            or any(x != "test_calculator.py" for x in assignment["write_paths"])
            or any(x not in {"calculator.py", "test_calculator.py"} for x in assignment["read_paths"])):
            raise p.ProtocolError("Worker scope, fixture, profile or lease mismatch")
        with closing(sqlite3.connect(self.inbox)) as db:
            try:
                db.execute("INSERT INTO receipts VALUES (?,?,?,'accepted')", (assignment["assignment_id"], assignment["attempt_id"], p.digest(assignment)))
                db.commit()  # durable before any external operation
            except sqlite3.IntegrityError:
                raise p.ProtocolError("Replayed assignment requires intervention") from None
        sequence = 0
        usage = {"requests": 0, "tokens": 0}
        def event(kind, data, artifacts=None):
            nonlocal sequence
            sequence += 1
            value = {"kind": kind, "assignment_id": assignment["assignment_id"], "attempt_id": assignment["attempt_id"],
                "worker_id": self.worker_id, "assignment_digest": p.digest(assignment), "sequence": sequence,
                "usage": dict(usage), "data": data}
            p.validate_event(value)
            emit(p.sign(value, self.worker_id, self.key), artifacts=artifacts)
        state = receipt_state = "interrupted"
        try:
            event("accepted", {"checkpoint": "accepted"})  # caller must acknowledge before dispatch
            if cancelled():
                state, reason, evidence, artifacts = "cancelled", "operator_cancelled", [], {}
            elif assignment["parameters"]["scenario"] == "unavailable":
                state, reason, evidence, artifacts = "failed", "inference_unavailable", [], {}
            elif assignment["budgets"]["requests"] < 1 or assignment["budgets"]["tokens"] < 200:
                state, reason, evidence, artifacts = "failed", "inference_budget", [], {}
            else:
                # Mock accounting only. No gateway or paid inference is invoked.
                usage.update(requests=1, tokens=200)
                event("checkpoint", {"checkpoint": "sandbox_starting"})
                result = sandbox.run(assignment, cancelled=cancelled)
                if not isinstance(result, dict) or not {"status", "reason", "evidence", "artifacts"} <= set(result) <= {"status", "reason", "evidence", "artifacts", "cleanup"}:
                    raise p.ProtocolError("Unexpected or missing protocol fields")
                if "cleanup" in result:
                    # Unverified container removal: the attempt is uncertain, never successful or merely cancelled.
                    self._record_cleanup(assignment["attempt_id"], result["cleanup"])
                    if result["status"] != "interrupted" or result["reason"] != "cleanup_unresolved":
                        raise p.ProtocolError("Unresolved cleanup must be reported as an interrupted attempt")
                reply_status, reason, evidence, artifacts = (result[name] for name in ("status", "reason", "evidence", "artifacts"))
                if not isinstance(reply_status, str) or reply_status not in {"succeeded", "failed", "cancelled", "interrupted"} or not isinstance(evidence, list) or len(evidence) > 12:
                    raise p.ProtocolError("Malformed sandbox result")
                state = reply_status
                for item in evidence:
                    p.validate_evidence(item)
                    event("tool", item)
                event("checkpoint", {"checkpoint": "sandbox_finished"})
            if self.clock() >= assignment["expires_at"]:
                state = "interrupted"
                if reason != "cleanup_unresolved":
                    reason = "lease_expired"
            refs = []
            if not isinstance(artifacts, dict) or len(artifacts) > 4 or any(not isinstance(x, bytes) for x in artifacts.values()) or sum(len(x) for x in artifacts.values()) > assignment["budgets"]["artifact_bytes"]:
                raise p.ProtocolError("Sandbox artifacts exceed policy")
            for name, body in sorted(artifacts.items()):
                p.path(name)
                if not isinstance(body, bytes):
                    raise p.ProtocolError("Artifact contents must be bytes")
                refs.append({"path": name, "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)})
            kind = "result" if state == "succeeded" else "cancelled" if state == "cancelled" else "failure"
            event(kind, {"status": state, "reason": reason, "artifacts": refs}, artifacts)
            receipt_state = state  # terminal only after the controller acknowledges
            return state
        finally:
            with closing(sqlite3.connect(self.inbox)) as db:
                db.execute("UPDATE receipts SET state=? WHERE assignment_id=?", (receipt_state, assignment["assignment_id"]))
                db.commit()

    def cancellation(self, signed_cancel: bytes, assignment: dict) -> bool:
        value = p.verify(signed_cancel, "controller", self.controller)
        p.validate_cancel(value)
        if (any(value[k] != assignment[k] for k in ("assignment_id", "attempt_id", "worker_id", "expires_at"))
                or value["assignment_digest"] != p.digest(assignment) or self.clock() >= value["expires_at"]):
            raise p.ProtocolError("Stale or mismatched cancellation")
        return True
