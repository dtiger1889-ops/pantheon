"""`[models]` in pantheon.toml: no route starts a retired Opus, an older one starts only when asked
for, a resume names its model, and a newer release is announced, never moved to by itself."""
from __future__ import annotations

import json

import pytest

from pantheon import config as config_mod
from pantheon import current_model as cm
from pantheon import model_picker, tmuxctl
from pantheon import transcripts as transcripts_mod
from pantheon.dispatch import delegate
from pantheon.dispatch import projects as projects_mod
from pantheon.governor import runner as runner_mod
from pantheon.providers.claude import ClaudeProvider

FOLDER = "C:/p/garden_notes"
KNOWN = ("claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6")


RETIRED = ("claude-opus-5-5", "claude-opus-5")


def make_cfg(tmp_path, opus="claude-opus-5-6", known=KNOWN, retired=RETIRED, **kw):
    home = tmp_path / ".claude"
    home.mkdir(exist_ok=True)
    (tmp_path / ".claude.json").write_text(
        json.dumps({"additionalModelCostsCache": {i: {} for i in known}}), encoding="utf-8")
    return config_mod.Config(claude_home=str(home), state_dir=str(tmp_path / "state"),
                             models={"opus": opus, "retired": list(retired)}, **kw)


def ran_on(cfg, session_id, model):
    path = transcripts_mod.transcript_path(session_id, FOLDER, cfg.claude_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "assistant", "message": {
        "role": "assistant", "model": model, "content": [{"type": "text", "text": "ok"}]}}) + "\n",
        encoding="utf-8")


@pytest.fixture
def typed(monkeypatch):
    lines = []
    monkeypatch.setattr(tmuxctl, "new_window", lambda *a, **kw: 9)
    monkeypatch.setattr(tmuxctl, "send_text", lambda t, text, **kw: lines.append(text) or True)
    monkeypatch.setattr(tmuxctl, "wait_for_command", lambda *a, **kw: True)
    monkeypatch.setattr(tmuxctl, "capture", lambda *a, **kw: "> ")
    monkeypatch.setattr(tmuxctl, "pane_id", lambda *a, **kw: "%9")
    return lines


def launched(cfg, typed, options):
    ClaudeProvider(cfg, sleep=lambda s: None).launch(FOLDER, "", True, options=options)
    return next(line for line in typed if line.startswith(cfg.tools.claude))


@pytest.mark.parametrize("asked", [
    None, "", "default", "opus", "opusplan", "claude-opus-5-5", "claude-opus-5-5-20261101",
    "claude-opus-5", "claude-opus-5-20260101", "OPUS", "opus 5.5; ls"])
def test_a_retired_or_unnamed_opus_starts_the_current_one(tmp_path, typed, asked):
    cfg = make_cfg(tmp_path, new_session={"model": "default"})
    assert " --model claude-opus-5-6 " in launched(cfg, typed, {"start_model": asked})


@pytest.mark.parametrize("asked", ["claude-opus-4-8", "claude-opus-4-6"])
def test_an_older_one_not_retired_starts_when_picked_and_stays_on_reopen(tmp_path, typed, asked):
    cfg = make_cfg(tmp_path)
    assert f" --model {asked} " in launched(cfg, typed, {"start_model": asked})
    ran_on(cfg, "s-hand", asked)
    assert cm.launch_model("", "s-hand", FOLDER, cfg) == asked


def test_the_long_context_variant_is_kept(tmp_path):
    cfg = make_cfg(tmp_path)
    assert cm.start_model("claude-opus-5-5[1m]", cfg) == "claude-opus-5-6[1m]"
    assert cm.start_model("", cfg) == "claude-opus-5-6[1m]"          # [new_session]'s own default


def test_a_resume_names_a_model_and_leaves_a_retired_one(tmp_path, typed):
    cfg = make_cfg(tmp_path)
    ran_on(cfg, "s-old", "claude-opus-5-5")
    line = launched(cfg, typed, {"resume": "s-old"})
    assert "--resume s-old --model 'claude-opus-5-6[1m]'" in line
    typed.clear()
    assert "--continue --model 'claude-opus-5-6[1m]'" in launched(cfg, typed, {"resume": True})


def test_a_resume_keeps_the_model_its_conversation_ran_on(tmp_path):
    cfg = make_cfg(tmp_path)
    ran_on(cfg, "s-sonnet", "claude-sonnet-5-5")
    ran_on(cfg, "s-now", "claude-opus-5-6")
    assert cm.launch_model("", "s-sonnet", FOLDER, cfg) == "claude-sonnet-5-5"
    assert cm.launch_model("", "s-now", FOLDER, cfg) == "claude-opus-5-6[1m]"
    assert cm.launch_model("", "s-missing", FOLDER, cfg) == "claude-opus-5-6[1m]"


def test_a_new_release_is_announced_and_pickable_but_nothing_moves_to_it(tmp_path):
    cfg = make_cfg(tmp_path, known=KNOWN + ("claude-opus-5-7",))
    assert cm.start_model("opus", cfg) == "claude-opus-5-6"
    assert cm.start_model("claude-opus-5-7", cfg) == "claude-opus-5-7"
    assert cm.notice(cfg) == "Opus 5.7 is out; sessions start on Opus 5.6"
    assert cm.notice(make_cfg(tmp_path)) == ""


def test_switching_retires_the_old_one(tmp_path):
    cfg = make_cfg(tmp_path, opus="claude-opus-5-7", known=KNOWN + ("claude-opus-5-7",),
                   retired=RETIRED + ("claude-opus-5-6",))
    assert cm.is_retired("claude-opus-5-6", cfg) and cm.start_model("claude-opus-5-6", cfg) == "claude-opus-5-7"
    assert cm.notice(cfg) == ""


@pytest.mark.parametrize("line", ["five point six", "Opus 5.6", "opus-5-5", "5.5", "claude-opus-5.5"])
def test_a_mistyped_line_falls_back_to_the_newest_known(tmp_path, line):
    cfg = make_cfg(tmp_path, opus=line)
    assert cm.start_model("claude-opus-5-5", cfg) == "claude-opus-5-6"
    assert cm.start_model("opus", cfg) == "claude-opus-5-6"


def test_a_limit_notice_at_the_end_does_not_hide_the_model(tmp_path):
    cfg = make_cfg(tmp_path)
    ran_on(cfg, "s-1", "claude-sonnet-5-5")
    path = transcripts_mod.transcript_path("s-1", FOLDER, cfg.claude_home)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "message": {
            "role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "limit"}]}}) + "\n")
    assert cm.launch_model("", "s-1", FOLDER, cfg) == "claude-sonnet-5-5"


def test_reopening_the_newest_and_an_msys_spelling_keep_the_model_too(tmp_path):
    import os

    cfg = make_cfg(tmp_path)
    ran_on(cfg, "s-older", "claude-opus-5-6")
    ran_on(cfg, "s-newest", "claude-sonnet-5-5")
    os.utime(transcripts_mod.transcript_path("s-older", FOLDER, cfg.claude_home), (1, 1))
    assert cm.launch_model("", True, FOLDER, cfg) == "claude-sonnet-5-5"
    assert cm.launch_model("", "s-newest", "/c/p/garden_notes", cfg) == "claude-sonnet-5-5"


def test_delegate_covers_default_and_an_unreadable_config(tmp_path, monkeypatch):
    import subprocess

    sent = []
    for new_session in ("opus[1m]", "sonnet"):
        delegate.delegate("do it", directory="/c/p", model="default", reachable=lambda: True,
                          cfg=make_cfg(tmp_path, new_session={"model": new_session}),
                          runner=lambda argv, **kw: sent.append(" ".join(argv))
                          or subprocess.CompletedProcess(argv, 0, "", ""))
    assert "--model claude-opus-5-6[1m] " in sent[0] and "--model claude-sonnet-5-6 " in sent[1]

    def broken(*a, **kw):
        raise ValueError("bad toml")

    seen = {}
    monkeypatch.setattr(config_mod, "load", broken)
    monkeypatch.setattr(delegate, "delegate", lambda task, **kw: seen.update(kw) or delegate.DelegateResult(
        True, "tmux", "ok"))
    assert delegate.main(["do it", "--model", "claude-opus-5-5"]) == 0
    assert cm.is_retired("claude-opus-5-5", seen["cfg"])


def test_the_deck_shows_on_screen_that_a_newer_one_is_out(tmp_path):
    """Read off the drawn screen: a title set on a widget that draws no frame is never seen."""
    import asyncio
    import dataclasses

    from .test_deck_app import _app
    from .test_supervisor_app import screen_text

    policy = make_cfg(tmp_path, known=KNOWN + ("claude-opus-5-7",))
    app = _app(tmp_path)
    app.cfg = dataclasses.replace(app.cfg, claude_home=policy.claude_home, models=policy.models)

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            await pilot.pause()
            return screen_text(app.export_screenshot())

    assert "Opus 5.7 is out; sessions start on Opus 5.6" in asyncio.run(drive())


def test_the_row_picker_and_the_hand_off_drop_a_retired_model(tmp_path, monkeypatch):
    """`m` on a running session: no old version on screen, and `default` types the current id. The
    hand-off screens do not start on the folder's old choice."""
    import asyncio
    import dataclasses

    from textual.widgets import OptionList

    from pantheon.models import AgentState, AgentStatus, Event
    from pantheon.supervisor.app import SupervisorApp
    from .test_supervisor_app import PANTHEON_WINDOW, FakeTmuxRun, make_config

    fake = FakeTmuxRun()
    monkeypatch.setattr(tmuxctl, "run", fake)
    cfg = dataclasses.replace(make_config(tmp_path),
                              models={"opus": "claude-opus-5-6", "retired": list(RETIRED)})
    app = SupervisorApp(cfg=cfg, window_source=lambda: [PANTHEON_WINDOW])
    seen = {}

    async def drive():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("m"); await pilot.pause()
            await pilot.press("o"); await pilot.pause()
            await pilot.press("a"); await pilot.pause()          # show all: every version on offer
            options = app.screen.query_one(OptionList)
            seen["versions"] = " ".join(str(options.get_option_at_index(i).prompt)
                                        for i in range(options.option_count))
            await pilot.press("escape"); await pilot.pause()
            await pilot.press("d"); await pilot.pause()
            pane = app.sup if hasattr(app, "sup") else app.query_one("SupervisorPane")
            old = Event(ts="2026-12-20T10:00:00Z", event="new_session", source="pantheon", cwd=FOLDER,
                        extra={"provider": "claude", "launch_options": {"model": "claude-opus-5-5", "effort": "high"}})
            pane._open_restart_chain(AgentState(session_id="s-9", provider="claude", cwd=FOLDER,
                                                status=AgentStatus.WAITING_INPUT), [old])
            await pilot.pause()
            seen["carried"] = {k: pane._ns.get(k) for k in ("model", "effort")}

    asyncio.run(drive())
    assert "5.5" not in seen["versions"] and "opusplan" not in seen["versions"]
    assert all(v in seen["versions"] for v in ("5.6", "4.8", "4.6"))
    assert ("send-keys", "-t", "pantheon:3", "-l", "/model claude-opus-5-6[1m]") in fake.calls
    assert seen["carried"] == {"model": None, "effort": "high"}


def test_with_no_line_nothing_is_retired(tmp_path):
    cfg = make_cfg(tmp_path, opus="")
    assert cm.start_model("opus", cfg) == "claude-opus-5-6"
    assert cm.start_model("claude-opus-5-5", cfg) == "claude-opus-5-5"
    assert cm.launch_model("", "s-1", FOLDER, cfg) == "" and cm.notice(cfg) == ""


def test_the_picker_does_not_list_a_retired_model(tmp_path):
    cfg = make_cfg(tmp_path)
    shown, hidden = model_picker.rank_versions("claude", "Opus", {}, show_all=True,
                                               retired=lambda v: cm.is_retired(v, cfg))
    assert {m.version for m in shown} == {"5.6", "4.8", "4.7", "4.6", "4.5"} and hidden == 0


def test_a_delegated_worker_never_starts_on_a_retired_one(tmp_path):
    import subprocess

    cfg, seen = make_cfg(tmp_path), []

    def runner(argv, **kw):
        seen.append(" ".join(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    for reachable in (True, False):
        for asked in ({"tier": "planner"}, {"model": "claude-opus-5-5"}):
            delegate.delegate("do it", directory="/c/p", cfg=cfg, runner=runner,
                              reachable=lambda: reachable, **asked)
    assert len(seen) == 4 and all("claude-opus-5-6" in s and "opus-5-5" not in s for s in seen)


@pytest.mark.parametrize("rung", [1, 2, 3])
def test_the_governor_names_the_model_on_every_rung(tmp_path, typed, monkeypatch, rung):
    cfg = make_cfg(tmp_path)
    gov = runner_mod.GovernorRunner(cfg=cfg, sleep=lambda s: None)
    gov._rungs["s-1"] = rung - 1
    gov._attempt_resume("s-1", {"cwd": FOLDER}, cfg.governor_settings())
    line = next(text for text in typed if text.startswith(cfg.tools.claude))
    assert line.endswith("--model 'claude-opus-5-6[1m]'")


def test_open_says_a_newer_one_is_out(tmp_path, monkeypatch, capsys):
    cfg = make_cfg(tmp_path, known=KNOWN + ("claude-opus-5-7",), projects_root=str(tmp_path))
    (tmp_path / "garden_notes").mkdir()

    class Fake:
        name = "claude"

        def capabilities(self):
            return {"interactive_tmux"}

        def launch(self, *a, **kw):
            from pantheon.models import LaunchResult
            return LaunchResult(True, "tmux", 3, "garden_notes", message="open")

    monkeypatch.setattr(projects_mod, "get_providers", lambda c: {"claude": Fake()})
    monkeypatch.setattr(config_mod, "load", lambda *a, **kw: cfg)
    assert projects_mod.main(["open", "garden_notes"]) == 0
    assert "Opus 5.7 is out" in capsys.readouterr().out
