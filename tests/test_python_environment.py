"""Finding the workload's Python environment when the profiler runs in its own."""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
import venv
from importlib import metadata
from pathlib import Path

import pytest

from runtimeconditions_profiler import cli
from runtimeconditions_profiler.errors import RuntimeConditionsError
from runtimeconditions_profiler.project import installed, verify
from runtimeconditions_profiler.project.environment import (
    PythonEnvironment,
    query_environment,
    select_environment,
)

from test_installed_binding_discovery import set_distributions, verified_distribution


def install_distribution(
    site: Path, name: str, package: str, files: dict[str, str], top_level: bool = True,
) -> None:
    """Write an installed distribution with its dist-info, as pip would."""
    for relative, text in files.items():
        path = site / package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    info = site / f"{name.replace('-', '_')}-1.0.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0.0\n")
    records = [f"{package}/{relative},," for relative in files]
    records.append(f"{info.name}/METADATA,,")
    if top_level:
        (info / "top_level.txt").write_text(package + "\n")
        records.append(f"{info.name}/top_level.txt,,")
    (info / "RECORD").write_text("\n".join(records) + "\n")


def make_venv(directory: Path) -> Path:
    """Create a virtual environment without pip and return its site-packages."""
    # Like "python -m venv": the interpreter is a symlink on POSIX.
    venv.EnvBuilder(with_pip=False, symlinks=sys.platform != "win32").create(directory)
    executable = next(
        path for path in (directory / "bin/python", directory / "Scripts/python.exe") if path.exists()
    )
    purelib = subprocess.run(
        [str(executable), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return Path(purelib)


@pytest.fixture
def no_active_venv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)


def test_search_path_reads_declared_and_inferred_top_level_packages(tmp_path: Path) -> None:
    install_distribution(tmp_path, "declared-binding", "declared_binding", {"__init__.py": ""})
    install_distribution(tmp_path, "inferred-binding", "inferred_binding", {"__init__.py": ""}, top_level=False)
    environment = PythonEnvironment("python", (3, 12, 0), (str(tmp_path),))
    owners = environment.packages_distributions()
    assert owners["declared_binding"] == ["declared-binding"]
    assert owners["inferred_binding"] == ["inferred-binding"]
    assert environment.distribution("declared-binding").version == "1.0.0"
    with pytest.raises(metadata.PackageNotFoundError):
        environment.distribution("not-installed")


def test_missing_python_option_fails(tmp_path: Path) -> None:
    with pytest.raises(RuntimeConditionsError, match="no such interpreter"):
        select_environment(tmp_path, str(tmp_path / "missing" / "python"))


def test_without_a_venv_the_profiler_uses_its_own_interpreter(tmp_path: Path, no_active_venv: None) -> None:
    assert select_environment(tmp_path) == PythonEnvironment.current()


def test_the_active_venv_of_the_profiler_itself_needs_no_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("ran a subprocess"))
    if (Path(sys.prefix) / "pyvenv.cfg").is_file():
        assert select_environment(tmp_path) == PythonEnvironment.current()


def test_project_venv_is_found_and_queried(tmp_path: Path, no_active_venv: None) -> None:
    project = tmp_path / "workload"
    project.mkdir()
    site = make_venv(project / ".venv")
    environment = select_environment(project)
    assert environment.search_path is not None
    assert Path(environment.executable).parent.parent == project / ".venv"
    assert any(Path(item).resolve() == site.resolve() for item in environment.search_path)
    assert environment.version[:2] == tuple(sys.version_info[:2])


def test_active_venv_comes_before_the_project_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "workload"
    project.mkdir()
    make_venv(project / ".venv")
    active_site = make_venv(tmp_path / "active")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "active"))
    environment = select_environment(project)
    assert any(Path(item).resolve() == active_site.resolve() for item in environment.search_path or ())


def test_a_venv_on_the_same_base_python_is_still_queried(tmp_path: Path, no_active_venv: None) -> None:
    # Both interpreters link to one base python; the packages still differ.
    project = tmp_path / "workload"
    project.mkdir()
    site = make_venv(project / ".venv")
    environment = select_environment(project)
    assert environment != PythonEnvironment.current()
    assert any(Path(item).resolve() == site.resolve() for item in environment.search_path or ())


def test_relative_python_option_is_run_from_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The query runs in an empty temporary directory, so a relative path must be made absolute first.
    site = make_venv(tmp_path / "env")
    monkeypatch.chdir(tmp_path)
    relative = "env/Scripts/python.exe" if sys.platform == "win32" else "env/bin/python"
    environment = select_environment(tmp_path / "workload", relative)
    assert Path(environment.executable).is_absolute()
    assert any(Path(item).resolve() == site.resolve() for item in environment.search_path or ())


def test_bindings_in_the_workload_venv_are_discovered_without_importing_them(
    tmp_path: Path, no_active_venv: None,
) -> None:
    project = tmp_path / "workload"
    project.mkdir()
    (project / "app.py").write_text("import outside_binding\n")
    site = make_venv(project / ".venv")
    files = {"__init__.py": "raise AssertionError('package was imported')\n"}
    files.update({name: name for name in installed.RESOURCE_NAMES})
    install_distribution(site, "outside-binding", "outside_binding", files)

    # The profiler's own environment does not have the binding.
    with pytest.raises(metadata.PackageNotFoundError):
        metadata.distribution("outside-binding")

    result = installed.InstalledBindingDiscovery().discover(project, select_environment(project))
    assert [package.distribution for package in result.packages] == ["outside-binding"]
    assert result.packages[0].resources["runtimeconditions.bindings.yaml"] == b"runtimeconditions.bindings.yaml"
    assert "outside_binding" not in sys.modules


def test_interpreter_that_fails_is_reported(tmp_path: Path) -> None:
    failing = tmp_path / "python"
    failing.write_text("#!/bin/sh\necho broken >&2\nexit 3\n")
    failing.chmod(0o755)
    if sys.platform == "win32":
        pytest.skip("shell script interpreter")
    with pytest.raises(RuntimeConditionsError, match="broken"):
        query_environment(failing)


def test_output_printed_before_the_answer_is_ignored(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("shell script interpreter")
    noisy = tmp_path / "python"
    answer = json.dumps({"path": [str(tmp_path)], "version": [3, 12, 1], "prefix": str(tmp_path)})
    noisy.write_text(f"#!/bin/sh\necho 'a .pth file says hello'\necho '{answer}'\n")
    noisy.chmod(0o755)
    environment = query_environment(noisy)
    assert environment.search_path == (str(tmp_path),)
    assert environment.version == (3, 12, 1)


def test_minimum_python_is_checked_against_the_workload_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service as declare\n")
    record = verified_distribution(tmp_path)
    set_distributions(monkeypatch, record)
    discovered = installed.InstalledBindingDiscovery().discover(workload)
    old = dataclasses.replace(discovered, environment=dataclasses.replace(discovered.environment, version=(3, 10, 0)))
    with pytest.raises(RuntimeConditionsError, match="requires Python 3.11, but .* is Python 3.10"):
        verify.InstalledBindingVerifier().verify(old)


def test_cli_passes_the_python_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[str | None] = []

    def fake(project: Path, python: str | None = None) -> verify.VerifiedBindingSet:
        seen.append(python)
        return verify.VerifiedBindingSet((), ())

    monkeypatch.setattr(cli, "verified_installed_bindings", fake)
    assert cli.main(["verify-bindings", "--project", str(tmp_path), "--python", "/venv/bin/python"]) == 0
    assert seen == ["/venv/bin/python"]


def test_verify_bindings_names_the_environment_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    environment = PythonEnvironment("/workload/.venv/bin/python", (3, 12, 4), ("/workload/site",))
    monkeypatch.setattr(
        cli, "verified_installed_bindings",
        lambda project, python=None: verify.VerifiedBindingSet((), (), environment),
    )
    assert cli.main(["verify-bindings", "--project", str(tmp_path)]) == 0
    assert capsys.readouterr().out == "read packages from /workload/.venv/bin/python (Python 3.12.4)\n"
    assert cli.main(["verify-bindings", "--project", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["python"] == {
        "executable": "/workload/.venv/bin/python", "version": "3.12.4",
    }
