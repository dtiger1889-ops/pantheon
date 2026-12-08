"""Queue pane: the row under the cursor is the row that gets worked; a confirm answers for the row it
asked about; a second press cannot start a second worker for the same task."""
from __future__ import annotations

import dataclasses
import threading

from pantheon.dispatch import launch as launch_mod
from pantheon.models import LaunchResult
from pantheon.tasks.base import TabSpec
from pantheon.widgets.modal import Confirm

from tests.test_queue_dispatch import StandIn, _app, _cfg, _dispatch_events, _pick, drives_the_screen


# ---------------------------------------------------------------- item 1: drawn order is the cursor order


@drives_the_screen
async def test_the_row_drawn_at_each_cursor_position_is_the_selected_row(tmp_path, monkeypatch):
    """A tab whose sort puts the second group's row first must not split the highlight from the
    row that `w` works."""
    app = _app(tmp_path, monkeypatch)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.pane
        pane.tabs = [TabSpec(
            name="Odd", key="1", filter=lambda r: True,
            sort_key=lambda r: tuple(-ord(c) for c in (r.project or "")) + (r.summary or "",),
            group_by=lambda r: r.project or "none", group_order=[])]
        pane.tab_index = 0
        pane.redraw()
        await pilot.pause()
        total = len(pane.rows_on_screen)
        assert total > 2
        drawn = [r for _heading, members in pane._list_blocks() for r in members]
        assert len(drawn) == total
        index_of_lines = [line.row_index for line in pane._list_lines() if line.kind == "row_first"]
        assert index_of_lines == list(range(total))
        for i in range(total):
            pane.cursor = i
            assert drawn[i] is pane.selected_row(), f"cursor {i}"


# ---------------------------------------------------------------- item 2: confirm answers for its own row


@drives_the_screen
async def test_the_confirm_answers_for_the_task_it_asked_about(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    claude = StandIn("claude")
    app = _app(tmp_path, monkeypatch, cfg=cfg, providers={"claude": claude})
    async with app.run_test(size=(120, 40)) as pilot:
        await _pick(pilot, "enclosures")
        asked = app.pane.selected_row()
        assert asked.agent is not True
        await pilot.press("w")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        # A refresh while the dialog is open puts a different task under the cursor.
        app.pane.rows_on_screen = [r for r in app.pane._all_rows() if r.id != asked.id]
        app.pane.cursor = 0
        assert app.pane.selected_row().id != asked.id
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(claude.calls) == 1
        events = _dispatch_events(cfg)
        assert [(e.get("extra") or e)["row_id"] for e in events] == [asked.id]


@drives_the_screen
async def test_a_confirmed_task_that_left_the_list_starts_nothing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    claude = StandIn("claude")
    app = _app(tmp_path, monkeypatch, cfg=cfg, providers={"claude": claude})
    async with app.run_test(size=(120, 40)) as pilot:
        await _pick(pilot, "enclosures")
        asked = app.pane.selected_row()
        await pilot.press("w")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        every = app.pane._all_rows
        monkeypatch.setattr(app.pane, "_all_rows", lambda: [r for r in every() if r.id != asked.id])
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert claude.calls == []
        assert "no longer in the list" in app.pane.message


# ---------------------------------------------------------------- item 3: one launch per task at a time


@drives_the_screen
async def test_a_second_press_while_the_first_is_starting_starts_nothing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    claude = StandIn("claude")
    app = _app(tmp_path, monkeypatch, cfg=cfg, providers={"claude": claude})
    gate = threading.Event()
    seen: list[str] = []

    def slow_dispatch(row, cfg_, provider, interactive=None, briefing_text=None):
        seen.append(row.id)
        gate.wait(10)
        return LaunchResult(ok=True, where="tmux", message="started it")

    monkeypatch.setattr(launch_mod, "dispatch", slow_dispatch)
    async with app.run_test(size=(120, 40)) as pilot:
        await _pick(pilot, "newcomer")
        await pilot.press("w")
        await pilot.pause()
        await pilot.press("w")
        await pilot.pause()
        assert "already starting" in app.pane.message
        gate.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(seen) == 1
        # Once finished the task may be started again (the guard, not the in-flight set, decides).
        assert app.pane._starting == set()


@drives_the_screen
async def test_a_launch_in_flight_counts_toward_the_max_agents_limit(tmp_path, monkeypatch):
    """Two quick presses on different tasks: the first agent is not yet counted as running, but
    the second press must still be refused; once the first launch ends its slot is free."""
    cfg = dataclasses.replace(_cfg(tmp_path), max_agents=1)
    claude = StandIn("claude")
    app = _app(tmp_path, monkeypatch, cfg=cfg, providers={"claude": claude})
    gate = threading.Event()
    seen: list[str] = []

    def slow_dispatch(row, cfg_, provider, interactive=None, briefing_text=None):
        seen.append(row.id)
        gate.wait(10)
        return LaunchResult(ok=True, where="tmux", message="started it")

    monkeypatch.setattr(launch_mod, "dispatch", slow_dispatch)
    async with app.run_test(size=(120, 40)) as pilot:
        await _pick(pilot, "newcomer")
        await pilot.press("w")
        await pilot.pause()
        await _pick(pilot, "enclosures")
        await pilot.press("w")
        await pilot.pause()
        assert "limit 1" in app.pane.message
        assert not isinstance(app.screen, Confirm)
        gate.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(seen) == 1
        assert app.pane._starting == set()
