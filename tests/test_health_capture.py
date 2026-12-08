"""Failure paths for health evidence capture; no live processes or user logs."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from pantheon.health import capture


def _manifest():
    return {"taken": [], "skipped": [], "empty": []}


def test_tail_missing_file_and_zero_limit(tmp_path):
    assert capture.tail(tmp_path / "missing", 10) == []
    path = tmp_path / "log"
    path.write_text("first\nlast\n", encoding="utf-8")
    assert capture.tail(path, 0) == []


def test_exit_record_skips_broken_stale_and_wrong_pid_rows(tmp_path):
    wanted = {"msys_pid": 77, "ended": "2026-01-01T00:00:00Z", "status": 1}
    rows = [wanted, {"msys_pid": 77, "ended": "2025-12-31T23:59:59Z"},
            {"msys_pid": 77, "ended": "bad date"}, {"msys_pid": 88}]
    path = tmp_path / capture.EXIT_RECORD_FILE
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n{broken\n",
                    encoding="utf-8")
    result = capture.exit_record(tmp_path, "77", wait_seconds=0, clock=lambda: 0,
                                 not_before=1767225600)
    assert result == wanted


def test_exit_record_missing_file_stops_at_deadline(tmp_path):
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    assert capture.exit_record(tmp_path, 77, wait_seconds=0.4,
                               sleep=sleep, clock=lambda: now[0]) is None
    assert sleeps == [0.2, 0.2]


def test_begin_reports_folder_creation_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(capture.sample_mod, "health_dir", lambda cfg: tmp_path)

    def denied(self, *args, **kwargs):
        raise PermissionError("capture denied")

    monkeypatch.setattr(Path, "mkdir", denied)
    folder, manifest = capture._begin(None, SimpleNamespace(capture_seconds=20), {}, "freeze", 0)
    assert folder is None
    assert manifest["error"] == "could not make the capture folder: capture denied"
    assert manifest["taken"] == []


def test_finish_preserves_manifest_when_write_fails(tmp_path, monkeypatch):
    def denied(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", denied)
    manifest = _manifest()
    folder, result = capture._finish(tmp_path, manifest, lambda: 0)
    assert folder == tmp_path and result is manifest
    assert result["finished"] == "1970-01-01T00:00:00+00:00"
    assert result["error"] == "could not write the manifest: disk full"


def test_taker_skips_expired_deadline_without_calling_collector(tmp_path):
    manifest = _manifest()
    calls = []
    item = capture._taker(tmp_path, manifest, 10, lambda: 9.5)
    item("late", "late.txt", 20, lambda timeout: calls.append(timeout))
    assert calls == []
    assert manifest == {"taken": [], "empty": [], "skipped": [
        {"item": "late", "reason": "the capture ran out of time"}]}
    assert not (tmp_path / "late.txt").exists()


def test_taker_continues_after_timeout_and_failed_call(tmp_path):
    manifest = _manifest()
    item = capture._taker(tmp_path, manifest, 10, lambda: 0)

    def slow(timeout):
        assert timeout == 10
        raise subprocess.TimeoutExpired("stub", timeout)

    def broken(timeout):
        raise BlockingIOError("spawn unavailable")

    item("slow", "slow.txt", 20, slow)
    item("broken", "broken.txt", 20, broken)
    item("later", "later.txt", 20, lambda timeout: "evidence")
    assert manifest["skipped"] == [
        {"item": "slow", "reason": "timed out"},
        {"item": "broken", "reason": "failed: spawn unavailable"}]
    assert [row["item"] for row in manifest["taken"]] == ["later"]
    assert (tmp_path / "later.txt").read_text(encoding="utf-8") == "evidence"
    assert not (tmp_path / "slow.txt").exists()
    assert not (tmp_path / "broken.txt").exists()


def test_taker_marks_none_empty_at_one_second_boundary(tmp_path):
    manifest = _manifest()
    seen = []
    item = capture._taker(tmp_path, manifest, 10, lambda: 9)

    def absent(timeout):
        seen.append(timeout)
        return None

    item("absent", "absent.txt", 20, absent)
    assert seen == [1]
    assert manifest == {"taken": [], "skipped": [], "empty": ["absent"]}
    assert not (tmp_path / "absent.txt").exists()


def test_taker_reports_write_failure_and_keeps_collecting(tmp_path, monkeypatch):
    original = Path.write_text

    def write(self, *args, **kwargs):
        if self.name == "denied.txt":
            raise PermissionError("write denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    manifest = _manifest()
    item = capture._taker(tmp_path, manifest, 10, lambda: 0)
    item("denied", "denied.txt", 20, lambda timeout: "lost")
    item("later", "later.json", 20, lambda timeout: {"ok": True})
    assert manifest["skipped"] == [{"item": "denied", "reason": "could not write: write denied"}]
    assert [row["item"] for row in manifest["taken"]] == ["later"]
    assert json.loads((tmp_path / "later.json").read_text(encoding="utf-8")) == {"ok": True}


def test_capture_missing_pid_and_logs_survives_failed_sampler(tmp_path, monkeypatch):
    cfg = SimpleNamespace(state_dir=str(tmp_path / "state"),
                          events_file=str(tmp_path / "missing-events.jsonl"))
    health = SimpleNamespace(capture_seconds=60, handle_exe="", procdump_exe="")
    monkeypatch.setattr(capture.sample_mod, "health_dir", lambda cfg: tmp_path / "health")
    calls = []

    def spawn(argv, timeout):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    def sampler(winpid, **kwargs):
        assert winpid is None
        raise OSError("sample unavailable")

    folder, manifest = capture.capture(cfg, health, {}, spawn, sampler,
                                       clock=lambda: 0, powershell="stub-powershell")
    assert manifest["skipped"] == [
        {"item": "sample with handle types", "reason": "failed: sample unavailable"},
        {"item": "server threads", "reason": "the server's Windows pid is not known"}]
    assert manifest["empty"] == ["open tmux commands", "command log tail", "last 100 events"]
    assert [row["item"] for row in manifest["taken"]] == ["low-memory events", "ps -W"]
    assert len(calls) == 2
    assert json.loads((folder / "manifest.json").read_text(encoding="utf-8")) == manifest
