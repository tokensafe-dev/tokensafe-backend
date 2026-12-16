import importlib.util
import os
import sys
import tempfile
import types
import unittest

PYTHON_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_core_runtime():
    if "tokensafe_python.core.runtime" in sys.modules:
        return sys.modules["tokensafe_python.core.runtime"]
    pkg = types.ModuleType("tokensafe_python")
    pkg.__path__ = [os.path.join(PYTHON_ROOT, "tokensafe_python")]
    core_pkg = types.ModuleType("tokensafe_python.core")
    core_pkg.__path__ = [os.path.join(PYTHON_ROOT, "tokensafe_python", "core")]
    proto_pkg = types.ModuleType("tokensafe_python.protocol")
    proto_pkg.__path__ = [os.path.join(PYTHON_ROOT, "tokensafe_python", "protocol")]
    sys.modules.setdefault("tokensafe_python", pkg)
    sys.modules.setdefault("tokensafe_python.core", core_pkg)
    sys.modules.setdefault("tokensafe_python.protocol", proto_pkg)

    err_spec = importlib.util.spec_from_file_location(
        "tokensafe_python.protocol.errors",
        os.path.join(PYTHON_ROOT, "tokensafe_python", "protocol", "errors.py"),
    )
    err_mod = importlib.util.module_from_spec(err_spec)
    sys.modules["tokensafe_python.protocol.errors"] = err_mod
    err_spec.loader.exec_module(err_mod)

    rt_spec = importlib.util.spec_from_file_location(
        "tokensafe_python.core.runtime",
        os.path.join(PYTHON_ROOT, "tokensafe_python", "core", "runtime.py"),
    )
    rt_mod = importlib.util.module_from_spec(rt_spec)
    sys.modules["tokensafe_python.core.runtime"] = rt_mod
    rt_spec.loader.exec_module(rt_mod)
    return rt_mod


class TestOccConflictDiff(unittest.TestCase):
    def test_occ_conflict_diff_summarizes_and_caps(self):
        rt_mod = _load_core_runtime()
        res = rt_mod.OUMVRuntime._occ_conflict_diff("a = 1\nb = 2\n", "a = 1\nb = 99\n")
        self.assertEqual(res["changedLines"], [2])
        self.assertIn("L2:", res["compactDiff"])

        many_a = "\n".join(f"x{i} = 1" for i in range(40))
        many_b = "\n".join(f"x{i} = 2" for i in range(40))
        capped = rt_mod.OUMVRuntime._occ_conflict_diff(many_a, many_b)
        self.assertEqual(len(capped["changedLines"]), 40)
        self.assertLessEqual(len(capped["compactDiff"].splitlines()), 20)


if __name__ == "__main__":
    unittest.main()
