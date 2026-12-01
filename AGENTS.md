# NSX Agent Guide

This file is for AI agents and automated contributors working in
`neuralspotx`. It captures the architectural choices and repo workflows that
should stay stable unless there is a deliberate design change.

## Purpose

`neuralspotx` is the tooling, templating, metadata, and workflow layer for NSX.
It is not just a CLI wrapper. It is the source of truth for:

- app generation and module management
- built-in board and module registry metadata
- configure/build/flash/view workflows
- the public Python API used by future standalone tools

When changing this repo, preserve the architecture first and the CLI surface
second.

## Current Architectural Choices

### App-First Model

NSX is app-first today.

- Each app is a self-contained project directory.
- Apps vendor their own modules and board content locally.
- Module sources are resolved from the packaged registry and cloned as needed.
- An app is the build unit.

Do not silently reintroduce legacy shared source-pool assumptions.

### App-Local Vendoring

Generated apps vendor their dependencies.

- App-local `modules/` content is the dependency snapshot the app actually
  builds with.
- App-local board content should remain explicit and understandable.

Do not replace vendoring with implicit shared build-time dependency resolution.

Generated module inputs belong to the selected build directory at
`<build-dir>/nsx/modules.cmake`. The app-local `cmake/nsx/modules.cmake` is a
board-neutral loader retained for existing app CMake entry points. Never put
an active board's module closure back in that shared source-tree file.

### Registry-Driven Built-Ins

Built-in NSX modules and SDK providers are resolved through packaged registry
metadata, not by scanning sibling folders.

Primary sources:

- `src/neuralspotx/data/registry.lock.yaml`
- app-local `nsx.yml` overrides

Normal resolution order should remain:

1. app-local vendored content
2. app-local registry overrides
3. built-in packaged registry + git-cloned module sources
4. explicit local/custom registrations

Do not reintroduce implicit sibling repo fallback as a default behavior.

Stable registry revisions must be immutable (version tag or full SHA;
`registry_policy.is_immutable_registry_revision`). The packaged
`neuralspotx@main` self-reference is the sole *permanent* floating-ref
allowance (`PERMANENT_FLOATING_REF_KEYS`). Any other floating stable ref is a
temporary branch pin and must be added to
`TEMPORARY_STABLE_FLOATING_REF_ALLOWLIST` with an `expires_on` date
(`FloatingRefAllowance` refuses a permanent entry for anything else). Once
that date passes, `test_temporary_allowances_have_not_expired` fails the
unit-test jobs repo-wide **by design** — the fix is to collapse the pin to a
tag/SHA and delete the allowance, never to extend the date silently.

When a module's source is consolidated into a different `projects` entry
(e.g. absorbed into a monorepo), repoint `modules.<name>.project` **and**
delete the now-unreferenced old `projects.<name>` record in the same
change — see "Project Record Lifecycle" in
the metadata model reference on the docs site and
`neuralspotx.registry_policy.orphaned_registry_project_report`.

Targeted lock updates select Git registry projects through module names, matching
the project vendoring unit. Plain lock and unselected projects keep compatible Git resolutions, including
floating branch commits. New entries and explicit app source or revision edits
resolve normally. An incompatible packaged default requires selecting the project
or a full update. Publish the combined lock only after every requested board succeeds. Keep selection
and reuse in shared operations and validate targeted shared-directory consistency
before writing the affected lock section.

The board descriptor selects the execution target and SDK provider. A virtual
board has its own SoC, BSP and startup. Explicit provider compatibility in module
metadata keeps Apollo HAL dependencies out of Corstone closures. Vendor firmware
sources through the registry and install licensed host simulators separately.

### Library-First Direction

The intended layering is:

1. focused helper/data modules
2. shared operations layer
3. Python API
4. CLI adapters

Today that means:

- shared workflow logic belongs in the `src/neuralspotx/operations/` package
- helper concerns belong in small focused modules and packages such as:
  - `models/`
  - `project_config.py`
  - `module_registry/`
  - `templating.py`
  - `tooling.py`
  - `subprocess_utils/`
- the `api/` package should expose a clean, typed public programmatic surface
- the `cli/` package should stay thin and delegate

When adding behavior, prefer changing the shared library path first and then
have both the API and CLI consume it.

### Typed Internal Models

For definitions NSX owns, prefer dataclasses over ad hoc dictionaries.

Use dataclasses for:

- app request types
- registry project/module entries
- other internal schemas we control

Avoid spreading nested `.get(...)` chains when a typed model is practical.

`ty` (Astral's type checker, pinned exactly in the `lint` group) runs in CI
over `src/neuralspotx` and `tests` and must stay at zero diagnostics. Fix
the type at its source rather than weakening it to `Any`; a `# ty: ignore`
must carry a reason comment; mypy-style `# type: ignore` is not honored by
ty and must not be used. The check runs with `python-platform = "all"` so
Windows-only branches are checked on Linux, and warnings are errors.
Minimum supported Python is 3.11; the CI matrix exercises 3.11 and 3.13.

### Jinja-Based Templating

Generated app content should use Jinja templates where NSX owns the files.

- Template rendering lives in `src/neuralspotx/templating.py`
- App templates live under `src/neuralspotx/templates/`
- Prefer `.j2` templates for files with app/board/SoC substitutions
- App templates are registered in `operations.APP_TEMPLATES` (`AppTemplate`:
  template dir, seeded modules, description, optional `socs` gate)

New template directories are shipped by the `templates/**/*` package-data
glob in `pyproject.toml`, but setuptools expands it with `glob(recursive=True)`
and `**/*` never matches dotfiles — a template's `.gitignore` (or any other
dotfile) needs its own package-data entry (`templates/*/.gitignore` today).
`tests/test_app_templates.py::test_app_template_files_are_packaged` walks every
directory under `src/neuralspotx/templates/` and fails on any file no glob
selects; the `distribution-smoke` CI job proves the same against a built wheel.

Do not add long post-copy string-rewrite logic when templating is a better fit.

### Public Install Path

The public onboarding path matters and must remain healthy.

Supported external flow:

1. install `neuralspotx` with `pipx`
2. run `nsx doctor`
3. run `nsx create-app`
4. run `nsx configure`
5. run `nsx build`

Changes that only work in a local developer checkout but break the public
install path are regressions.

## Working Rules

### Prefer Focused Modules

If `cli/`, `operations/`, or another module starts accumulating multiple
distinct responsibilities, extract a focused helper module instead of growing
the file indefinitely.

Good candidates for extraction:

- config and path handling
- registry parsing and mutation
- subprocess wrappers
- tool discovery
- template rendering
- typed models

### Keep Docs Aligned

When behavior changes, update docs in the same change when practical.

At minimum, check:

- `README.md`
- the published docs under `astro-site/src/content/docs/`
- `docs/maintainers/` when the architecture or a maintainer flow changes
- this `AGENTS.md` file if the architectural rule itself changed

Much of Reference and all of Modules is generated rather than written. Change
the source, not the rendered page: the CLI reference comes from the argparse
tree, the Python API from `__all__`, the configuration schemas from the
loaders, and the module catalog from the registry snapshot.

### Prefer No-Network Tests by Default

Fast local and CI-safe tests are preferred.

- API dispatch tests should be mock-based and fast.
- E2E tests should prefer no-network local flows.
- Avoid tests that download public module repos unless the test is explicitly
  for that path and justified.

### Preserve Friendly Failure Paths

User-facing operations like flash/view/doctor should fail with actionable
messages, not raw tracebacks, unless verbose mode is explicitly requested.

### Environment Variables & Escape Hatches

`nsx` is configured through `nsx.yml`; the environment variables below are the
complete set of runtime knobs and emergency bypasses. Treat the **escape
hatches** as audited, last-resort overrides — they intentionally weaken a
safety check, so any new one must be added here and justified in its PR.

**Escape hatches (bypass a safety check — use sparingly):**

| Variable | Effect | Enforcement site |
| --- | --- | --- |
| `NSX_SKIP_COMPAT_CHECK` | Truthy (`1`/`true`/`yes`/`on`) skips the per-target module↔board/SoC compatibility gate during closure resolution. | `module_registry/_closure.py`; preparation emits advisory CMake diagnostics with the same bypass policy |
| `NSX_ALLOW_VERSION_MISMATCH` | Truthy bypasses the `nsx.lock` ↔ tool major-version compatibility check. | `project_config._check_nsx_version_compatibility` |
| `--sdk-root` / `AppActionRequest.sdk_root` (CMake `NSX_AMBIQSUITE_ROOT_OVERRIDE`) | Builds against an out-of-tree AmbiqSuite instead of the vendored `nsx-ambiqsuite` recorded in `nsx.lock`; lock/SBOM/`--frozen` no longer describe the binary. Not an env var, but the same class of bypass. | `project_config._run_cmake_configure` (single emit site; always emitted, empty clears a cached override) + `operations._build._check_sdk_root` (must be a directory, warns, refused with `--frozen`) |

**Runtime tuning (safe to set; never weaken integrity):**

| Variable | Default | Purpose |
| --- | --- | --- |
| `NSX_CACHE_DIR` | `$XDG_CACHE_HOME/nsx` or `~/.cache/nsx` | Root for all nsx caches (module artifacts, git-artifact hashes, resolve-ref). Single source: `_cache_paths.nsx_cache_root()`. |
| `NSX_DISABLE_MODULE_CACHE` | unset (cache on) | Truthy disables the content-addressed module artifact cache. |
| `NSX_RESOLVE_TTL` | `300` (s) | TTL for the on-disk `git ls-remote` resolve cache; `0` disables it. |
| `NSX_RESOLVE_PARALLELISM` | `8` (capped to the work size) | Worker count for parallel ref resolution; `1` forces serial. |
| `NSX_LOCK_STALE_DAYS` | `14` | Age after which a lock tracking a moving ref is flagged stale; `0` disables the check. |
| `NSX_GIT_RETRIES` | `3` (clamped 1–10) | Total git attempts for transient network failures. |
| `NSX_GIT_RETRY_BASE_DELAY` | `0.5` (s) | First backoff delay between git retries. |
| `NSX_GIT_RETRY_MAX_DELAY` | `8` (s) | Cap on each git retry backoff. |
| `NSX_GIT_LOW_SPEED_LIMIT` | `1000` (B/s) | git stalled-transfer threshold; `0` disables. |
| `NSX_GIT_LOW_SPEED_TIME` | `60` (s) | git stalled-transfer window; `0` disables. |
| `NSX_GIT_TIMEOUT` | `600` (s) | Wall-clock cap per git invocation; `0` disables. |
| `JLINK_PATH` | unset | Explicit full path to the SEGGER J-Link Commander executable when it is not discoverable from `PATH` or a standard install location. |

**External / standard variables honored (not nsx-owned):** `XDG_CACHE_HOME`
and `XDG_CONFIG_HOME` (cache/config roots), `ATFE_ROOT` (Ambiq toolchain probe
in `nsx doctor`).

### Legacy Compatibility Shims

These narrow shims accept pre-v1 / legacy input shapes. Keep them isolated and
clearly named so they can be removed once callers migrate — do not let legacy
spellings leak into new code paths:

- `module_registry/_metadata._normalize_legacy_registry_metadata` — normalizes
  legacy registry-metadata layout into the current schema.
- Legacy singular `target:` / `profile:` manifest keys (alongside the current
  `targets:` block) in `models/_loader.py` / `models/_project.py`.
- Legacy `local: true` module declaration mapped to the `local` lock kind
  (`nsx_lock`).
- String-mixed enums (`Toolchain`, `Scope`, `ModuleType`, `OutdatedStatus`,
  `ProfileStatus`) that compare equal to their legacy plain-string spellings.
- The legacy captured J-Link flash sequence without
  `exec SetFlashDLNoRMWThreshold = 0xFFFFFFFF` (`cmake/debug/recipe.cmake`),
  accepted as policy `legacy` so apps with older vendored `cmake/nsx` keep
  flashing; `nsx flash` warns with a remedy (`nsx lock` for vendored tooling,
  the template path for custom tooling).

### Release Discipline

`neuralspotx` uses PR-first workflow and Release Please.

- Work on feature branches.
- Open PRs instead of pushing feature work directly to `main`.
- Use squash merges.
- Use Conventional Commit titles for squash merges so Release Please can reason
  about releases.

Examples:

- `feat: add board listing command`
- `fix: improve segger connection errors`
- `docs: clarify pipx install workflow`
- `refactor: extract module registry helpers`

## Validation Expectations

Before sending or merging changes, run the relevant checks from repo root:

```bash
pre-commit run --all-files --hook-stage manual
uv run --group lint --group test ty check --error-on-warning src/neuralspotx tests
uv run --group test pytest -q
```

For a change that touches the docs site, its generators or the public Python
or CLI surface, also run:

```bash
npm --prefix astro-site run check
npm --prefix astro-site run build
npm --prefix astro-site run validate
```

Run narrower commands only when appropriate, but prefer not to skip the full
set for cross-cutting changes.

## High-Risk Regressions To Avoid

Avoid introducing these without an explicit design decision:

- implicit sibling-repo dependency resolution
- CLI-only behavior that bypasses the shared operations/API layer
- new internal schema represented as loose nested dictionaries when dataclasses
  are practical
- app generation via brittle text replacement instead of templating
- tests that require private network access for normal CI
- docs that describe a flow different from the implemented product behavior

## Schema Versioning & Break-and-Fix Policy

`nsx` versions its on-disk schemas with an explicit `schema_version` and
**deliberately ships no reader-side migrations**. Pre-1.0 with a controlled
distribution, the cost of carrying migration code outweighs the benefit: a
version mismatch fails loudly with an actionable hint instead of silently
upgrading data. There are two artifact classes with two behaviors:

- **Generated / disposable artifacts** — `nsx.lock`
  (`LOCK_SCHEMA_VERSION`, currently `6`) and the on-disk caches. A mismatch is
  rejected with a typed error that tells the user how to recreate it:
  `nsx lock` regenerates the lock; `nsx cache clean` clears caches. `nsx lock`
  itself catches the lock mismatch and rewrites the file in place. The
  git-artifact-hash cache invalidates legacy and older schemas because its
  version covers hashing semantics as well as JSON layout; the next lock
  operation rewrites the current schema. It hard-fails only on a *newer*
  schema than this tool understands (forward incompatibility).
- **Authored / packaged artifacts** — `registry.lock.yaml`, per-module
  `nsx-module.yaml`, and board descriptors. These ship and move in lockstep
  with the tool, so an **exact** `schema_version` match is required; a mismatch
  raises with an "unsupported schema_version, expected N" message and the
  contributor updates the artifact.

Pre-v1 module metadata may extend schema 1 with additive syntax when existing
valid manifests retain their behavior and older readers reject unsupported
requirements safely. Structured `depends.required` entries (`name`, optional
PEP 440 `version`) are such an extension: older readers require strings and
reject these entries. This does not authorize silently ignored requirements,
reader migrations, or changes to other artifact schemas.

When you change a schema:

1. Bump the version constant (e.g. `LOCK_SCHEMA_VERSION` in
   `nsx_lock/_constants.py`) **and** the writer that emits it.
2. Do **not** add reader code that parses older versions — let the existing
   mismatch guard reject them with the regenerate/upgrade hint.
3. Update any packaged authored artifacts to the new version in the same PR.
4. Keep the failure message actionable (name the remedy: `nsx lock`,
   `nsx cache clean`, or "regenerate this file").

## If You Need To Change The Architecture

When changing a major architectural choice:

1. update the implementation
2. update `docs/maintainers/` and any affected published guide
3. update this file
4. keep the PR description explicit about the design change and why it is worth
   it

## Advisory console metadata exception

Optional `console` declarations (app defaults and per-board overrides) extend
manifest schema 2 without changing existing build or dependency semantics. Older
readers preserve but ignore these declarations, losing only transport warnings.
This narrow exception does not permit unversioned changes to dependency resolution,
build semantics, locks, or other schemas. Exact schema checks and the no-migration
policy remain in force.

### Custom Board and BSP Ownership

Board descriptors use schema 2 and author an explicit `roles.bsp` module/contract
binding. Inheritance shares silicon/display facts, not the parent's binding or
EVB CMake. Family seeds substitute the selected BSP only at the seed boundary;
concrete dependencies must not be silently rewritten. Selected local BSPs have
validated metadata and dependencies, unlike unrelated opaque local modules.

The SDK owns contract qualification and target capability validation. NSX owns
selection, dependency ordering, vendoring, and per-target lock composition.
The lock records exact descriptor and participating contract-manifest bytes;
recompute against materialized sources before builds. Keep the board identity
stable when its BSP provider changes.

### Standalone CMake publication

Prepared apps persist board-scoped inputs under `cmake/nsx-resolved/`, outside
packaged `cmake/nsx/`. Publish only after final creation or successful sync;
ordinary build glue regeneration must not rebaseline metadata fingerprints.
Direct CMake must never invoke NSX or fetch dependencies. Preserve legacy
build-local inputs and pinned loaders during frozen sync. Compiler compatibility
from module metadata is also emitted as an advisory CMake check, preserving
existing explicit compiler override behavior. Dependency resolution remains
strict; the existing compatibility escape hatch is applied at preparation,
not read by CMake.

### Configured debug handoff

`NSX_DEBUG_CONTEXT` requires explicit authored input-contract adoption. App debug
operations consume prepared private captures; legacy build-only/direct-CMake paths
remain supported. Explicit serial overrides/discovery never rewrite the cache.
Explicit configure sets/clears preference; implicit configure preserves only an
owned validated cache preference. Execution inherits evaluated per-target serials.
Verify frozen inputs before any potentially regenerating configure/build step. CMake owns preparation,
evaluated defaults/paths, fingerprint/glob validation and recipe rendering. The
internal `operations._debug_context` package owns strict typed reading and private
snapshot lifetime. Keep dependency declarations explicit and document the
stable-writer requirement; repeated hashes do not provide arbitrary concurrency
safety. Never turn read-only inspection into implicit configure/build. Retain
old cache/artifact exports and direct CMake targets through this pre-v1 transition.

App-scoped physical operations select handlers through `operations._debug_backend`.
Keep capability checks ahead of probe discovery. Flash drivers own snapshot and
programming semantics, including probe identity validation and success evidence.
The shipped J-Link driver consumes the existing v1 CMake handoff. Standalone
explicit-device reset and the FVP runner have separate entry points.
