"""Tests for Atlas factory enforcement, actor provenance, cursors, diffs, and compaction."""

import threading

import pytest

import taskatlas as ta


class TestAtlasFactoryAndIsolation:
    def test_standalone_instantiation_rejected_with_guidance(self):
        with pytest.raises(TypeError, match="Cannot instantiate Dream directly"):
            ta.Dream({"title": "Unbound"})
        with pytest.raises(TypeError, match="Cannot instantiate Goal directly"):
            ta.Goal({"title": "Unbound"})
        with pytest.raises(TypeError, match="Cannot instantiate Task directly"):
            ta.Task({"title": "Unbound"})

    def test_ergonomic_creation_styles(self):
        a1 = ta.Atlas("Positional Name")
        a2 = ta.Atlas({"name": "Dict Name"})
        a3 = ta.Atlas(name="Kwarg Name")
        assert a1.name == "Positional Name"
        assert a2.name == "Dict Name"
        assert a3.name == "Kwarg Name"

        g1 = a1.add_goal("Goal Positional", priority="high")
        g2 = a1.add_goal({"title": "Goal Dict", "status": "active"})
        t1 = g2.add_task("Task Positional", stage="ready")
        assert g1.priority == "high"
        assert t1.stage == "ready"
        assert a1.get_entity(t1.id) is t1

    def test_custom_stages_removed_and_unknown_options_rejected(self):
        with pytest.raises(ValueError, match="Unknown Atlas option"):
            ta.Atlas("Bad", task_stages=["todo", "done"])

        atlas = ta.Atlas("Strict")
        with pytest.raises(ValueError, match="Unknown Task option"):
            atlas.add_task("Typo", priorty="high")

    def test_passing_instance_to_add_directs_to_attach(self):
        atlas = ta.Atlas("Add vs Attach")
        goal = atlas.add_goal("G")
        task = atlas.add_task("T")

        with pytest.raises(TypeError, match="attach_task"):
            goal.add_task(task)

    def test_cross_atlas_attachment_and_linking_rejected(self):
        a1 = ta.Atlas("One")
        a2 = ta.Atlas("Two")
        g1 = a1.add_goal("G1")
        t2 = a2.add_task("T2")

        with pytest.raises(ValueError, match="different Atlas"):
            g1.attach_task(t2)
        with pytest.raises(ValueError, match="different Atlas"):
            g1.link(t2, kind="relates_to")


class TestActorProvenance:
    def test_as_actor_context_stamps_events_and_notes(self):
        atlas = ta.Atlas("Provenance", actor="system:init")
        goal = atlas.add_goal("Core API")
        assert goal.history()[0].actor == "system:init"

        with atlas.as_actor("agent:planner"):
            task = goal.add_task("Draft endpoints", stage="ready")
            note = task.note("Using OpenAPI 3.1")
            assert note["actor"] == "agent:planner"
            assert task.history()[0].actor == "agent:planner"

            # Explicit call-site actor overrides active context
            task.move("active", reason="Picked up", actor="agent:builder")
            assert task.history()[0].actor == "agent:builder"

        # Context restores prior actor cleanly
        assert atlas.actor == "system:init"
        planner_events = atlas.get_events(actor="agent:planner")
        assert len(planner_events) >= 2

    def test_as_actor_is_isolated_across_threads(self):
        atlas = ta.Atlas("Threaded provenance", actor="system:init")
        task_a = atlas.add_task("Work A", stage="ready")
        task_b = atlas.add_task("Work B", stage="ready")
        entered = threading.Barrier(2)
        checked = threading.Barrier(2)
        errors = []

        def worker(task, actor_name):
            try:
                with atlas.as_actor(actor_name):
                    entered.wait()
                    if atlas.actor != actor_name:
                        errors.append(("atlas.actor", actor_name, atlas.actor))
                    checked.wait()
                    note = task.note(f"note from {actor_name}")
                    if note["actor"] != actor_name:
                        errors.append(("note", actor_name, note["actor"]))
                    if task.history()[0].actor != actor_name:
                        errors.append(("event", actor_name, task.history()[0].actor))
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(task_a, "agent:a")),
            threading.Thread(target=worker, args=(task_b, "agent:b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert atlas.actor == "system:init"
        assert task_a.notes[-1]["actor"] == "agent:a"
        assert task_b.notes[-1]["actor"] == "agent:b"


class TestTemporalCursorsAndDiffs:
    def test_cursor_and_events_since(self):
        atlas = ta.Atlas("Timeline")
        assert atlas.cursor is None

        g = atlas.add_goal("G", status="active")
        checkpoint = atlas.cursor
        assert checkpoint.startswith("ev-")

        t1 = g.add_task("T1", stage="ready")
        t1.move("active", reason="Started")

        delta = atlas.events_since(checkpoint)
        # Chronological (oldest first): task_created -> task_attached_to_goal -> task_stage_changed
        assert [e.event_type for e in delta] == [
            "task_created",
            "task_attached_to_goal",
            "task_stage_changed",
        ]

        with pytest.raises(KeyError, match="not found"):
            atlas.events_since("ev-deadbeef")

        # Timestamp cursor returns strictly newer events
        first_ts = atlas.events_since(None)[0].timestamp
        newer = atlas.events_since(first_ts)
        assert all(e.timestamp > first_ts for e in newer)

    def test_snapshot_diff_tracks_changes_and_unblocking(self):
        before = ta.Atlas("Snapshot")
        goal = before.add_goal("Launch", status="active")
        prereq = goal.add_task("Database migration", stage="active", priority="high")
        downstream = goal.add_task("Deploy service", stage="ready", priority="urgent")
        downstream.link(prereq, kind="depends_on")
        assert downstream.is_blocked is True

        after = before.copy()
        after_prereq = after.get_task(prereq.id)
        after_prereq.complete(
            "Migration applied cleanly",
            artifacts=["migrations/001.sql"],
        )
        added = after.get_goal(goal.id).add_task("Smoke test", stage="ready")
        added.note("Verify health endpoint")

        diff = before.diff(after)
        assert len(diff["tasks_added"]) == 1
        assert diff["tasks_added"][0]["id"] == added.id
        assert prereq.id in diff["task_changes"]
        assert diff["task_changes"][prereq.id]["stage"] == {
            "before": "active",
            "after": "done",
        }
        assert [u["id"] for u in diff["newly_unblocked_tasks"]] == [downstream.id]
        assert len(diff["notes_added"]) == 1
        assert diff["new_event_count"] >= 3

    def test_merge_fast_path_adopts_idle_parent_copy(self):
        atlas = ta.Atlas("Merge Fast")
        goal = atlas.add_goal("Launch", status="active")
        prereq = goal.add_task("Migrate", stage="ready")
        downstream = goal.add_task("Deploy", stage="ready")
        downstream.link(prereq, kind="depends_on")
        prereq.claim("agent:worker")

        child = atlas.copy()
        child.get_task(prereq.id).complete(
            "Migrated",
            artifacts=["migrations/001.sql"],
        )

        report = atlas.merge(child)
        assert report["mode"] == "fast"
        assert atlas.get_task(prereq.id).stage == "done"
        assert atlas.get_task(downstream.id).is_blocked is False
        assert atlas.get_task(prereq.id).result["artifacts"] == ["migrations/001.sql"]

    def test_merge_three_way_unions_notes_and_detects_conflicts(self):
        atlas = ta.Atlas("Merge Three Way")
        task = atlas.add_task("Shared work", stage="ready")
        base = atlas.copy()

        child = atlas.copy()
        child.get_task(task.id).complete("Child finished")
        child.get_task(task.id).note("Child note")

        atlas.get_task(task.id).note("Parent note")
        report = atlas.merge(child, base=base)
        assert report["mode"] == "three_way"
        merged = atlas.get_task(task.id)
        assert merged.stage == "done"
        note_texts = [note["text"] for note in merged.notes]
        assert "Parent note" in note_texts
        assert "Child note" in note_texts

        conflicted = ta.Atlas("Conflict")
        shared = conflicted.add_task("Race", stage="active")
        conflict_base = conflicted.copy()
        left = conflicted.copy()
        right = conflicted.copy()
        left.get_task(shared.id).complete("Left done")
        right.get_task(shared.id).cancel("Right canceled")
        conflicted.merge(left)
        with pytest.raises(ValueError, match="conflict"):
            conflicted.merge(right, base=conflict_base)
        assert conflicted.get_task(shared.id).stage == "done"

        parent = ta.Atlas("Needs Base")
        item = parent.add_task("Work", stage="ready")
        worker = parent.copy()
        parent.add_goal("Parent moved")
        worker.get_task(item.id).complete("Done")
        with pytest.raises(ValueError, match="base="):
            parent.merge(worker)

        claimed = ta.Atlas("Claim Conflict")
        raced = claimed.add_task("Pickup", stage="ready")
        claim_base = claimed.copy()
        left_claim = claimed.copy()
        right_claim = claimed.copy()
        left_claim.get_task(raced.id).claim("agent:left")
        right_claim.get_task(raced.id).claim("agent:right")
        claimed.merge(left_claim)
        with pytest.raises(ValueError, match="conflict"):
            claimed.merge(right_claim, base=claim_base)
        assert claimed.get_task(raced.id).owner == "agent:left"


class TestAtlasCompaction:
    def test_compact_archives_and_prunes_safely(self):
        atlas = ta.Atlas("Long Running")
        g_done = atlas.add_goal("Old Milestone", status="achieved")
        t_done = g_done.add_task("Old Task", stage="ready")
        t_done.complete("Finished months ago")

        g_active = atlas.add_goal("Current Milestone", status="active")
        t_prereq_done = g_active.add_task("Shared Prereq", stage="ready")
        t_prereq_done.complete("Done, but active task still links to it")
        t_open = g_active.add_task("Open Task", stage="ready")
        t_open.link(t_prereq_done, kind="depends_on")

        report = atlas.compact(
            archive_terminal_tasks=True,
            archive_terminal_goals=True,
            prune_archived=True,
            keep_recent_events=5,
            actor="system:compactor",
        )

        # Old Milestone and Old Task had no active dependents -> pruned into ledger
        assert t_done.id not in atlas._tasks
        assert g_done.id not in atlas._goals
        assert report["pruned_tasks"] == 1
        assert report["pruned_goals"] == 1

        # t_prereq_done is archived, NOT pruned while g_active or t_open remains active
        assert t_prereq_done.id in atlas._tasks
        assert atlas.get_task(t_prereq_done.id).archived is True
        # Active goal retains completion credit (1/2 = 0.5) after compaction!
        assert g_active.progress()["done_count"] == 1
        assert g_active.progress()["done_ratio"] == 0.5
        assert atlas.meta["_compaction_ledger"]["done_tasks"] == 1
        assert atlas.meta["_compaction_ledger"]["achieved_goals"] == 1
        assert len(atlas.get_events()) <= 5

    def test_cross_wired_add_task_and_explicit_id_validation(self):
        atlas = ta.Atlas("Cross Wire")
        g1 = atlas.add_goal("G1")
        g2 = atlas.add_goal("G2")
        parent = g1.add_task("Parent")
        child = parent.add_task("Subtask also attached to G2", goal_ids=[g2.id])

        assert child.id in parent.child_task_ids
        assert child.id in g2.task_ids
        assert atlas.copy().get_task(child.id).parent_task_id == parent.id

        with pytest.raises(ValueError, match="Expected prefix"):
            atlas.add_task("Bad ID", id="ev-12345678")
        assert len(atlas.get_tasks()) == 2


class TestClaimNext:
    def test_claim_next_takes_top_ready_leaf_and_returns_full_context(self):
        atlas = ta.Atlas("Worker Loop")
        goal = atlas.add_goal("Ship", status="active", priority="high")
        low = goal.add_task("Low work", stage="ready", priority="low")
        top = goal.add_task("Urgent work", stage="ready", priority="urgent")

        claimed = atlas.claim_next("agent:builder", reason="Starting top task")
        assert claimed is not None
        assert claimed["id"] == top.id
        assert claimed["title"] == "Urgent work"
        assert claimed["queue_entry"]["id"] == top.id
        assert claimed["context"]["id"] == top.id
        assert claimed["context"]["owner"] == "agent:builder"
        assert atlas.get_task(top.id).owner == "agent:builder"
        assert atlas.get_task(top.id).stage == "active"
        assert atlas.get_task(low.id).owner is None

    def test_claim_next_honors_goal_and_dream_scope(self):
        atlas = ta.Atlas("Scoped")
        dream_a = atlas.add_dream("Dream A", status="active")
        dream_b = atlas.add_dream("Dream B", status="active")
        goal_a = dream_a.add_goal("Goal A", status="active")
        goal_b = dream_b.add_goal("Goal B", status="active")
        task_a = goal_a.add_task("A work", stage="ready", priority="low")
        task_b = goal_b.add_task("B work", stage="ready", priority="urgent")

        scoped_goal = atlas.claim_next("agent:a", goal_id=goal_a.id)
        assert scoped_goal["id"] == task_a.id

        scoped_dream = atlas.claim_next("agent:b", dream_id=dream_b.id)
        assert scoped_dream["id"] == task_b.id

    def test_claim_next_returns_none_when_nothing_ready(self):
        atlas = ta.Atlas("Empty")
        held = atlas.add_task("Held work", stage="ready")
        held.hold("Waiting on credentials")
        assert atlas.claim_next("agent:builder") is None

    def test_claim_next_skips_tasks_claimed_by_another_worker(self):
        atlas = ta.Atlas("Peers")
        first = atlas.add_task("First", stage="ready", priority="urgent")
        second = atlas.add_task("Second", stage="ready", priority="low")
        first.claim("agent:other")

        claimed = atlas.claim_next("agent:builder")
        assert claimed["id"] == second.id
        assert first.owner == "agent:other"

    def test_claim_next_move_active_false_leaves_stage_unchanged(self):
        atlas = ta.Atlas("No Move")
        task = atlas.add_task("Stay ready", stage="ready")
        claimed = atlas.claim_next("agent:builder", move_active=False)
        assert claimed["id"] == task.id
        assert task.owner == "agent:builder"
        assert task.stage == "ready"

    def test_claim_next_requires_worker_identity(self):
        atlas = ta.Atlas("No Actor")
        atlas.add_task("Work", stage="ready")
        with pytest.raises(ValueError, match="claim_next"):
            atlas.claim_next()

    def test_claim_next_serializes_competing_workers(self):
        atlas = ta.Atlas("Locked Claims")
        task = atlas.add_task("Only one pickup", stage="ready")
        barrier = threading.Barrier(2)
        results = [None, None]

        def worker(index, name):
            barrier.wait()
            results[index] = atlas.claim_next(name)

        threads = [
            threading.Thread(target=worker, args=(0, "agent:one")),
            threading.Thread(target=worker, args=(1, "agent:two")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        claimed = [result for result in results if result is not None]
        idle = [result for result in results if result is None]
        assert len(claimed) == 1
        assert len(idle) == 1
        assert claimed[0]["id"] == task.id
        assert task.owner in ("agent:one", "agent:two")
        assert task.claimed_at is not None

    def test_concurrent_claim_yields_one_winner_and_one_error(self):
        atlas = ta.Atlas("Claim Race")
        task = atlas.add_task("Only one owner", stage="ready")
        barrier = threading.Barrier(2)
        winners = []
        errors = []

        def worker(name):
            barrier.wait()
            try:
                task.claim(name)
                winners.append(name)
            except ValueError as exc:
                errors.append(str(exc))

        threads = [
            threading.Thread(target=worker, args=("agent:one",)),
            threading.Thread(target=worker, args=("agent:two",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(winners) == 1
        assert len(errors) == 1
        assert "already claimed" in errors[0]
        assert task.owner == winners[0]


class TestAliases:
    def test_alias_resolves_in_getters_tools_and_round_trip(self, tmp_path):
        atlas = ta.Atlas("Aliases")
        dream = atlas.add_dream("Vision", alias="DREAM-1", status="active")
        goal = dream.add_goal("Ship", alias="G1", status="active")
        task = goal.add_task("Write parser", alias="T3", stage="ready")

        assert atlas.get_dream("DREAM-1") is dream
        assert atlas.get_goal("G1") is goal
        assert atlas.get_task("T3") is task
        assert atlas.get_entity("T3") is task
        assert atlas.get_task(task.id) is task
        assert atlas.get_tasks(id="T3") == [task]
        assert atlas.queue(goal_id="G1")[0]["id"] == task.id

        inspect = atlas.dispatch("atlas_inspect", {"entity_id": "T3"})
        assert inspect["ok"] is True
        assert inspect["result"]["id"] == task.id

        complete = atlas.dispatch(
            "atlas_complete_task",
            {"task_id": "T3", "summary": "Parser landed"},
        )
        assert complete["ok"] is True
        assert task.stage == "done"

        path = tmp_path / "atlas.json"
        atlas.save(path)
        restored = ta.Atlas.load(path)
        assert restored.get_task("T3").id == task.id
        assert restored.get_goal("G1").alias == "G1"

    def test_duplicate_and_colliding_aliases_are_rejected(self):
        atlas = ta.Atlas("Alias Guards")
        first = atlas.add_task("First", alias="T3")
        with pytest.raises(ValueError, match="already used"):
            atlas.add_task("Second", alias="T3")
        with pytest.raises(ValueError, match="canonical"):
            atlas.add_goal("Collides", alias=first.id)

        other = atlas.add_task("Other")
        other.set_alias("JOIN-2")
        assert atlas.get_task("JOIN-2") is other
        other.set_alias(None)
        with pytest.raises(KeyError):
            atlas.get_task("JOIN-2")
