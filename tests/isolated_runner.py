"""Run named test probes in a fresh interpreter, without inline source code.

Use only when process isolation is required (resource limits, native crashes,
or interpreter import state). Ordinary semantic tests should run in pytest.
"""

from __future__ import annotations

import json
from pathlib import Path
import runpy
import subprocess
import sys


def probe_command(function, *args):
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        str(Path(function.__code__.co_filename).resolve()),
        function.__name__,
        json.dumps(args),
    ]


def run_isolated(function, *args, timeout) -> str:
    """Require a successful probe and return its captured stdout."""
    result = subprocess.run(
        probe_command(function, *args),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    assert result.returncode == 0, (
        f"{function.__name__} exited with {result.returncode}\n{result.stdout}\n{result.stderr}"
    )
    return result.stdout


def main():
    path, function, args = sys.argv[1:]
    # Retain clean-wheel import semantics when PYTHONSAFEPATH is set.
    # Append the test root so imports of tests.* work even when pytest
    # was launched from tests/ rather than the repository root.
    if not getattr(sys.flags, "safe_path", False):
        sys.path.insert(0, str(Path.cwd()))
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.append(root)
    namespace = runpy.run_path(path)
    namespace[function](*json.loads(args))


if __name__ == "__main__":
    main()
