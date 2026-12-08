"""Failure paths for the project picker and session launch; no real agents start."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from pantheon import config as config_mod
from pantheon.dispatch import projects as projects_mod
from pantheon.models import LaunchResult


def cfg_for(tmp_path):
    return config_mod.Config(projects_root=str(tmp_path / "projects"),
                             state_dir=str(tmp_path / "state"),
                             vault=str(tmp_path / "vault"))


def provider_for(result=None):
    return SimpleNamespace(
        name="codex", capabilities=lambda: {"headless"},
        launch=Mock(return_value=result if result is not None else LaunchResult(True)),
    )


def test_missing_project_refuses_before_writing_or_launching(tmp_path, monkeypatch):
    cfg = cfg_for(tmp_path)
    provider = provider_for()
    append = Mock()
    monkeypatch.setattr(projects_mod.events_mod, "append_event", append)
    missing = tmp_path / "gone"

    result = projects_mod.start_session(str(missing), cfg, provider, first_message="work")

    assert not result.ok
    assert result.message == f"that folder is not there any more: {missing.as_posix()}"
    provider.launch.assert_not_called()
    append.assert_not_called()
    assert not cfg.dispatch_dir.exists()


def test_headless_whitespace_message_refuses_without_side_effects(tmp_path, monkeypatch):
    cfg = cfg_for(tmp_path)
    provider = provider_for()
    append = Mock()
    monkeypatch.setattr(projects_mod.events_mod, "append_event", append)

    result = projects_mod.start_session(str(tmp_path), cfg, provider, first_message=" \n\t ")

    assert not result.ok
    assert result.message == "a headless Codex job needs a first message to work on"
    provider.launch.assert_not_called()
    append.assert_not_called()
    assert not cfg.dispatch_dir.exists()


def test_failed_provider_result_is_returned_and_logged_as_failed(tmp_path, monkeypatch):
    failure = LaunchResult(False, message="worker unavailable")
    provider = provider_for(failure)
    append = Mock()
    monkeypatch.setattr(projects_mod.events_mod, "append_event", append)
    cfg = cfg_for(tmp_path)

    result = projects_mod.start_session(str(tmp_path), cfg, provider, first_message="work")

    assert result is failure
    provider.launch.assert_called_once()
    append.assert_called_once()
    event = append.call_args.args[1]
    assert append.call_args.args[0] == cfg.events_file
    assert event.event == "new_session_failed"
    assert event.message == "worker unavailable"
    assert event.cwd == tmp_path.as_posix()
    assert event.extra["provider"] == "codex"


def test_event_write_failure_does_not_hide_launch_result_or_retry(tmp_path, monkeypatch):
    success = LaunchResult(True, message="started")
    provider = provider_for(success)
    append = Mock(side_effect=OSError("disk full"))
    monkeypatch.setattr(projects_mod.events_mod, "append_event", append)

    result = projects_mod.start_session(str(tmp_path), cfg_for(tmp_path), provider,
                                        first_message="work")

    assert result is success
    provider.launch.assert_called_once()
    append.assert_called_once()


def test_legacy_provider_without_options_still_launches(tmp_path, monkeypatch):
    calls = []
    failure = LaunchResult(False, message="legacy refused")

    def launch(project_dir, briefing_path, interactive):
        calls.append((project_dir, briefing_path, interactive))
        return failure

    provider = SimpleNamespace(name="legacy", launch=launch)
    append = Mock()
    monkeypatch.setattr(projects_mod.events_mod, "append_event", append)

    result = projects_mod.start_session(str(tmp_path), cfg_for(tmp_path), provider,
                                        interactive=True)

    assert result is failure
    assert calls == [(tmp_path.as_posix(), "", True)]
    assert append.call_args.args[1].event == "new_session_failed"


def test_unreadable_message_file_starts_nothing(tmp_path, monkeypatch, capsys):
    args = projects_mod.build_parser().parse_args(
        ["open", "example", "--message-file", str(tmp_path / "missing.md")])
    providers = Mock()
    start = Mock()
    monkeypatch.setattr(projects_mod, "get_providers", providers)
    monkeypatch.setattr(projects_mod, "start_session", start)

    assert projects_mod._cli_open(cfg_for(tmp_path), args) == 2
    output = capsys.readouterr().out
    assert "could not read the message file" in output
    assert "nothing started" in output
    providers.assert_not_called()
    start.assert_not_called()


def test_cli_missing_project_refuses_before_provider_lookup(tmp_path, monkeypatch, capsys):
    args = projects_mod.build_parser().parse_args(["open"])
    providers = Mock()
    monkeypatch.setattr(projects_mod, "get_providers", providers)

    assert projects_mod._cli_open(cfg_for(tmp_path), args) == 2
    assert "which project?" in capsys.readouterr().out
    providers.assert_not_called()


def test_cli_disabled_provider_starts_nothing(tmp_path, monkeypatch, capsys):
    args = projects_mod.build_parser().parse_args(["open", str(tmp_path), "--who", "codex-headless"])
    start = Mock()
    monkeypatch.setattr(projects_mod, "get_providers", lambda cfg: {})
    monkeypatch.setattr(projects_mod, "start_session", start)

    assert projects_mod._cli_open(cfg_for(tmp_path), args) == 1
    assert "'codex' is not switched on in pantheon.toml" in capsys.readouterr().out
    start.assert_not_called()


def test_root_scan_failure_keeps_existing_pin_and_skips_missing_pin(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    root.mkdir()
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    cfg = SimpleNamespace(projects_root=str(root),
                          pinned_projects=[str(pinned), str(tmp_path / "gone")])
    original = Path.iterdir

    def iterdir(folder):
        if folder == root:
            raise PermissionError("scan denied")
        return original(folder)

    monkeypatch.setattr(Path, "iterdir", iterdir)

    projects = projects_mod.list_projects(cfg)

    assert len(projects) == 1
    assert projects[0].name == "pinned"
    assert projects[0].path == pinned.as_posix()
    assert projects[0].last_used is None
