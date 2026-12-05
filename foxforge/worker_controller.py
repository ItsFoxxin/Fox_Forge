"""Controller-owned worker attempts in the existing SQLite control plane.

Only synthetic tasks can be issued. Planning records never authorize execution.
No shell, Docker or inference calls are made by this module.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from uuid import uuid4

from . import worker_protocol as p
from .control_plane import ControlPlane
from .capabilities import get_capability
from .worker_fixture import PROFILE_DIGEST, repository


class ArtifactPersistenceError(p.ProtocolError):
    """Artifact staging/promotion failed; any partial files are preserved, never deleted."""
    code = "artifact_persistence_failed"


STAGING = ".staging"      # attempt-specific, uncommitted evidence: artifacts/.staging/<attempt>/
MANIFEST = ".manifest.json"  # reserved record in each attempt directory (leading dots are never valid artifact names)


class WorkerController:
    def __init__(self, store: ControlPlane, signing_key, *, trusted_actor_ids: set[int], clock=time.time, concurrency=1):
        if not trusted_actor_ids or any(type(x) is not int or x <= 0 for x in trusted_actor_ids):
            raise p.ProtocolError("Explicit trusted operator IDs required")
        p.integer(concurrency, 1, 4)
        self.store, self.key, self.actors, self.clock, self.concurrency = store, signing_key, frozenset(trusted_actor_ids), clock, concurrency
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS workers_v1(
                    id TEXT PRIMARY KEY, identity_json TEXT NOT NULL, active INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS worker_attempts_v1(
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE, worker_id TEXT NOT NULL REFERENCES workers_v1(id),
                    assignment_json TEXT NOT NULL, assignment_digest TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
                    sequence INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT);
                CREATE TABLE IF NOT EXISTS worker_events_v1(
                    attempt_id TEXT NOT NULL REFERENCES worker_attempts_v1(id), sequence INTEGER NOT NULL,
                    event_digest TEXT NOT NULL UNIQUE, event_json TEXT NOT NULL,
                    PRIMARY KEY(attempt_id,sequence));
            """)

    def _audit(self, db, event, outcome, **detail):
        self.store._audit(db, None, "worker." + event, outcome, detail)

    def register(self, signed_identity: bytes, *, trusted_public_key: str):
        # The public key is approved by an operator out of band, never by this message.
        raw = p.decode(signed_identity)
        if not isinstance(raw, dict):
            raise p.ProtocolError("Expected signed worker identity")
        identity = p.verify(signed_identity, raw.get("key_id"), trusted_public_key)
        p.validate_identity(identity)
        if raw["key_id"] != identity["worker_id"] or identity["public_key"] != trusted_public_key or identity["capabilities"] != ["quality.assurance"]:
            raise p.ProtocolError("Worker identity/capabilities are not operator approved")
        encoded = self.store._safe_json(identity)
        with self.store.transaction() as db:
            old = db.execute("SELECT * FROM workers_v1 WHERE id=?", (identity["worker_id"],)).fetchone()
            if old and (old["identity_json"] != encoded or not old["active"]):
                raise p.ProtocolError("Worker replacement or reactivation requires separate approval")
            db.execute("INSERT OR IGNORE INTO workers_v1 VALUES (?,?,1)", (identity["worker_id"], encoded))
            self._audit(db, "registered", "allowed", worker_id=identity["worker_id"], public_key_digest=p.digest(trusted_public_key))

    def issue_fixture(self, worker_id: str, *, actor_id: int, scenario="success", duration=60,
                      operations=None, write_paths=None, budgets=None):
        if actor_id not in self.actors or type(actor_id) is not int:
            raise p.ProtocolError("Execution requires an explicitly trusted operator")
        p.integer(duration, 1, 300)
        now = int(self.clock())
        assignment = {"kind": "assignment", "assignment_id": "assignment_" + uuid4().hex,
            "task_id": "fixture_" + uuid4().hex, "attempt_id": "attempt_" + uuid4().hex,
            "worker_id": worker_id, "repository": repository(), "capability": "quality.assurance",
            "operations": operations if operations is not None else sorted(p.OPERATIONS),
            "read_paths": sorted(["calculator.py", "test_calculator.py"]),
            "write_paths": write_paths if write_paths is not None else ["test_calculator.py"],
            "policy_version": 1, "profile_digest": PROFILE_DIGEST, "issued_at": now,
            "expires_at": now + duration, "budgets": budgets if budgets is not None else {**p.MAXIMA, "requests": 1, "tokens": 512},
            "parameters": {"fixture": "calculator", "scenario": scenario}}
        assignment["approval"] = {"actor_id": actor_id, "task_id": assignment["task_id"], "action": "fixture.execute",
            "repository_id": 1, "base_sha": assignment["repository"]["base_sha"],
            "parameters_digest": p.digest(p.execution_parameters(assignment)), "expires_at": assignment["expires_at"]}
        p.validate_assignment(assignment)
        registered_operations = {tool.operation for tool in get_capability(assignment["capability"]).tools}
        if any(operation not in registered_operations for operation in assignment["operations"]):
            raise p.ProtocolError("Assignment exceeds the central capability catalog")
        if any(x not in {"test_calculator.py"} for x in assignment["write_paths"]):
            raise p.ProtocolError("Fixture writes must be confined to test_calculator.py")
        with self.store.transaction() as db:
            worker = db.execute("SELECT * FROM workers_v1 WHERE id=? AND active=1", (worker_id,)).fetchone()
            if not worker:
                raise p.ProtocolError("Unregistered worker")
            count = db.execute("SELECT COUNT(*) FROM worker_attempts_v1 WHERE state IN ('issued','accepted')").fetchone()[0]
            busy = db.execute("SELECT 1 FROM worker_attempts_v1 WHERE worker_id=? AND state IN ('issued','accepted')", (worker_id,)).fetchone()
            if count >= self.concurrency or busy:
                raise p.ProtocolError("Worker concurrency limit reached")
            db.execute("INSERT INTO worker_attempts_v1(id,task_id,worker_id,assignment_json,assignment_digest,state) VALUES (?,?,?,?,?,'issued')",
                (assignment["attempt_id"], assignment["task_id"], worker_id, self.store._safe_json(assignment), p.digest(assignment)))
            self._audit(db, "authorized", "allowed", attempt_id=assignment["attempt_id"], actor_id=actor_id,
                        scope=assignment["approval"], assignment_digest=p.digest(assignment))
        return p.sign(assignment, "controller", self.key)

    def attempt(self, attempt_id):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM worker_attempts_v1 WHERE id=?", (attempt_id,)).fetchone()
        if not row:
            raise p.ProtocolError("Unknown execution attempt")
        return dict(row)

    def ingest(self, raw: bytes, *, artifacts: dict[str, bytes] | None = None):
        try:
            return self._ingest(raw, artifacts=artifacts)
        except p.ProtocolError as problem:
            with self.store.transaction() as db:
                self._audit(db, "message_rejected", "denied", code=getattr(problem, "code", "protocol_rejected"),
                            message_digest=hashlib.sha256(raw[:p.MAX_MESSAGE] if isinstance(raw, bytes) else b"").hexdigest())
            raise

    def _ingest(self, raw: bytes, *, artifacts: dict[str, bytes] | None = None):
        outer = p.decode(raw)
        if not isinstance(outer, dict) or not isinstance(outer.get("key_id"), str):
            raise p.ProtocolError("Missing worker identity")
        staged = False
        with self.store.transaction() as db:
            worker = db.execute("SELECT * FROM workers_v1 WHERE id=? AND active=1", (outer["key_id"],)).fetchone()
            if not worker:
                raise p.ProtocolError("Unknown or revoked worker")
            event = p.verify(raw, worker["id"], json.loads(worker["identity_json"])["public_key"])
            p.validate_event(event)
            row = db.execute("SELECT * FROM worker_attempts_v1 WHERE id=?", (event["attempt_id"],)).fetchone()
            if not row:
                raise p.ProtocolError("Unknown attempt")
            assignment = json.loads(row["assignment_json"])
            if any(event[k] != assignment[k] for k in ("assignment_id", "attempt_id", "worker_id")) or event["assignment_digest"] != row["assignment_digest"]:
                raise p.ProtocolError("Stale or cross-task result")
            if self.clock() >= assignment["expires_at"] or row["state"] not in {"issued", "accepted"}:
                raise p.ProtocolError("Lease expired, cancelled or already completed")
            if event["sequence"] != row["sequence"] + 1 or (row["state"] == "issued") != (event["kind"] == "accepted"):
                raise p.ProtocolError("Replay or out-of-order event")
            for key in ("requests", "tokens"):
                if not row[key] <= event["usage"][key] <= assignment["budgets"][key]:
                    raise p.ProtocolError("Worker exceeded or reset resource accounting")
            if event["kind"] == "tool":
                ev = event["data"]
                allowed = ev["operation"] in assignment["operations"] and (
                    ev["target"] in assignment["write_paths"] if ev["operation"] == "workspace.write" else
                    ev["target"] == "calculator-tests" if ev["operation"] == "validation.execute" else ev["target"] in assignment["read_paths"])
                if not allowed and ev["outcome"] != "denied":
                    raise p.ProtocolError("Tool evidence exceeds assignment scope")
            terminal = event["kind"] in {"result", "failure", "cancelled"}
            if terminal:
                self._verify_artifacts(event["data"]["artifacts"], artifacts or {}, assignment["budgets"]["artifact_bytes"])
                if event["kind"] == "result":
                    evidence = [json.loads(r[0])["data"] for r in db.execute("SELECT event_json FROM worker_events_v1 WHERE attempt_id=?", (row["id"],)) if json.loads(r[0])["kind"] == "tool"]
                    if not any(e["operation"] == "validation.execute" and e["outcome"] == "succeeded" for e in evidence):
                        raise p.ProtocolError("Success requires actual validation evidence")
                # Files go to attempt-specific staging only. They are promoted to the committed
                # location after the SQLite commit below; the two are NOT one atomic transaction.
                staged = self._stage_artifacts(assignment, event, artifacts or {})
            elif artifacts:
                raise p.ProtocolError("Artifacts only accompany final results")
            state = event["data"]["status"] if terminal else "accepted"
            safe = self.store._safe_json(event)
            db.execute("INSERT INTO worker_events_v1 VALUES (?,?,?,?)", (row["id"], event["sequence"], p.digest(event), safe))
            db.execute("UPDATE worker_attempts_v1 SET state=?,sequence=?,requests=?,tokens=?,result_json=? WHERE id=?",
                (state, event["sequence"], event["usage"]["requests"], event["usage"]["tokens"], safe if terminal else None, row["id"]))
            self._audit(db, event["kind"], state, attempt_id=row["id"], sequence=event["sequence"],
                        event_digest=p.digest(event), data=event["data"])
        if staged:
            self._complete_promotion(assignment)
        return state

    def _root(self):
        return self.store.path.parent / "artifacts"

    @staticmethod
    def _make_directories(*directories):
        for directory in directories:
            if directory.is_symlink():
                raise ArtifactPersistenceError("Artifact directories cannot be symlinks")
            directory.mkdir(mode=0o700, exist_ok=True)

    @staticmethod
    def _sync_directories(*directories):
        if hasattr(os, "O_DIRECTORY"):
            for directory in directories:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

    @staticmethod
    def _write_new(target, body):
        if target.is_symlink():
            raise ArtifactPersistenceError("Artifact symlinks are forbidden")
        with target.open("xb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())

    def _stage_artifacts(self, assignment, event, contents):
        """Write one terminal event's artifacts to attempt-specific staging. Returns True if staged.

        Runs after every contract/integrity check and before the SQLite commit. Nothing here
        is committed evidence. Existing staged or committed files are never overwritten,
        deleted or adopted; a conflict rejects the event and preserves what was found.
        """
        if not contents:
            return False
        if any("/" in name for name in contents):  # prototype exports flat, bounded artifacts only
            raise ArtifactPersistenceError("Nested artifacts are not supported by the prototype")
        root = self._root()
        committed = root / assignment["task_id"] / assignment["attempt_id"]
        staging = root / STAGING / assignment["attempt_id"]
        try:
            for ancestor in (root, root / assignment["task_id"], committed):
                if ancestor.is_symlink():
                    raise ArtifactPersistenceError("Artifact directories cannot be symlinks")
            if committed.exists():
                raise ArtifactPersistenceError("Committed artifact location already holds unrelated evidence; preserved for inspection")
            self._make_directories(root, root / STAGING, staging)
            manifest = p.canonical({"version": 1, "task_id": assignment["task_id"], "attempt_id": assignment["attempt_id"],
                                    "event_digest": p.digest(event), "artifacts": event["data"]["artifacts"]})
            existing = {entry.name for entry in staging.iterdir()}
            # Manifest first, so interrupted persistence is identifiable as incomplete.
            for name, body in [(MANIFEST, manifest), *sorted(contents.items())]:
                target = staging / name
                if name in existing or target.exists() or target.is_symlink():
                    if target.is_symlink() or target.read_bytes() != body:
                        raise ArtifactPersistenceError("Refusing to overwrite staged artifact evidence")
                else:
                    self._write_new(target, body)
            self._sync_directories(staging, staging.parent, root)
        except OSError:
            raise ArtifactPersistenceError("Artifact staging failed; partial staged evidence is preserved") from None
        return True

    def _complete_promotion(self, assignment):
        """After the SQLite commit, atomically move verified staged files to the committed location.

        A failure leaves the committed record and the staged files in place; the pending
        promotion is audited and found by `reconcile_artifacts`. It is never retried silently.
        """
        try:
            self._promote(assignment["task_id"], assignment["attempt_id"])
        except (OSError, p.ProtocolError):
            with self.store.transaction() as db:
                self._audit(db, "artifact_promotion_pending", "pending", attempt_id=assignment["attempt_id"])

    def _promote(self, task_id, attempt_id):
        root = self._root()
        staging, committed = root / STAGING / attempt_id, root / task_id / attempt_id
        row = self.attempt(attempt_id)
        refs = json.loads(row["result_json"])["data"]["artifacts"] if row["result_json"] else []
        if row["task_id"] != task_id or not refs:
            raise ArtifactPersistenceError("No committed artifact references for this attempt")
        for ancestor in (root, root / STAGING, staging, root / task_id, committed):
            if ancestor.is_symlink():
                raise ArtifactPersistenceError("Artifact directories cannot be symlinks")
        if committed.exists():
            raise ArtifactPersistenceError("Committed artifact location already exists; refusing to overwrite")
        if self._inspect_directory(staging, refs, task_id, attempt_id):
            raise ArtifactPersistenceError("Staged artifacts do not match the committed result")
        self._make_directories(root / task_id)
        os.rename(staging, committed)  # atomic within one filesystem; never replaces existing evidence
        self._sync_directories(committed.parent, staging.parent, root)

    @staticmethod
    def _inspect_directory(directory, refs, task_id, attempt_id):
        """Return sorted problem codes for one attempt directory against the committed references."""
        problems = set()
        expected = {ref["path"]: ref for ref in refs}
        entries = {}
        for entry in directory.iterdir():
            if entry.is_symlink():
                problems.add("symlink")
            elif entry.is_file():
                entries[entry.name] = entry
            else:
                problems.add("unexpected_entry")
        for name, ref in expected.items():
            entry = entries.get(name)
            if entry is None:
                problems.add("missing")
                continue
            body = entry.read_bytes()
            if len(body) != ref["size"] or hashlib.sha256(body).hexdigest() != ref["sha256"]:
                problems.add("mismatched")
        if set(entries) - set(expected) - {MANIFEST}:
            problems.add("unreferenced")
        record = entries.get(MANIFEST)
        if record is None:
            problems.add("manifest_missing")
        else:
            try:
                value = json.loads(record.read_bytes())
                if value.get("task_id") != task_id or value.get("attempt_id") != attempt_id or value.get("artifacts") != refs:
                    problems.add("manifest_mismatch")
            except (ValueError, AttributeError):
                problems.add("manifest_mismatch")
        return sorted(problems)

    def reconcile_artifacts(self, *, promote=False):
        """Compare the artifact tree with committed attempt records. Read-only unless promote=True.

        Reports (sorted, repeatable, never deleting, overwriting or adopting anything):
        `committed` attempts whose files match their signed result; `pending_promotion`
        (committed result, verified staged files not yet moved); `missing`/`mismatched` committed
        evidence; `orphaned_staging` (staged, no committed result: incomplete or uncommitted);
        `orphaned_committed` (files at a committed location with no matching committed
        result); and `inconsistent` (symlinks, duplicate copies, unreferenced or
        corrupted files). `promote=True` is an explicit operator action that only
        performs the missing rename for staged sets that exactly match a committed result.
        """
        root = self._root()
        with self.store.connect() as db:
            rows = db.execute("SELECT id,task_id,state,result_json FROM worker_attempts_v1").fetchall()
        report = {name: [] for name in ("committed", "pending_promotion", "promoted", "missing", "mismatched",
                                        "orphaned_staging", "orphaned_committed", "inconsistent")}
        expected, details = {}, {}
        for row in rows:
            if row["result_json"]:
                refs = json.loads(row["result_json"])["data"]["artifacts"]
                if refs:
                    expected[row["id"]] = (row["task_id"], refs)
        if root.is_symlink():
            report["inconsistent"].append("artifacts")
            return {**report, "consistent": False, "details": {}}
        staging_root = root / STAGING
        for attempt_id, (task_id, refs) in sorted(expected.items()):
            committed, staged = root / task_id / attempt_id, staging_root / attempt_id
            if committed.is_symlink() or staged.is_symlink() or (task_id and (root / task_id).is_symlink()):
                report["inconsistent"].append(attempt_id)
            elif committed.is_dir():
                problems = self._inspect_directory(committed, refs, task_id, attempt_id)
                if staged.exists():
                    report["inconsistent"].append(attempt_id)  # duplicate copy preserved, not chosen between
                elif not problems:
                    report["committed"].append(attempt_id)
                else:
                    details[attempt_id] = problems
                    if set(problems) - {"missing", "mismatched"}:
                        report["inconsistent"].append(attempt_id)
                    else:
                        report["mismatched" if "mismatched" in problems else "missing"].append(attempt_id)
            elif staged.is_dir():
                problems = self._inspect_directory(staged, refs, task_id, attempt_id)
                if problems:
                    details[attempt_id] = problems
                    report["inconsistent"].append(attempt_id)
                elif promote:
                    try:
                        self._promote(task_id, attempt_id)
                    except (OSError, p.ProtocolError):
                        report["pending_promotion"].append(attempt_id)
                    else:
                        with self.store.transaction() as db:
                            self._audit(db, "artifact_promoted", "reconciled", attempt_id=attempt_id)
                        report["promoted"].append(attempt_id)
                else:
                    report["pending_promotion"].append(attempt_id)
            else:
                report["missing"].append(attempt_id)
        if staging_root.is_symlink():
            report["inconsistent"].append(STAGING)
        elif staging_root.is_dir():
            for entry in sorted(staging_root.iterdir()):
                if entry.name not in expected:
                    report["orphaned_staging"].append(entry.name)
        if root.is_dir():
            for task_dir in sorted(root.iterdir()):
                if task_dir.name == STAGING or not (task_dir.name.startswith("fixture_") or task_dir.name in {row["task_id"] for row in rows}):
                    continue  # core planning artifacts share this root and are not worker evidence
                if task_dir.is_symlink() or not task_dir.is_dir():
                    report["inconsistent"].append(task_dir.name)
                    continue
                for attempt_dir in sorted(task_dir.iterdir()):
                    if expected.get(attempt_dir.name, (None,))[0] != task_dir.name:
                        report["orphaned_committed"].append(f"{task_dir.name}/{attempt_dir.name}")
        for name in report:
            report[name] = sorted(set(report[name]))
        report["consistent"] = not any(report[name] for name in report if name not in {"committed", "promoted"})
        report["details"] = {key: details[key] for key in sorted(details)}
        return report

    @staticmethod
    def _verify_artifacts(refs, contents, maximum):
        if set(contents) != {x["path"] for x in refs} or sum(x["size"] for x in refs) > maximum:
            raise p.ProtocolError("Artifact manifest/size mismatch")
        for ref in refs:
            body = contents[ref["path"]]
            if not isinstance(body, bytes) or len(body) != ref["size"] or hashlib.sha256(body).hexdigest() != ref["sha256"]:
                raise p.ProtocolError("Artifact integrity failure")

    def cancel(self, attempt_id: str, *, actor_id: int):
        if type(actor_id) is not int or actor_id not in self.actors:
            raise p.ProtocolError("Cancellation requires trusted operator")
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM worker_attempts_v1 WHERE id=?", (attempt_id,)).fetchone()
            if not row or row["state"] not in {"issued", "accepted"}:
                raise p.ProtocolError("No cancellable lease")
            assignment = json.loads(row["assignment_json"])
            if self.clock() >= assignment["expires_at"]:
                raise p.ProtocolError("Expired leases require recovery, not cancellation")
            message = {"kind": "cancel", "assignment_id": assignment["assignment_id"], "attempt_id": attempt_id,
                       "worker_id": row["worker_id"], "assignment_digest": row["assignment_digest"], "expires_at": assignment["expires_at"]}
            p.validate_cancel(message)
            db.execute("UPDATE worker_attempts_v1 SET state='cancelled' WHERE id=?", (attempt_id,))
            self._audit(db, "cancelled", "cancelled", attempt_id=attempt_id, actor_id=actor_id)
        return p.sign(message, "controller", self.key)

    def recover_expired(self):
        # Never restart an uncertain attempt or refund its inference reservation.
        changed = []
        with self.store.transaction() as db:
            for row in db.execute("SELECT * FROM worker_attempts_v1 WHERE state IN ('issued','accepted')").fetchall():
                if self.clock() >= json.loads(row["assignment_json"])["expires_at"]:
                    db.execute("UPDATE worker_attempts_v1 SET state='interrupted' WHERE id=?", (row["id"],))
                    self._audit(db, "recovered", "interrupted", attempt_id=row["id"])
                    changed.append(row["id"])
        return changed
