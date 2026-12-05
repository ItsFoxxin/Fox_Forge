# Fox Den Midnight in FoxForge

FoxForge uses the Workspace variant of Fox Den Midnight (DenKit v0.1) for its
human-review plan artifact. `plan.html` is a self-contained, offline document:
it loads no fonts, scripts, images, or external styles and grants no new action.
The existing Markdown and JSON artifacts remain the compatibility formats.

## Tokens

| Token | Value | Use |
| --- | --- | --- |
| Midnight | `#0B1423` | Page background |
| Slate | `#25384B` | Dense task surfaces |
| Mint | `#97E7CA` | Focus, technical metadata, healthy emphasis |
| Coral | `#F68D91` | Brand and selected task accents |
| Amber | `#F5AD66` | Review-pending and authorization notices |
| Cream | `#F7F5E9` | Primary foreground text |
| Raised Surface | `#142335` | Cards and navigation surfaces |
| Border | `#36495D` | Dividers and outlines |
| Muted Text | `#AFC0D1` | Supporting information |
| Critical Red | `#EF5261` | Reserved for errors and destructive actions |

The canonical values live in `foxforge/denkit.py`. Bright backgrounds use dark
Midnight text. Statuses always include text and shape as well as color. The view
uses system fonts, responsive layout, visible keyboard focus, and reduced-motion
handling without introducing a frontend dependency.

## Rendering and failure semantics

Each subtask card shows its description, capability, dependencies, acceptance
criteria, owned paths and validation requirements; empty lists read
"None recorded." Model prose keeps its line breaks and indentation
(`white-space: pre-wrap`) but is always HTML-escaped; no Markdown or raw HTML is
interpreted. Dynamic text wraps (`overflow-wrap: anywhere`) and grid children use
`minmax(0, 1fr)` so long identifiers, paths and dependency chains do not force
horizontal page scrolling.

`plan.html` is an **optional presentation artifact**. `plan.json`,
`repository-discovery.json`, `model-telemetry.json` and `plan.md` stay required:
if any fails, the task is blocked exactly as before. The HTML is rendered in
memory and written to a temporary file in the artifact directory, fsynced and
atomically renamed, so a partial `plan.html` is never presented and an existing
valid one is not destroyed by a failed rewrite. If rendering (`html_render_failed`)
or writing (`html_write_failed`) fails, planning still succeeds and the task
moves to `awaiting_human_review` without consuming another approval. The CLI then
prints a `WARNING` line to stderr and adds
`"warnings": [{"code": ..., "artifact": "plan.html", "required": false}]` to its
JSON output; the field is absent on success. Warnings contain fixed codes only,
never exception text. The warning is not stored in the database (no migration)
and there is no automatic retry; the duplicate-task path does not regenerate it.

**Limitations.** `plan.html` is never authoritative: `plan.json` and `plan.md` are.
A failed replacement of an existing file leaves the older `plan.html` in place, so
the HTML can be stale. Operators must act on the immediate warning and verify that
`plan.html` is current (for example against `plan.json`) before relying on it. The
warning is not a durable retry record and is not stored; nothing re-runs generation.

## Scope

DenKit v0.1 applies to the static plan review surface only. A future dashboard
can consume the same semantic tokens, but this change does not add a server,
authentication surface, JavaScript runtime, or dashboard architecture.
