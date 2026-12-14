"""§14.3 build default: the project's declared command, never a preferred tool."""

import json
import os
import tempfile
import unittest

from tokensafe_python.env import project_build_command


class ProjectBuildCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="oumv_py_build_")
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name

    def _write(self, rel, text):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path) or self.ws, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_policy_ignored_without_opt_in(self):
        self._write(".tokensafe/oumv.json", json.dumps({"commands": {"build": ["echo", "policy-build"]}}))
        prev = os.environ.pop("TOKENSAFE_OUMV_ALLOW_REPO_BUILD", None)
        try:
            self.assertIsNone(project_build_command(self.ws))
        finally:
            if prev is not None:
                os.environ["TOKENSAFE_OUMV_ALLOW_REPO_BUILD"] = prev

    def test_policy_argv_wins_with_opt_in(self):
        self._write(".tokensafe/oumv.json", json.dumps({"commands": {"build": ["echo", "policy-build"]}}))
        prev = os.environ.get("TOKENSAFE_OUMV_ALLOW_REPO_BUILD")
        os.environ["TOKENSAFE_OUMV_ALLOW_REPO_BUILD"] = "1"
        try:
            self.assertEqual(project_build_command(self.ws), "echo policy-build")
        finally:
            if prev is None:
                os.environ.pop("TOKENSAFE_OUMV_ALLOW_REPO_BUILD", None)
            else:
                os.environ["TOKENSAFE_OUMV_ALLOW_REPO_BUILD"] = prev

    def test_legacy_build_command_string_with_opt_in(self):
        self._write(".tokensafe/oumv.json", json.dumps({"build": {"command": "make release"}}))
        prev = os.environ.get("TOKENSAFE_OUMV_ALLOW_REPO_BUILD")
        os.environ["TOKENSAFE_OUMV_ALLOW_REPO_BUILD"] = "1"
        try:
            self.assertEqual(project_build_command(self.ws), "make release")
        finally:
            if prev is None:
                os.environ.pop("TOKENSAFE_OUMV_ALLOW_REPO_BUILD", None)
            else:
                os.environ["TOKENSAFE_OUMV_ALLOW_REPO_BUILD"] = prev

    def test_makefile_build_target(self):
        self._write("Makefile", "build:\n\t@true\n")
        self.assertEqual(project_build_command(self.ws), "make build")

    def test_nothing_declared_is_none(self):
        self.assertIsNone(project_build_command(self.ws))


if __name__ == "__main__":
    unittest.main()
