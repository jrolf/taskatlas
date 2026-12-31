# Changelog

All notable changes to taskatlas will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

---

## [0.3.0] - 2026-12-30

### Added
- `Goal.achieve()` and `set_status("achieved")` now require every criterion verdict to be `passed`. Goals with no criteria can still be achieved. Pass `force=True` to override with outside evidence. `atlas_upsert_goal` accepts `criterion_verdicts` and `force`.
- Optional unique `alias` on Dreams, Goals, and Tasks. Canonical `d-` / `g-` / `t-` IDs stay immutable. Lookups, tools, filters, and scoped views accept either the generated ID or the alias.
- Optional Task execution fields `role`, `allowed_paths`, and `verify`, omitted from views when unused. `complete(..., verification_level=...)` records the verification that actually happened.
- Optional claim leases via `claim(..., lease_seconds=...)` and `claim_next(..., lease_seconds=...)`. `heartbeat()` extends a live lease. Expired claims are reclaimable; permanent claims remain the default.
- `Atlas.merge(other, base=None)` reconciles a copied Atlas. An idle parent takes the fast path. A moved parent requires `base=` and three-way merge. Conflicts raise instead of last-write-win.
- Worker tool profile: `tool_schemas(profile="worker")` exposes `atlas_orient`, `atlas_claim_next`, `atlas_complete_task`, and `atlas_note`. The default full profile remains the original nine planner tools.

### Changed
- Criterion verdicts now gate achievement rather than remaining bookkeeping only.

---

## [0.2.0] - 2026-12-20

### Added
- Optional `max_chars` budget on `Atlas.brief()`, entity `brief()` methods, and `atlas_orient`. Truncation keeps the ready queue visible and never exceeds the requested character cap.
- `Atlas.claim_next()` claims the top ready leaf with the same readiness rules as `queue()` and returns hydrated context for the short worker loop.
- Atlas save generation with compare-and-swap refusal. `save()` takes a sibling lock file, writes `generation + 1`, and refuses to overwrite a newer on-disk generation. Missing generation on load defaults to `0`. Schema stays `0.3.0`.
- In-process `Atlas` reentrant lock around mutations, consistent queries, and `claim_next()`, so threads sharing one Atlas cannot interleave a pickup.
- Additive `Goal.set_criterion_verdict()` records (`open`, `passed`, `failed`) beside string `criteria`. `achieve()` still does not consult verdicts.
- `Task.claimed_at` stamped on claim and cleared on release, complete, cancel, or a terminal move. This is an observation timestamp, not a lease.

### Fixed
- `Atlas.as_actor()` now stores its overlay in a per-Atlas `ContextVar`, so overlapping actor blocks in different threads no longer stamp the wrong provenance.

---

## [0.1.0] - 2026-11-18

### Added
- **Optional `Dream` horizon (`ta.Dream`, `d-` prefix):** Top-level open-world vision layer above `Goal` with `vision`, statuses (`seed`, `active`, `dormant`, `realized`, `abandoned`), milestone momentum tracking (`dream.progress()`), and automatic stall detection (`no_active_goals`, `no_open_tasks`, `all_tasks_blocked`). Views use progressive disclosure so zero-dream Atlases have zero dream clutter.
- **Goal acceptance criteria & outcomes:** `Goal` now supports falsifiable `criteria` (`add_criterion()`, `remove_criterion()`), `outcome` summaries, and explicit `achieve()` / `abandon()` lifecycle helpers.
- **Task completion & cancellation receipts:** `task.complete(summary, artifacts=..., data=...)` and `task.cancel(reason, superseded_by=...)` record structured receipts on `task.result` and automatically propagate upstream receipts into downstream `context()` and `brief()`.
- **External holds & live topological blockage:** Added `hold(reason)` / `unhold(reason)` (`is_held`, `hold_reason`) alongside live `is_topologically_blocked` and `is_blocked` properties, plus `.blocks(target)`, `.blockers()`, `.dependencies()`, and `.dependents()`.
- **Actor provenance & worker claims:** Added `atlas.as_actor(...)` context manager, `actor` attribution on `Event` and notes, and conflict-checked `task.claim()` / `task.release()` ownership for multi-agent coordination.
- **Temporal continuity primitives:** Added `atlas.cursor`, `atlas.events_since(cursor)`, `atlas.copy()`, `atlas.diff(other)` (with `newly_unblocked_tasks` and `newly_blocked_tasks`), and `atlas.compact(...)`.
- **Token-tight briefings & zero-dependency agent tool seam:** Added `.brief()` Markdown renderers on `Atlas`, `Dream`, `Goal`, and `Task`, plus `atlas.tool_schemas()`, `atlas.dispatch()`, and `atlas.as_tools()` in `taskatlas/_tools.py`.

### Changed
- **Bound-from-birth factory model:** `Atlas` (and bound parents `Dream`, `Goal`, `Task`) is now the sole entity factory; direct unbound instantiation raises `TypeError` with guidance, and `add_*()` is cleanly separated from `attach_*()`.
- **Orthogonal lifecycle, blockage, and archival model:** Separated workflow `stage` (`inbox`, `ready`, `active`, `review`, `done`, `canceled`) and `Goal.status` (`proposed`, `active`, `paused`, `achieved`, `abandoned`) from `is_blocked` and `archived: bool` (`archive()` / `unarchive()`), preventing archived or obsolete tasks from corrupting `goal.progress()`.
- **Canonical acyclic links:** Simplified `LINK_KINDS` to `depends_on`, `relates_to`, and `derived_from`, enforcing DAG acyclicity on `depends_on` and normalizing `b.blocks(a)` to canonical `a -> depends_on -> b` edges.
- **Transitive containment & critical-path `queue()`:** `goal.progress()`, `board()`, `queue()`, `tree()`, and `get_tasks()` / `get_goals()` now traverse `Dream -> Goal -> Subgoal -> Task -> Subtask` transitively; `atlas.queue()` filters blocked/held/review/paused/claimed items and computes critical-path `effective_priority` inheritance.
- **Single-store immutable events & hardened persistence:** Events are stored and serialized once on `Atlas` (`schema 0.3.0`, with automatic migration from `0.2.0` payloads), `Event` and `Link` instances are immutable, tracked entity fields are read-only properties, `atlas.save()` is POSIX-atomic (`mkstemp` + `fsync` + `os.replace`), and `Atlas.from_dict()` validates bidirectional referential integrity.

### Removed
- Removed broken custom `task_stages` and `goal_statuses` overrides on `Atlas` in favor of a single coherent lifecycle model with defined readiness and progress semantics.
- Removed redundant/ornamental link kinds (`blocks` as a separate stored edge kind, `supports`, `duplicates`, `conflicts_with`).

---

## [0.0.2] - 2026-03-15

### Added
- `CONTRIBUTING.md` - branch model, dev setup, PR guidelines, release process
- `SECURITY.md` - vulnerability reporting and scope statement
- `.github/workflows/ci.yml` - automated pytest runs across Python 3.10, 3.11, 3.12, and 3.13 on every push and pull request
- PyPI, Python version, license, and CI status badges in `README.md`
- `Contributing` section in `README.md`
- `Changelog` URL in `pyproject.toml` project URLs
- Ruff linting configuration in `pyproject.toml`
- `ruff` added to `dev` optional dependencies

### Changed
- Tutorial `01_quickstart.md` install step updated from `pip install -e .` to `pip install taskatlas`
- `CONCEPT.md` and `CRITICAL_REVIEW.md` removed from git tracking (files kept locally)

---

## [0.0.1] - 2026-03-15

### Added
- `Atlas` - root container owning all goals, tasks, links, and events
- `Goal` - higher-order intended outcomes with statuses: `proposed`, `active`, `paused`, `achieved`, `archived`
- `Task` - actionable work units with stages: `inbox`, `ready`, `active`, `blocked`, `review`, `done`, `archived`
- `Link` - typed cross-references between entities (`depends_on`, `blocks`, `relates_to`, `supports`, `duplicates`, `derived_from`, `conflicts_with`)
- `Event` - automatic immutable history records for every meaningful mutation
- Containment model - structural nesting of subtasks under tasks, subgoals under goals, tasks under goals
- Filtering and retrieval via `get_tasks()` and `get_goals()` with keyword arguments
- Four built-in views: `board()`, `tree()`, `queue()`, `summary()`
- `context()` method on goals and tasks for compact or full situational summaries
- Full round-trip JSON serialization via `save()`, `load()`, `to_dict()`, `from_dict()`
- Priority model: `urgent`, `high`, `medium`, `low`
- Notes - append-only, timestamped annotations on any goal or task
- Test suite covering modules, relationships, history, views, and serialization
- 7 tutorial walkthroughs in `tutorials/`
- Zero external dependencies - Python 3.10+ standard library only

---

<!-- Release links -->
[Unreleased]: https://github.com/jrolf/taskatlas/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/jrolf/taskatlas/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/jrolf/taskatlas/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/jrolf/taskatlas/compare/v0.0.2...v0.1.0
[0.0.2]: https://github.com/jrolf/taskatlas/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/jrolf/taskatlas/releases/tag/v0.0.1
