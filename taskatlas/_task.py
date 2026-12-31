"""Task - an executable unit of work with stages, claims, holds, and receipts."""

import copy
from datetime import datetime, timedelta, timezone

from taskatlas._base import (
    _FACTORY_TOKEN,
    _CausalWorkItem,
    _check_unknown_keys,
    _entity_stub,
    _now,
    _parse_options,
    synchronize_entity_methods,
)
from taskatlas._types import TASK_STAGES, TERMINAL_TASK_STAGES


def _normalize_optional_text(value, field_name):
    """Return a stripped non-empty string, or None when the field is unused."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string or None")
    return value.strip()


def _normalize_allowed_paths(raw_paths):
    """Validate and deduplicate optional worker path leases."""
    if raw_paths is None:
        return []
    if isinstance(raw_paths, str) or not isinstance(raw_paths, (list, tuple)):
        raise TypeError("allowed_paths must be a list or tuple of non-empty strings")
    cleaned = []
    for item in raw_paths:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("Each allowed path must be a non-empty string")
        path = item.strip()
        if path not in cleaned:
            cleaned.append(path)
    return cleaned


def _parse_utc(stamp):
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _lease_deadline(lease_seconds):
    """Return an ISO expiry timestamp *lease_seconds* from now."""
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)):
        raise TypeError("lease_seconds must be a positive number")
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be a positive number")
    deadline = datetime.now(timezone.utc) + timedelta(seconds=float(lease_seconds))
    return deadline.isoformat()


def _validate_receipt(raw_result):
    """Validate and deep-copy a serialized completion/cancellation receipt."""
    if raw_result is None:
        return None
    if not isinstance(raw_result, dict):
        raise TypeError("result receipt must be a dict or None")
    copied = copy.deepcopy(raw_result)
    copied.setdefault("status", "done")
    copied.setdefault("summary", "")
    copied.setdefault("artifacts", [])
    copied.setdefault("data", {})
    return copied


class Task(_CausalWorkItem):
    """An actionable work unit that moves through stages and produces receipts.

    Tasks support hierarchical subtask decomposition, attachment to one or more
    Goals, causal ``depends_on`` links, non-destructive external holds
    (``hold()`` / ``unhold()``), multi-worker ownership claims (``claim()`` /
    ``release()``), and structured completion receipts (``complete()`` /
    ``cancel()``) that propagate automatically into downstream task context.
    """

    _entity_type = "task"
    _id_prefix = "t"
    _ALLOWED_KEYS = _CausalWorkItem._BASE_KEYS | frozenset({
        "stage",
        "parent_task_id",
        "goal_ids",
        "owner",
        "hold_reason",
        "result",
        "role",
        "allowed_paths",
        "verify",
        "claimed_at",
        "claim_expires_at",
    })

    def __init__(self, atlas=None, opts=None, *, _token=None, **kwargs):
        if _token is not _FACTORY_TOKEN or atlas is None:
            super().__init__(atlas, opts, _token=_token, **kwargs)
        opts = opts or {}
        _check_unknown_keys(opts, self._ALLOWED_KEYS, "Task")
        stage = opts.get("stage", "inbox")
        if stage not in TASK_STAGES:
            raise ValueError(
                f"Invalid task stage {stage!r}. Must be one of {list(TASK_STAGES)}"
            )
        owner = opts.get("owner")
        if owner is not None and (not isinstance(owner, str) or not owner.strip()):
            raise ValueError("owner must be a non-empty string or None")

        result = _validate_receipt(opts.get("result"))
        raw_goal_ids = opts.get("goal_ids") or []
        if isinstance(raw_goal_ids, str) or not isinstance(
            raw_goal_ids, (list, tuple, set)
        ):
            raise TypeError("goal_ids must be a list, tuple, or set of Goal IDs")
        deduped_goal_ids = []
        for gid in raw_goal_ids:
            if gid not in deduped_goal_ids:
                deduped_goal_ids.append(gid)

        super().__init__(atlas, opts, _token=_token)
        self._stage = stage
        self._parent_task_id = opts.get("parent_task_id")
        self._child_task_ids = []
        self._goal_ids = deduped_goal_ids
        self._owner = owner
        # claimed_at records when the current owner took the task. Optional
        # leases stamp claim_expires_at; expiry is evaluated lazily.
        self._claimed_at = None
        self._claim_expires_at = None
        self._role = _normalize_optional_text(opts.get("role"), "role")
        self._allowed_paths = _normalize_allowed_paths(opts.get("allowed_paths"))
        self._verify = _normalize_optional_text(opts.get("verify"), "verify")
        self._result = result

        if stage in TERMINAL_TASK_STAGES and self._result is None:
            self._result = {
                "status": stage,
                "summary": "",
                "artifacts": [],
                "data": {},
                "completed_at": self._updated_at,
            }

    def _is_satisfied(self):
        return self._stage == "done"

    def _is_terminal(self):
        return self._stage in TERMINAL_TASK_STAGES

    # ------------------------------------------------------------------
    # Stage transitions and completion/cancellation receipts
    # ------------------------------------------------------------------

    @property
    def stage(self):
        return self._stage

    @stage.setter
    def stage(self, value):
        raise AttributeError(
            "Cannot assign to 'stage' directly; "
            "use move(stage, reason=...), complete(...), or cancel(...)"
        )

    @property
    def result(self):
        """Return a copy of the completion/cancellation receipt dict, or None."""
        if self._result is None:
            return None
        return copy.deepcopy(self._result)

    @result.setter
    def result(self, value):
        raise AttributeError(
            "Cannot assign to 'result' directly; use complete(...) or cancel(...)"
        )

    def move(self, stage, reason=None, *, actor=None):
        """Move this Task to a workflow stage and emit ``task_stage_changed``."""
        if stage not in TASK_STAGES:
            raise ValueError(
                f"Invalid task stage {stage!r}. Must be one of {list(TASK_STAGES)}"
            )
        if self._stage == stage:
            return

        old = self._stage
        self._stage = stage
        resolved_actor = self._resolve_actor(actor)
        now = _now()

        if stage in TERMINAL_TASK_STAGES:
            self._hold_reason = None
            self._clear_claim()
            self._result = {
                "status": stage,
                "summary": reason or "",
                "artifacts": [],
                "data": {},
                "completed_at": now,
            }
            if resolved_actor is not None:
                self._result["actor"] = resolved_actor
        elif old in TERMINAL_TASK_STAGES:
            # Reopening a terminal task clears its prior terminal receipt
            self._result = None

        self._updated_at = now
        self._emit(
            "task_stage_changed",
            reason=reason,
            actor=resolved_actor,
            old_stage=old,
            new_stage=stage,
        )

    def complete(
        self,
        summary="",
        *,
        artifacts=None,
        data=None,
        verification_level=None,
        reason=None,
        archive=False,
        actor=None,
    ):
        """Complete this Task (`stage='done'`) and record a structured receipt.

        Downstream tasks that depend on this task automatically receive this
        receipt inside ``satisfied_dependencies`` when calling ``context()``.
        """
        if not isinstance(summary, str):
            raise TypeError("complete() summary must be a string")
        if artifacts is not None:
            if isinstance(artifacts, str) or not isinstance(artifacts, (list, tuple)):
                raise TypeError("artifacts must be a list or tuple of strings")
            for item in artifacts:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("Each artifact path/URI must be a non-empty string")
        if data is not None and not isinstance(data, dict):
            raise TypeError("complete() data must be a dict or None")
        recorded_level = _normalize_optional_text(
            verification_level,
            "verification_level",
        )

        resolved_actor = self._resolve_actor(actor)
        now = _now()
        receipt = {
            "status": "done",
            "summary": summary,
            "artifacts": list(artifacts) if artifacts else [],
            "data": copy.deepcopy(data) if data else {},
            "completed_at": now,
        }
        if recorded_level is not None:
            receipt["verification_level"] = recorded_level
        if resolved_actor is not None:
            receipt["actor"] = resolved_actor

        old = self._stage
        self._stage = "done"
        self._hold_reason = None
        self._clear_claim()
        self._result = receipt
        self._updated_at = now

        effective_reason = reason or summary or "Completed"
        self._emit(
            "task_stage_changed",
            reason=effective_reason,
            actor=resolved_actor,
            old_stage=old,
            new_stage="done",
            receipt=copy.deepcopy(receipt),
        )
        if archive:
            self.archive(reason=effective_reason, actor=resolved_actor)
        return copy.deepcopy(receipt)

    def cancel(
        self,
        reason=None,
        *,
        superseded_by=None,
        archive=False,
        actor=None,
    ):
        """Cancel this Task (`stage='canceled'`) without counting it as completed.

        Canceled tasks are excluded from active ``Goal.progress()`` denominators
        so dropping obsolete work never stalls goal completion percentages.
        """
        if superseded_by is not None:
            if hasattr(superseded_by, "id"):
                superseded_by = superseded_by.id
            if not isinstance(superseded_by, str) or not superseded_by.strip():
                raise ValueError("superseded_by must be a task ID or Task instance")

        resolved_actor = self._resolve_actor(actor)
        now = _now()
        effective_reason = reason or "Canceled"
        receipt = {
            "status": "canceled",
            "summary": effective_reason,
            "artifacts": [],
            "data": {},
            "completed_at": now,
        }
        if superseded_by is not None:
            receipt["superseded_by"] = superseded_by
        if resolved_actor is not None:
            receipt["actor"] = resolved_actor

        old = self._stage
        self._stage = "canceled"
        self._hold_reason = None
        self._clear_claim()
        self._result = receipt
        self._updated_at = now

        self._emit(
            "task_stage_changed",
            reason=effective_reason,
            actor=resolved_actor,
            old_stage=old,
            new_stage="canceled",
            receipt=copy.deepcopy(receipt),
        )
        if archive:
            self.archive(reason=effective_reason, actor=resolved_actor)
        return copy.deepcopy(receipt)

    # ------------------------------------------------------------------
    # Worker ownership claims (multi-agent coordination)
    # ------------------------------------------------------------------

    @property
    def owner(self):
        return self._owner

    @owner.setter
    def owner(self, value):
        raise AttributeError(
            "Cannot assign to 'owner' directly; use claim(owner) or release()"
        )

    @property
    def claimed_at(self):
        """UTC timestamp of the current claim, or None when the task is unclaimed."""
        return self._claimed_at

    @claimed_at.setter
    def claimed_at(self, value):
        raise AttributeError(
            "Cannot assign to 'claimed_at' directly; use claim() or release()"
        )

    @property
    def claim_expires_at(self):
        """UTC lease expiry for the current claim, or None for a permanent claim."""
        return self._claim_expires_at

    @claim_expires_at.setter
    def claim_expires_at(self, value):
        raise AttributeError(
            "Cannot assign to 'claim_expires_at' directly; use claim() or heartbeat()"
        )

    @property
    def role(self):
        """Optional worker role that should execute this Task."""
        return self._role

    @role.setter
    def role(self, value):
        raise AttributeError("Cannot assign to 'role' directly; use set_role(role)")

    @property
    def allowed_paths(self):
        """Optional path lease the worker may touch, as an immutable tuple."""
        return tuple(self._allowed_paths)

    @allowed_paths.setter
    def allowed_paths(self, value):
        raise AttributeError(
            "Cannot assign to 'allowed_paths' directly; use set_allowed_paths(...)"
        )

    @property
    def verify(self):
        """Optional verification recipe requested before the work runs."""
        return self._verify

    @verify.setter
    def verify(self, value):
        raise AttributeError("Cannot assign to 'verify' directly; use set_verify(verify)")

    def set_role(self, role, *, actor=None):
        """Set or clear the optional worker role for this Task."""
        normalized = _normalize_optional_text(role, "role")
        if normalized == self._role:
            return
        previous = self._role
        self._role = normalized
        self._touch()
        self._emit("role_changed", actor=actor, old=previous, new=normalized)

    def set_allowed_paths(self, allowed_paths, *, actor=None):
        """Replace the optional path lease for this Task."""
        normalized = _normalize_allowed_paths(allowed_paths)
        if normalized == self._allowed_paths:
            return
        previous = list(self._allowed_paths)
        self._allowed_paths = normalized
        self._touch()
        self._emit(
            "allowed_paths_changed",
            actor=actor,
            old=previous,
            new=list(normalized),
        )

    def set_verify(self, verify, *, actor=None):
        """Set or clear the requested verification recipe."""
        normalized = _normalize_optional_text(verify, "verify")
        if normalized == self._verify:
            return
        previous = self._verify
        self._verify = normalized
        self._touch()
        self._emit("verify_changed", actor=actor, old=previous, new=normalized)

    def claim_is_expired(self):
        """Return True when a leased claim has passed ``claim_expires_at``.

        Permanent claims never expire. Expiry is evaluated lazily; TaskAtlas
        does not run a background reaper.
        """
        if self._owner is None or self._claim_expires_at is None:
            return False
        return datetime.now(timezone.utc) >= _parse_utc(self._claim_expires_at)

    def _clear_claim(self):
        """Drop owner, claimed_at, and lease together so terminal paths stay aligned."""
        self._owner = None
        self._claimed_at = None
        self._claim_expires_at = None

    def claim(
        self,
        owner=None,
        *,
        move_active=False,
        lease_seconds=None,
        reason=None,
        actor=None,
    ):
        """Claim exclusive worker ownership of this Task.

        Raises ``ValueError`` if the Task is terminal or already claimed by a
        different owner whose lease is still live. An expired lease is treated
        as unclaimed, so another worker can recover the task. Permanent claims
        remain the default when ``lease_seconds`` is omitted.
        """
        if self._is_terminal():
            raise ValueError(f"Cannot claim terminal task {self._id!r}")

        resolved_actor = self._resolve_actor(actor)
        claimer = owner if owner is not None else resolved_actor
        if not isinstance(claimer, str) or not claimer.strip():
            raise ValueError("claim() requires a non-empty owner or active actor")

        recovered_from = None
        if self._owner is not None and self._owner != claimer:
            if self.claim_is_expired():
                recovered_from = self._owner
            else:
                raise ValueError(
                    f"Task {self._id!r} is already claimed by {self._owner!r}; "
                    f"release it before claiming for {claimer!r}"
                )

        expires_at = None
        if lease_seconds is not None:
            expires_at = _lease_deadline(lease_seconds)

        if self._owner != claimer or recovered_from is not None:
            previous_owner = self._owner
            self._owner = claimer
            self._claimed_at = _now()
            self._claim_expires_at = expires_at
            self._touch()
            event_type = "task_claim_recovered" if recovered_from else "task_claimed"
            self._emit(
                event_type,
                reason=reason,
                actor=resolved_actor or claimer,
                owner=claimer,
                claimed_at=self._claimed_at,
                claim_expires_at=self._claim_expires_at,
                previous_owner=previous_owner,
            )
        else:
            changed = False
            if self._claimed_at is None:
                # Legacy claimed tasks may have an owner and no timestamp.
                self._claimed_at = _now()
                changed = True
            if lease_seconds is not None:
                self._claim_expires_at = expires_at
                changed = True
            if changed:
                self._touch()

        if move_active and self._stage in ("inbox", "ready"):
            self.move(
                "active",
                reason=reason or f"Claimed by {claimer}",
                actor=resolved_actor or claimer,
            )

    def heartbeat(self, lease_seconds, *, actor=None):
        """Extend a live leased claim without releasing ownership.

        The caller must be the current owner, either explicitly through
        ``as_actor()`` or by matching ``atlas.actor``. Permanent claims cannot
        be heartbeated; reclaim with ``lease_seconds`` instead.
        """
        if self._owner is None:
            raise ValueError(f"Cannot heartbeat unclaimed task {self._id!r}")
        if self.claim_is_expired():
            raise ValueError(
                f"Cannot heartbeat expired claim on {self._id!r}; reclaim the task"
            )
        resolved_actor = self._resolve_actor(actor)
        if resolved_actor is not None and resolved_actor != self._owner:
            raise ValueError(
                f"Only the current owner {self._owner!r} can heartbeat {self._id!r}"
            )
        self._claim_expires_at = _lease_deadline(lease_seconds)
        self._touch()
        self._emit(
            "task_claim_heartbeat",
            actor=resolved_actor or self._owner,
            owner=self._owner,
            claim_expires_at=self._claim_expires_at,
        )
        return self._claim_expires_at

    def release(self, *, reason=None, actor=None):
        """Release worker ownership on this Task so other workers can pick it up."""
        if self._owner is None:
            return
        previous = self._owner
        self._clear_claim()
        self._touch()
        self._emit(
            "task_released",
            reason=reason,
            actor=actor,
            previous_owner=previous,
        )

    # ------------------------------------------------------------------
    # Containment hierarchy (Task -> Subtask) & transitive lineage
    # ------------------------------------------------------------------

    @property
    def parent_task_id(self):
        return self._parent_task_id

    @property
    def child_task_ids(self):
        return tuple(self._child_task_ids)

    @property
    def goal_ids(self):
        """Direct Goal IDs this Task was explicitly attached to."""
        return tuple(self._goal_ids)

    @property
    def effective_goal_ids(self):
        """Goal IDs governing this Task directly, via parent Tasks, or ancestor Goals."""
        direct_and_task_ancestors = []
        seen_goals = set()
        for t in [self] + self.ancestor_tasks():
            for gid in t._goal_ids:
                if gid not in seen_goals and gid in self._atlas._goals:
                    seen_goals.add(gid)
                    direct_and_task_ancestors.append(gid)
                    goal = self._atlas._goals[gid]
                    for anc_goal in goal.ancestor_goals():
                        if anc_goal.id not in seen_goals:
                            seen_goals.add(anc_goal.id)
                            direct_and_task_ancestors.append(anc_goal.id)
        return tuple(direct_and_task_ancestors)

    @property
    def effective_dream_ids(self):
        """Dream IDs governing this Task through its effective Goals."""
        dreams = []
        seen = set()
        for gid in self.effective_goal_ids:
            goal = self._atlas._goals.get(gid)
            if goal is None:
                continue
            did = goal.effective_dream_id
            if did is not None and did not in seen and did in self._atlas._dreams:
                seen.add(did)
                dreams.append(did)
        return tuple(dreams)

    @property
    def effective_dream_id(self):
        """Primary Dream ID governing this Task, or None when unattached to Dreams."""
        dids = self.effective_dream_ids
        return dids[0] if dids else None

    def ancestor_tasks(self):
        """Return ancestor Tasks from immediate parent up to the root Task."""
        ancestors = []
        seen = {self._id}
        pid = self._parent_task_id
        while pid is not None and pid not in seen:
            seen.add(pid)
            parent = self._atlas._tasks.get(pid)
            if parent is None:
                break
            ancestors.append(parent)
            pid = parent._parent_task_id
        return ancestors

    def descendant_tasks(self, *, include_archived=False):
        """Return all transitive subtasks beneath this Task in pre-order."""
        descendants = []
        seen = {self._id}

        def _walk(task):
            for cid in task._child_task_ids:
                if cid in seen:
                    continue
                seen.add(cid)
                child = self._atlas._tasks.get(cid)
                if child is None:
                    continue
                if include_archived or not child.archived:
                    descendants.append(child)
                _walk(child)

        _walk(self)
        return descendants

    def add_task(self, title_or_payload=None, **kwargs):
        """Create a new subtask nested under this Task."""
        opts = _parse_options(title_or_payload, "title", kwargs, "task")
        if opts.get("parent_task_id") is not None and opts["parent_task_id"] != self._id:
            raise ValueError(
                f"Conflicting parent_task_id {opts['parent_task_id']!r} passed to "
                f"Task({self._id!r}).add_task(...)"
            )
        opts["parent_task_id"] = self._id
        return self._atlas.add_task(opts)

    def attach_task(self, task_or_id, *, reason=None, actor=None):
        """Nest an existing unparented Task as a subtask under this Task."""
        child = self._atlas._resolve_task(task_or_id)
        self._require_same_atlas(child)

        if child.id == self._id:
            raise ValueError("A task cannot be its own subtask")
        if child._parent_task_id == self._id:
            return
        if child._parent_task_id is not None:
            raise ValueError(
                f"Task {child.id!r} already has parent {child._parent_task_id!r}; "
                f"detach it first"
            )
        for anc in self.ancestor_tasks():
            if anc.id == child.id:
                raise ValueError(
                    f"Cyclic task containment detected: {child.id!r} is an ancestor "
                    f"of {self._id!r}"
                )

        child._parent_task_id = self._id
        if child.id not in self._child_task_ids:
            self._child_task_ids.append(child.id)
        child._touch()
        self._touch()
        self._emit("subtask_added", reason=reason, actor=actor, child_id=child.id)

    def detach_task(self, task_or_id, *, reason=None, actor=None):
        """Detach a direct subtask from this Task without deleting it."""
        child = self._atlas._resolve_task(task_or_id)
        cid = child.id

        if cid not in self._child_task_ids:
            return

        self._child_task_ids.remove(cid)
        if child is not None and child._parent_task_id == self._id:
            child._parent_task_id = None
            child._touch()

        self._touch()
        self._emit("subtask_detached", reason=reason, actor=actor, child_id=cid)

    def get_tasks(self, *, recursive=False, include_archived=False):
        """Return child subtasks (direct only by default, or recursive)."""
        if recursive:
            return self.descendant_tasks(include_archived=include_archived)
        children = [
            self._atlas._tasks[cid]
            for cid in self._child_task_ids
            if cid in self._atlas._tasks
        ]
        if include_archived:
            return children
        return [c for c in children if not c.archived]

    # ------------------------------------------------------------------
    # Hydrated context (with upstream receipts & dream breadcrumb) and brief
    # ------------------------------------------------------------------

    def context(self, mode="compact"):
        """Return a hydrated situational summary for this Task."""
        if mode not in ("compact", "full"):
            raise ValueError(
                f"Invalid context mode {mode!r}. Must be 'compact' or 'full'"
            )

        ctx = {
            "id": self._id,
            "title": self._title,
            "stage": self._stage,
            "priority": self._priority,
            "is_blocked": self.is_blocked,
            "tags": list(self._tags),
        }
        if self._archived:
            ctx["archived"] = True
        live_owner = None if self.claim_is_expired() else self._owner
        if live_owner is not None:
            ctx["owner"] = live_owner
            if self._claimed_at is not None:
                ctx["claimed_at"] = self._claimed_at
            if self._claim_expires_at is not None:
                ctx["claim_expires_at"] = self._claim_expires_at
        if self.is_held:
            ctx["hold_reason"] = self._hold_reason
        if self._role is not None:
            ctx["role"] = self._role
        if self._allowed_paths:
            ctx["allowed_paths"] = list(self._allowed_paths)
        if self._verify is not None:
            ctx["verify"] = self._verify

        parent_obj = (
            self._atlas._tasks.get(self._parent_task_id)
            if self._parent_task_id
            else None
        )
        parent_stub = _entity_stub(parent_obj) if parent_obj is not None else None

        eff_goals = [
            self._atlas._goals[gid]
            for gid in self.effective_goal_ids
            if gid in self._atlas._goals
        ]
        goal_stubs = [
            {"id": g.id, "title": g.title, "status": g.status, "priority": g.priority}
            for g in eff_goals
        ]

        dream_id = self.effective_dream_id
        dream_obj = self._atlas._dreams.get(dream_id) if dream_id else None
        dream_stub = (
            {
                "id": dream_obj.id,
                "title": dream_obj.title,
                "status": dream_obj.status,
            }
            if dream_obj is not None
            else None
        )

        unsatisfied = self.blockers()

        if mode == "compact":
            if unsatisfied:
                ctx["blocker_ids"] = [b.id for b in unsatisfied]
            if parent_stub is not None:
                ctx["parent"] = parent_stub
            if self._child_task_ids:
                ctx["subtask_count"] = len(self._child_task_ids)
            if goal_stubs:
                ctx["goals"] = [
                    {"id": g["id"], "title": g["title"], "status": g["status"]}
                    for g in goal_stubs
                ]
            if dream_stub is not None:
                ctx["dream"] = dream_stub
            if self._result and self._result.get("summary"):
                ctx["result_summary"] = self._result["summary"]
            if self._notes:
                ctx["latest_note"] = self._notes[-1]["text"]
            return ctx

        satisfied_deps = []
        for dep in self.dependencies(unsatisfied_only=False):
            if dep._is_satisfied():
                entry = _entity_stub(dep)
                if dep._entity_type == "task" and dep.result is not None:
                    entry["result"] = dep.result
                elif dep._entity_type == "goal" and dep.outcome:
                    entry["outcome"] = dep.outcome
                satisfied_deps.append(entry)

        ctx.update({
            "summary": self._summary,
            "archived": self._archived,
            "owner": live_owner,
            "claimed_at": self._claimed_at if live_owner is not None else None,
            "hold_reason": self._hold_reason,
            "result": self.result,
            "parent": parent_stub,
            "subtasks": [
                _entity_stub(st)
                for st in self.get_tasks(recursive=False, include_archived=False)
            ],
            "goals": goal_stubs,
            "dream": dream_stub,
            "unsatisfied_blockers": [_entity_stub(b) for b in unsatisfied],
            "satisfied_dependencies": satisfied_deps,
            "unlocks": [
                _entity_stub(d) for d in self.dependents(unsatisfied_only=True)
            ],
            "related": self._related_stubs(),
            "notes": copy.deepcopy(self._notes[-5:]),
            "recent_events": [e.to_dict() for e in self.history(limit=10)],
        })
        return ctx

    def brief(self, *, max_chars=None):
        """Render a token-tight Markdown briefing for this Task.

        ``max_chars`` optionally caps the rendered size. The default remains
        unlimited so existing callers keep the full briefing.
        """
        from taskatlas._views import render_task_brief

        return render_task_brief(self, max_chars=max_chars)

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    def to_dict(self):
        data = self._base_to_dict()
        data.update({
            "stage": self._stage,
            "parent_task_id": self._parent_task_id,
            "child_task_ids": list(self._child_task_ids),
            "goal_ids": list(self._goal_ids),
            "owner": self._owner,
            "claimed_at": self._claimed_at,
            "claim_expires_at": self._claim_expires_at,
            "hold_reason": self._hold_reason,
            "role": self._role,
            "allowed_paths": list(self._allowed_paths),
            "verify": self._verify,
            "result": copy.deepcopy(self._result),
        })
        return data

    @classmethod
    def _from_dict(cls, atlas, data):
        task = cls(
            atlas,
            {
                "id": data["id"],
                "alias": data.get("alias"),
                "title": data.get("title") or "Untitled Task",
                "summary": data.get("summary", ""),
                "stage": data.get("stage", "inbox"),
                "priority": data.get("priority", "medium"),
                "tags": data.get("tags", []),
                "meta": data.get("meta", {}),
                "archived": data.get("archived", False),
                "created_at": data.get("created_at"),
                "updated_at": data.get("updated_at"),
                "parent_task_id": data.get("parent_task_id"),
                "goal_ids": data.get("goal_ids", []),
                "owner": data.get("owner"),
                "hold_reason": data.get("hold_reason"),
                "result": data.get("result"),
                "role": data.get("role"),
                "allowed_paths": data.get("allowed_paths"),
                "verify": data.get("verify"),
            },
            _token=_FACTORY_TOKEN,
        )
        task._child_task_ids = list(data.get("child_task_ids", []))
        claimed_at = data.get("claimed_at")
        if claimed_at is not None and not isinstance(claimed_at, str):
            raise TypeError("claimed_at must be a string or None")
        claim_expires_at = data.get("claim_expires_at")
        if claim_expires_at is not None and not isinstance(claim_expires_at, str):
            raise TypeError("claim_expires_at must be a string or None")
        # An unowned task cannot carry a claim timestamp or lease.
        if task._owner is None:
            task._claimed_at = None
            task._claim_expires_at = None
        else:
            task._claimed_at = claimed_at
            task._claim_expires_at = claim_expires_at
        task._base_load(data)
        return task


synchronize_entity_methods(Task)
