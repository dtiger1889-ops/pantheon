"""A test worker that dies says how (tests/conftest.py `pytest_testnodedown`)."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from tests import conftest


class _Worker:
    pid = 4321

    def __init__(self, code):
        self.code = code

    def wait(self, timeout):
        if self.code is None:
            raise subprocess.TimeoutExpired("worker", timeout)
        return self.code


@pytest.mark.parametrize("code, says", [
    (-9, "ended by signal 9 (SIGKILL)"), (-11, "ended by signal 11 (SIGSEGV)"), (97, "exit code 97"),
    (None, "it is still running: only its connection was lost"),
])
def test_a_dead_worker_is_reported_with_how_it_ended(capsys, code, says):
    node = SimpleNamespace(gateway=SimpleNamespace(id="gw2", _io=SimpleNamespace(popen=_Worker(code))))
    conftest.pytest_testnodedown(node, "Not properly terminated")
    assert capsys.readouterr().out.strip() == f"[gw2] worker pid 4321: {says}"


def test_a_worker_that_finished_normally_says_nothing(capsys):
    conftest.pytest_testnodedown(SimpleNamespace(), None)
    assert capsys.readouterr().out == ""
