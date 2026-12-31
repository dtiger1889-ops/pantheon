"""Python imports this by itself as it starts, when the folder is on PYTHONPATH. tests/kill_guard.py
puts it there for the programs a test starts, so the guard is on in them as well."""
import importlib.util
import os
import sys

_value = os.environ.get("PANTHEON_TEST_GUARD")
if _value:
    _file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kill_guard.py")
    _spec = importlib.util.spec_from_file_location("_test_kill_guard", _file)
    _guard = sys.modules["_test_kill_guard"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_guard)
    _guard.install_in_child(_value)
