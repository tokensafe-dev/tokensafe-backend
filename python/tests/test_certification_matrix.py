"""The generated certification matrix must match the committed certificates."""

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_certification_matrix_is_current():
    result = subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "certification_matrix.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
