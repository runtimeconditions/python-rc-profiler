"""Which Python environment the workload's binding packages are installed in.

The profiler can run in its own environment, for example one created by
Homebrew or pipx, while the workload's bindings are installed in the workload's
virtual environment. The profiler asks the workload's interpreter for its
module search path once, then reads distribution metadata from that path
itself. No workload or binding code is imported. Starting the interpreter runs
its own site initialization, such as .pth files, as running the workload would.
"""

from __future__ import annotations

import collections
import inspect
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path, PurePath
from typing import Mapping

from ..errors import RuntimeConditionsError

# Printed by the workload's interpreter. It imports nothing from the workload.
_QUERY = (
    "import json, sys; "
    "print(json.dumps({'path': [p for p in sys.path if p], "
    "'version': list(sys.version_info[:3]), 'prefix': sys.prefix}))"
)
_QUERY_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class PythonEnvironment:
    """A set of installed distributions and the Python version that runs them.

    search_path is None for the profiler's own interpreter, which reads
    metadata exactly as importlib.metadata does by default.
    """

    executable: str
    version: tuple[int, int, int]
    search_path: tuple[str, ...] | None = None

    @classmethod
    def current(cls) -> PythonEnvironment:
        return cls(sys.executable, tuple(sys.version_info[:3]))

    def distribution(self, name: str) -> metadata.Distribution:
        if self.search_path is None:
            return metadata.distribution(name)
        for distribution in metadata.distributions(name=name, path=list(self.search_path)):
            return distribution
        raise metadata.PackageNotFoundError(name)

    def packages_distributions(self) -> Mapping[str, list[str]]:
        if self.search_path is None:
            return metadata.packages_distributions()
        owners: dict[str, list[str]] = collections.defaultdict(list)
        for distribution in metadata.distributions(path=list(self.search_path)):
            for package in _top_level_declared(distribution) or _top_level_inferred(distribution):
                owners[package].append(distribution.metadata["Name"])
        return dict(owners)


def _top_level_declared(distribution: metadata.Distribution) -> list[str]:
    return (distribution.read_text("top_level.txt") or "").split()


def _top_level_inferred(distribution: metadata.Distribution) -> list[str]:
    # The same rule as importlib.metadata.packages_distributions.
    names = set()
    for file in distribution.files or ():
        parts = PurePath(str(file)).parts
        name = parts[0] if len(parts) > 1 else (inspect.getmodulename(str(file)) or str(file))
        if "." not in name:
            names.add(name)
    return sorted(names)


def select_environment(project_root: Path, python: str | None = None) -> PythonEnvironment:
    """Choose the interpreter whose installed packages the workload uses.

    In order: the --python option, the active virtual environment
    ($VIRTUAL_ENV), then .venv or venv in the project directory. Otherwise the
    profiler's own interpreter, which is right when the profiler is installed
    in the workload's environment.
    """
    if python:
        # Absolute, so it still names the same file when run from another directory.
        # Symlinks are kept: a venv's python is a link, and the link decides the venv.
        executable = Path(os.path.abspath(Path(python).expanduser()))
        if not executable.is_file():
            raise RuntimeConditionsError(f"--python {python}: no such interpreter")
        return query_environment(executable)
    candidates: list[Path] = []
    active = os.environ.get("VIRTUAL_ENV")
    if active:
        candidates.append(Path(active))
    candidates += [project_root / ".venv", project_root / "venv"]
    for directory in candidates:
        executable = _venv_interpreter(directory)
        if executable is None:
            continue
        if _same_path(directory, Path(sys.prefix)):
            return PythonEnvironment.current()
        return query_environment(executable)
    return PythonEnvironment.current()


def _venv_interpreter(directory: Path) -> Path | None:
    if not (directory / "pyvenv.cfg").is_file():
        return None
    for relative in ("bin/python", "bin/python3", "Scripts/python.exe", "bin/python.exe"):
        executable = directory / relative
        if executable.is_file():
            return executable
    return None


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def query_environment(executable: Path) -> PythonEnvironment:
    """Ask an interpreter for its module search path and version."""
    executable = Path(os.path.abspath(executable))
    # Compare without following symlinks: every virtual environment's python
    # links to the same base interpreter, but each has its own packages.
    if os.path.abspath(executable) == os.path.abspath(sys.executable):
        return PythonEnvironment.current()
    try:
        # Run from an empty directory, so nothing in the current directory is imported.
        with tempfile.TemporaryDirectory() as empty:
            result = subprocess.run(
                [str(executable), "-c", _QUERY],
                cwd=empty,
                capture_output=True,
                text=True,
                timeout=_QUERY_TIMEOUT_SECONDS,
                check=False,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeConditionsError(f"cannot run Python interpreter {executable}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()[-1:] or ["no output"]
        raise RuntimeConditionsError(f"Python interpreter {executable} failed: {detail[0]}")
    try:
        answer = json.loads(result.stdout.strip().splitlines()[-1])
        path = tuple(str(item) for item in answer["path"])
        version = tuple(int(item) for item in answer["version"])
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise RuntimeConditionsError(
            f"Python interpreter {executable} did not report its module search path"
        ) from exc
    if len(version) != 3:
        raise RuntimeConditionsError(f"Python interpreter {executable} reported an invalid version")
    return PythonEnvironment(str(executable), version, path)  # type: ignore[arg-type]
