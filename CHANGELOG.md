# Changelog

## Unreleased

## 0.4.0

- Add a bounded, versioned Ed25519-signed JSON worker protocol with exact
  assignment/action/revision/path/budget scope, replay protection and cancellation.
- Reuse control-plane SQLite for worker identities, leases, execution attempts,
  ordered events and audit; preserve issue/planning authorization separation.
- Add a separate optional disposable Linux sandbox with mock inference, fixed
  fixture tools/tests, network denial, non-root/read-only execution, resource/output
  bounds, cancellation, expired-container cleanup and durable worker replay inbox.
- Add separate centrally versioned Qwen profiles, explicit approved model export
  and configuration-integrity checks; preserve all six legacy templates/settings.
- Add worker protocol/security/profile tests, real-container CI probes and a
  documented threat model, developer guide and staged legacy consolidation plan.
- Include worker tables/artifacts in existing backup verification. No core task
  records, legacy histories or production installations are rewritten.
- Add a self-contained Fox Den Midnight (`DenKit v0.1`) HTML view for validated
  implementation plans while preserving the existing Markdown and JSON artifacts.
  The view shows every subtask field, preserves multiline prose, and wraps long
  content; `plan.html` is optional, written atomically, and a failure to produce it
  is reported as a warning without blocking planning.
- Centralize the ten semantic theme tokens and document their accessible,
  dependency-free use for future FoxForge surfaces.
- Security corrections: verify Docker container removal (or independently proven
  absence) and report unresolved cleanup as an uncertain `interrupted` attempt with
  the container identity preserved; stage artifacts per attempt, promote them only
  after the SQLite commit, and add repeatable artifact reconciliation. Backup
  verification now requires committed worker artifacts to match their results.

Deployment impact: worker execution is synthetic-only and optional. No worker is
added to production Compose. Deploy no prototype on the existing control-plane VM;
use a separate disposable Docker host/CI runner. See docs/WORKER_FOUNDATION.md.
Real Qwen/inference, live issues, publishing, remote worker transport, autonomous
coding, deployment and infrastructure operations remain deferred to later
numbered releases such as 0.4.1.

Upgrade from 0.3.1: the planning control plane and legacy assets are compatible and
need no migration; schema version 1 is retained and worker tables are additive,
created only if a worker controller is run against a database. Verify a backup with
`storage backup`/`storage verify` first, and keep the 0.3.1 image and a verified
backup for rollback. Older readers ignore worker tables but cannot validate worker
histories, so archive and verify with 0.4.0 before any rollback. See
docs/CONTAINER_DEPLOYMENT.md and docs/WORKER_FOUNDATION.md.

Limitation: `plan.html` is optional and not authoritative. A failed replacement may
leave an older `plan.html`, and its warning is not a durable retry record; use
`plan.json` and `plan.md` and verify HTML freshness. See docs/DENKIT.md.

## 0.3.1

- Add a digest-pinned Python 3.13/Debian container with a restricted one-shot CLI,
  non-root UID, read-only repositories/config, and bounded writable storage.
- Deploy FreeLLMAPI separately at reviewed commit
  `5646971602a89436ce4921b0f04b99ac7bcc3728`, pinned image digest, loopback dashboard,
  non-root runtime, independent encrypted state, and no updater/socket integration.
- Add secret-file credentials, task-specific model/provider policies, explicit
  model IDs, bounded input/output/request reservations, retry ceilings and timeout
  handling. Default to one request and zero retries. Record sanitized outcomes,
  latency and reported token counters; rate limits never automatically retry.
- Add `doctor` with optional authenticated model-list probing; require explicit
  existing storage paths and intentional initialization for a new database.
- Add SQLite-consistent non-overwriting backups, integrity/count/hash checks and
  recovery verification. Keep schema 1 and existing records; add `model_requests`.
- Recheck registered numeric repository identity and local origin during planning,
  constrain repositories to the configured storage root, and use direct bounded
  Git-object discovery without executing project code.
- Preserve 0.3.0 planning/authorization/artifacts and legacy venv commands.
- Audit all six Qwen roles and legacy execution/state/Git/approval boundaries;
  document a provider-independent worker protocol and 0.4.x migration gates.
  Reject direct legacy execution/publishing calls in control-plane image mode
  and distinguish relayed model proposals from authorization.
- Add minimal task/tool/approval-scope data contracts, release CI, tests, Debian
  migration/rollback instructions and explicit gateway trust limitations.

Deployment impact: `FOXFORGE_DATA_DIR` and `FOXFORGE_REPOS_DIR` are required.
Implicit home databases are no longer created. Live inference additionally needs
`FOXFORGE_MODEL_POLICY_FILE` and an approved model/route. Container host data/config
paths differ from the old venv while internal paths are preserved. Migration is
manual and gated on verified backups, candidate tests and human approval.

Deferred: coding or multi-agent workers, arbitrary shell tools, autonomous GitHub
modification/PRs, infrastructure administration, service remediation, research
workflows, Discord approvals, workload-priority scheduling, a full dashboard,
and unattended deployment. No live migration or merge is performed by this release.
