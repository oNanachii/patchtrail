# PatchTrail project rules

Build a controlled repository debugging and patch-verification workbench for Agent/Python-backend and full-stack job applications. Read docs/IMPLEMENTATION_CONTRACT.md and PROJECT_STATUS.md before continuing.

- Preserve the user's existing projects. This is a new independent project.
- The user personally operates Claude Code. Prepare a frontend handoff; do not launch, log into, or submit work to Claude.
- No arbitrary public repositories, uploaded code, shell strings, or user-provided commands in v0.1. Only the catalog's task fixtures and check IDs.
- The user's later request to simplify imports authorizes v0.3 operator-only browser file imports: bounded explicit text files, private preview, manual commit, the existing immutable catalog and fixed test profiles. Anonymous uploads, archives, remote Git URLs, arbitrary commands, uploaded images/models and automatic dependency installation remain outside scope. Import must never start a model run; live execution still needs its separate user confirmation.
- The user subsequently authorized v0.4 invitation-only BYOK, isolated member workspaces, preflight checks before model calls, and verified replacement-file downloads. Preserve the legacy operator namespace; no platform billing or public sign-up. Keys stay memory-only and remote credential traffic requires HTTPS.
- All runtime checks execute in a container with network disabled and resource limits. If the container runner is unavailable, report that state; never fall back to the host.
- Model credentials stay on the server and out of workspaces, traces, browser state and Git. The default public demo uses a labelled scripted provider. Site-funded curated tasks follow the public demonstration amendment below. Private live runs require operator or member authentication.
- Model claims cannot mark a run successful. A proposal requires approval against its exact digest and workspace version, followed by actual verifier results.
- Checkpoint recovery is explicit; do not claim exactly-once execution or universal sandbox security.
- Tests of the runtime, container integration, real-model effectiveness, user acceptance and interview mastery are separate evidence.
- Reference upstream designs honestly. Do not copy upstream code without attribution and the applicable license. Do not reuse upstream benchmark scores.
- Keep scope small: one agent, SQLite, a bounded tool loop, immutable task fixtures, run events, patch approval and deterministic verification. No speculative multi-agent framework or vector database.

## 2026-11-16 curated public demonstration amendment

The owner authorized development of an explicitly selected, platform-funded demonstration on the three built-in tasks. The service must run the fixed baseline before the first model request, enforce a daily spend cap and a daily per-IP allowance, preserve the exact digest and workspace-version approval, and share the single-worker bounded queue. Scripted mode remains the default. On 2026-11-28 the owner delegated the daily IP limiter implementation to Codex to finish the public demo. An absent limiter or billing configuration selects a visibly scripted run. Imported projects, member BYOK data and operator credentials stay outside this public path. Deployment and enabling actual paid calls require separate authorization.

## Ownership during this turn

- Root: service/providers/API/web/deployment/docs/integration.
- Storage agent: patchtrail/storage.py and tests/test_storage.py.
- Workspace agent: patchtrail/tasks.py, workspace.py, sandbox.py, fixtures/ and corresponding tests.

Coordinate interface changes before changing another owner's files.

- For the operator-only real-bug benchmark, the user's 2026-11-16 task brief authorizes preparing pinned upstream Python sources and their tests. Screening uses the catalog's existing limits, fixed offline container and digest/version approval. The benchmark importer does not extend the public or member import surfaces.

## Owned-repository CI integration

P-E permits the separately enabled GitHub Actions workflow to repair registered ordinary functional regressions on owner-pushed acceptance branches in PatchTrail and Text Model Lab. Keep controller revisions and test profiles pinned, branch and source identities checked, paid attempts capped and idempotent, and the repair in a human-reviewed draft PR. Preserve the original project's full CI and frozen experimental evidence. Operator publication, credential provisioning, paid CI calls, and remote PR creation follow the owner's current authorization.
The user authorized P-D operator-only preparation of reviewed, commit-pinned GitHub codeload archives and hash-locked PyPI wheels on 2026-11-28. The operator CLI uses separate networked dependency builds and read-only, offline test images. Only the registered source and fixed pytest nodes enter a task. Public/member uploads and existing deployment endpoints retain their original scope. A paid three-repository run requires a separately approved plan and cap.
