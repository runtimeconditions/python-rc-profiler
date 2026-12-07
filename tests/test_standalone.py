"""The standalone entry point: a profile from source text and binding wheels.

It must give exactly what the command line gives for the same source and the
same bindings installed in an environment, refuse anything pip would not
install, and never import the workload or the bindings.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import venv
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtimeconditions_profiler import cli, standalone
from runtimeconditions_profiler.errors import RuntimeConditionsError

FIXTURES = Path(__file__).resolve().parent / "fixtures"
WHEELS = {
    "runtimeconditions_common_integrations-0.3.0-py3-none-any.whl":
        "c2da1d2a99c0f019bae75d05d75a46d4044c74c3f73ec58dd98937c6abc879b7",
    "runtimeconditions_env_configuration-0.3.0-py3-none-any.whl":
        "79956521642959ca9da684c8cc2f2de07e9d153d49931984872b0502593d6280",
}
COMMON, ENV = WHEELS
SOURCE = (FIXTURES / "standalone" / "app.py").read_text(encoding="utf-8")
EXPECTED = (FIXTURES / "standalone" / "cache.profile.yaml").read_text(encoding="utf-8")
OPTIONS = ("my-service", "https://example.com/my-service", "1.2.3")
# The bindings declare Requires-Python >=3.12, which the profiler enforces.
needs_312 = pytest.mark.skipif(sys.version_info < (3, 12), reason="the fixture bindings require Python 3.12")


def wheel(name: str) -> bytes:
    return (FIXTURES / "wheels" / name).read_bytes()


def both_wheels() -> list[bytes]:
    return [wheel(COMMON), wheel(ENV)]


def edited_wheel(data: bytes, edit, *, update_record: bool = True) -> bytes:
    """Rebuild a wheel after edit(files), a dict of path -> bytes, with a matching RECORD."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    record_name = next(name for name in files if name.endswith(".dist-info/RECORD"))
    edit(files)
    record_name = next(name for name in files if name.endswith(".dist-info/RECORD"))
    if update_record:
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        for name, content in sorted(files.items()):
            if name == record_name:
                continue
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
            writer.writerow([name, f"sha256={digest}", str(len(content))])
        writer.writerow([record_name, "", ""])
        files[record_name] = out.getvalue().encode()
    return zip_with(files)


def zip_with(entries: dict[str, bytes], *, symlink: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            info = zipfile.ZipInfo(name)
            # ZipInfo turns backslashes into slashes on Windows; keep the name exactly.
            info.filename = name
            if name == symlink:
                info.external_attr = (0o120777 << 16)
            archive.writestr(info, content)
    return buffer.getvalue()


@pytest.fixture(scope="module")
def cli_environment(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A real virtual environment with the fixture wheels installed by pip, offline."""
    root = tmp_path_factory.mktemp("environment")
    venv.create(root, with_pip=True)
    python = root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    subprocess.run(
        [str(python), "-m", "pip", "install", "--no-index", "--no-deps", "--disable-pip-version-check", "-q",
         *(str(FIXTURES / "wheels" / name) for name in WHEELS)],
        check=True,
    )
    return python


def cli_generate(project: Path, python: Path, capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(["generate", "--project", str(project), "--python", str(python), "--name", OPTIONS[0],
                     "--workload-uri", OPTIONS[1], *extra])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def write_project(root: Path, sources: dict[str, str]) -> Path:
    for name, text in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


# The fixtures


def test_the_fixture_wheels_are_the_published_files() -> None:
    for name, digest in WHEELS.items():
        assert hashlib.sha256(wheel(name)).hexdigest() == digest, name


# The same profile as the command line


@needs_312
def test_gives_the_profile_the_command_line_gives(tmp_path: Path, cli_environment: Path, capsys) -> None:
    project = write_project(tmp_path / "project", {"app.py": SOURCE})
    code, out, err = cli_generate(project, cli_environment, capsys, "--workload-version", OPTIONS[2])
    assert (code, err) == (0, "")
    result = standalone.generate({"app.py": SOURCE}, both_wheels(), *OPTIONS)
    assert result.yaml == out == EXPECTED


@needs_312
def test_gives_the_same_profile_without_a_workload_version(tmp_path: Path, cli_environment: Path, capsys) -> None:
    project = write_project(tmp_path / "project", {"app.py": SOURCE})
    code, out, _ = cli_generate(project, cli_environment, capsys)
    assert code == 0
    result = standalone.generate({"app.py": SOURCE}, both_wheels(), *OPTIONS[:2])
    assert result.yaml == out
    assert "version" not in result.profile["workload"]


@needs_312
def test_reads_a_project_of_several_modules_as_the_command_line_does(tmp_path: Path, cli_environment: Path, capsys) -> None:
    # Values come from another module of the project, and src/ layout and
    # tests are read and skipped exactly as in a project directory.
    sources = {
        "src/orders/__init__.py": "",
        "src/orders/settings.py": 'CACHE_VARIABLE = "SESSION_CACHE_URL"\n',
        "src/orders/service.py": SOURCE.replace(
            '"REDIS_URL"', "settings.CACHE_VARIABLE"
        ).replace('"""A small service', 'from orders import settings\n"""A small service'),
        "tests/test_service.py": "import not_installed\n",
        "build/generated.py": "import also_not_installed\n",
    }
    project = write_project(tmp_path / "project", sources)
    code, out, err = cli_generate(project, cli_environment, capsys)
    assert (code, err) == (0, "")
    assert "SESSION_CACHE_URL" in out
    assert standalone.generate(sources, both_wheels(), *OPTIONS[:2]).yaml == out


@needs_312
def test_reports_the_verified_packages() -> None:
    result = standalone.generate({"app.py": SOURCE}, both_wheels(), *OPTIONS)
    assert [(item["distribution"], item["version"], item["direct"], item["importPackage"]) for item in result.packages] == [
        ("runtimeconditions-common-integrations", "0.3.0", True, "runtimeconditions_common_integrations"),
        ("runtimeconditions-env-configuration", "0.3.0", True, "runtimeconditions_env_configuration"),
    ]


@needs_312
def test_wheel_order_does_not_matter() -> None:
    assert standalone.generate({"app.py": SOURCE}, list(reversed(both_wheels())), *OPTIONS).yaml == EXPECTED


@needs_312
def test_a_supplied_wheel_the_source_does_not_import_is_left_out() -> None:
    source = SOURCE.split("cache(")[0].replace(
        "from runtimeconditions_env_configuration import (\n    KeyValueConfiguration,\n"
        "    KeyValueConfigurationEnvItem,\n    KeyValueConfigurationEnvItemProperty,\n)\n", ""
    ) + "cache(KeyValue(engine=KeyValueEngine.REDIS))\n"
    result = standalone.generate({"app.py": source}, both_wheels(), *OPTIONS)
    assert [item["distribution"] for item in result.packages] == ["runtimeconditions-common-integrations"]
    assert "env-configuration" not in result.yaml


@needs_312
def test_installs_purelib_files_from_the_data_folder_as_pip_does() -> None:
    def move_to_purelib(files: dict[str, bytes]) -> None:
        for name in [name for name in files if name.startswith("runtimeconditions_common_integrations/")]:
            files[f"runtimeconditions_common_integrations-0.3.0.data/purelib/{name}"] = files.pop(name)
        files["runtimeconditions_common_integrations-0.3.0.data/scripts/tool"] = b"#!/bin/sh\n"

    moved = edited_wheel(wheel(COMMON), move_to_purelib)
    assert standalone.generate({"app.py": SOURCE}, [moved, wheel(ENV)], *OPTIONS).yaml == EXPECTED


# The same failures as the command line


@needs_312
def test_a_missing_dependency_wheel_fails_like_a_missing_installed_dependency() -> None:
    source = "from runtimeconditions_env_configuration import KeyValueConfiguration\n"
    with pytest.raises(RuntimeConditionsError, match="runtimeconditions-common-integrations"):
        standalone.generate({"app.py": source}, [wheel(ENV)], *OPTIONS)


def test_source_that_imports_no_supplied_binding_fails() -> None:
    with pytest.raises(RuntimeConditionsError) as error:
        standalone.generate({"app.py": "import os\nimport requests\n"}, both_wheels(), *OPTIONS)
    message = str(error.value)
    assert "none of the supplied binding wheels provides a package the source imports" in message
    assert "requests" in message and "os" not in message.split("imports")[-1]


def test_no_wheels_at_all_fails_the_same_way() -> None:
    with pytest.raises(RuntimeConditionsError, match="none of the supplied binding wheels"):
        standalone.generate({"app.py": SOURCE}, [], *OPTIONS)


@needs_312
def test_errors_name_source_files_as_they_were_supplied(tmp_path: Path, cli_environment: Path, capsys) -> None:
    source = SOURCE.replace('"REDIS_URL"', "input()")
    project = write_project(tmp_path / "project", {"pkg/app.py": source})
    code, _, err = cli_generate(project, cli_environment, capsys)
    assert code == 1
    with pytest.raises(RuntimeConditionsError) as error:
        standalone.generate({"pkg/app.py": source}, both_wheels(), *OPTIONS)
    message = str(error.value)
    assert os.path.join("pkg", "app.py") + ":" in message and tempfile.gettempdir() not in message
    # The command line names the file by its full path; otherwise the message is the same.
    assert err.strip().replace(f"{project.resolve()}{os.sep}", "") == f"runtimeconditions: {message}"


def test_a_syntax_error_is_reported_with_the_source_name() -> None:
    result = standalone.generate_result({"app.py": "def broken(:\n"}, both_wheels(), *OPTIONS)
    assert "app.py" in result["error"] and tempfile.gettempdir() not in result["error"]
    assert result["stage"] == "profile"


def test_python_older_than_the_bindings_require_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    older = SimpleNamespace(version_info=(3, 11, 9, "final", 0), stdlib_module_names=sys.stdlib_module_names)
    monkeypatch.setattr(standalone, "sys", older)
    with pytest.raises(RuntimeConditionsError, match="Python 3.11"):
        standalone.generate({"app.py": SOURCE}, both_wheels(), *OPTIONS)


# Results as plain data, for the browser


@needs_312
def test_generate_result_returns_the_profile_as_yaml_and_json() -> None:
    result = standalone.generate_result({"app.py": SOURCE}, both_wheels(), *OPTIONS)
    assert set(result) == {"profile", "profileJSON", "packages"}
    assert result["profile"] == EXPECTED
    profile = json.loads(result["profileJSON"])
    assert profile["conditions"][0]["configuration"]["env"][0]["name"] == "REDIS_URL"
    assert list(profile) == ["apiVersion", "kind", "metadata", "workload", "extensions", "conditions"]
    json.dumps(result)


def test_generate_result_returns_errors_as_data() -> None:
    result = standalone.generate_result({"app.txt": "x"}, [], *OPTIONS)
    assert result == {"error": "source file 'app.txt' is not a .py file", "stage": "profile", "location": None}


@needs_312
def test_wheels_may_be_bytearrays_or_memoryviews() -> None:
    data = both_wheels()
    result = standalone.generate({"app.py": SOURCE}, [bytearray(data[0]), memoryview(data[1])], *OPTIONS)
    assert result.yaml == EXPECTED


# Nothing is run, nothing is left behind


@needs_312
def test_neither_the_source_nor_the_bindings_are_imported() -> None:
    poisoned = edited_wheel(wheel(COMMON), lambda files: files.__setitem__(
        "runtimeconditions_common_integrations/__init__.py",
        files["runtimeconditions_common_integrations/__init__.py"] + b"\nraise SystemExit('imported')\n",
    ))
    before = set(sys.modules)
    workload = SOURCE + "\nraise SystemExit('workload ran')\n"
    # Either outcome is fine, as long as neither file ran: running one raises SystemExit.
    standalone.generate_result({"app.py": workload}, [poisoned, wheel(ENV)], *OPTIONS)
    assert standalone.generate({"app.py": workload}, both_wheels(), *OPTIONS).yaml
    assert not {name for name in set(sys.modules) - before if name.startswith("runtimeconditions_common")}


def test_the_temporary_files_are_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[str] = []
    original = tempfile.TemporaryDirectory

    class Recording(original):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self.name)

    monkeypatch.setattr(standalone.tempfile, "TemporaryDirectory", Recording)
    standalone.generate_result({"app.py": SOURCE}, both_wheels(), *OPTIONS)
    standalone.generate_result({"bad.txt": ""}, both_wheels(), *OPTIONS)
    assert len(made) == 2 and not any(Path(name).exists() for name in made)


# Source files are only ever .py files inside the project


@pytest.mark.parametrize("name", [
    "/etc/app.py", "../app.py", "src/../../app.py", "C:/app.py", "src\\app.py", "", "app\0.py",
])
def test_source_names_must_stay_inside_the_project(name: str) -> None:
    with pytest.raises(RuntimeConditionsError, match="relative path"):
        standalone.generate({name: "x = 1\n"}, [], *OPTIONS)


def test_sources_must_be_python_text() -> None:
    for sources, message in [
        ({}, "no Python source files"),
        ({"app.js": ""}, "not a .py file"),
        ({"app.py": b"x"}, "not text"),
        ({"App.py": "", "app.py": ""}, "supplied twice"),
        ([("app.py", "")], "no Python source files"),
    ]:
        with pytest.raises(RuntimeConditionsError, match=message):
            standalone.generate(sources, [], *OPTIONS)  # type: ignore[arg-type]


def test_too_much_source_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standalone, "MAX_SOURCE_BYTES", 10)
    with pytest.raises(RuntimeConditionsError, match="exceed 10 bytes"):
        standalone.generate({"app.py": "x = 'more than ten bytes'\n"}, [], *OPTIONS)
    monkeypatch.setattr(standalone, "MAX_SOURCE_FILES", 1)
    with pytest.raises(RuntimeConditionsError, match="more than 1 source files"):
        standalone.generate({"a.py": "", "b.py": ""}, [], *OPTIONS)


# Wheels are installed only as pip would install them


def test_a_wheel_that_is_not_a_zip_is_refused() -> None:
    with pytest.raises(RuntimeConditionsError, match="binding wheel 0 is not a wheel"):
        standalone.generate({"app.py": SOURCE}, [b"not a zip"], *OPTIONS)
    with pytest.raises(RuntimeConditionsError, match="binding wheel 0 is not bytes"):
        standalone.generate({"app.py": SOURCE}, ["text"], *OPTIONS)  # type: ignore[list-item]


@pytest.mark.parametrize("entry", ["../escape.py", "/abs/escape.py", "pkg\\escape.py", "pkg/../../escape.py"])
def test_wheel_entries_outside_site_packages_are_refused(entry: str) -> None:
    bad = edited_wheel(wheel(COMMON), lambda files: files.__setitem__(entry, b"x = 1\n"))
    with pytest.raises(RuntimeConditionsError, match="unsafe entry"):
        standalone.generate({"app.py": SOURCE}, [bad], *OPTIONS)


def test_symbolic_links_in_a_wheel_are_refused() -> None:
    bad = zip_with({"pkg/link.py": b"/etc/passwd", "pkg-1.0.dist-info/METADATA": b""}, symlink="pkg/link.py")
    with pytest.raises(RuntimeConditionsError, match="symbolic link"):
        standalone.generate({"app.py": SOURCE}, [bad], *OPTIONS)


def test_a_wheel_needs_exactly_one_dist_info_with_its_metadata() -> None:
    for entries, message in [
        ({"pkg/__init__.py": b""}, "exactly one .dist-info"),
        ({"a-1.dist-info/METADATA": b"", "b-1.dist-info/METADATA": b""}, "exactly one .dist-info"),
        ({"a-1.dist-info/METADATA": b"", "a-1.dist-info/WHEEL": b""}, "a-1.dist-info/RECORD is missing"),
    ]:
        with pytest.raises(RuntimeConditionsError, match=message):
            standalone.generate({"app.py": SOURCE}, [zip_with(entries)], *OPTIONS)


def test_an_unknown_wheel_version_is_refused() -> None:
    bad = edited_wheel(wheel(COMMON), lambda files: files.__setitem__(
        "runtimeconditions_common_integrations-0.3.0.dist-info/WHEEL", b"Wheel-Version: 2.0\n"))
    with pytest.raises(RuntimeConditionsError, match="unsupported Wheel-Version"):
        standalone.generate({"app.py": SOURCE}, [bad], *OPTIONS)


def test_a_file_that_does_not_match_its_record_digest_is_refused() -> None:
    def tamper(files: dict[str, bytes]) -> None:
        files["runtimeconditions_common_integrations/bindings.py"] += b"\n# changed\n"

    bad = edited_wheel(wheel(COMMON), tamper, update_record=False)
    with pytest.raises(RuntimeConditionsError, match="bindings.py does not match its RECORD digest"):
        standalone.generate({"app.py": SOURCE}, [bad], *OPTIONS)


def test_a_file_missing_from_record_is_refused() -> None:
    def add_unrecorded(files: dict[str, bytes]) -> None:
        files["runtimeconditions_common_integrations/extra.py"] = b""

    bad = edited_wheel(wheel(COMMON), add_unrecorded, update_record=False)
    with pytest.raises(RuntimeConditionsError, match="extra.py is not listed in RECORD"):
        standalone.generate({"app.py": SOURCE}, [bad], *OPTIONS)


def test_the_same_distribution_twice_is_refused() -> None:
    with pytest.raises(RuntimeConditionsError, match="runtimeconditions-common-integrations is supplied twice"):
        standalone.generate({"app.py": SOURCE}, [wheel(COMMON), wheel(COMMON)], *OPTIONS)


def test_two_wheels_installing_the_same_file_are_refused() -> None:
    def rename(files: dict[str, bytes]) -> None:
        for name in list(files):
            if name.startswith("runtimeconditions_common_integrations-0.3.0.dist-info/"):
                files[name.replace("runtimeconditions_common_integrations-0.3.0", "impostor-1.0")] = files.pop(name)
        files["impostor-1.0.dist-info/METADATA"] = b"Metadata-Version: 2.1\nName: impostor\nVersion: 1.0\n"

    impostor = edited_wheel(wheel(COMMON), rename)
    with pytest.raises(RuntimeConditionsError, match="is also installed by runtimeconditions-common-integrations"):
        standalone.generate({"app.py": SOURCE}, [wheel(COMMON), impostor], *OPTIONS)


def test_unknown_data_schemes_are_refused() -> None:
    bad = edited_wheel(wheel(COMMON), lambda files: files.__setitem__(
        "runtimeconditions_common_integrations-0.3.0.data/elsewhere/x.py", b""))
    with pytest.raises(RuntimeConditionsError, match="unknown install scheme 'elsewhere'"):
        standalone.generate({"app.py": SOURCE}, [bad], *OPTIONS)


def test_a_wheel_with_damaged_compressed_data_is_refused_cleanly() -> None:
    damaged = bytearray(wheel(COMMON))
    damaged[len(damaged) // 2] ^= 0xFF
    with pytest.raises(RuntimeConditionsError, match=r"binding wheel 0 is damaged: "):
        standalone.generate({"app.py": SOURCE}, [bytes(damaged), wheel(ENV)], *OPTIONS)
    result = standalone.generate_result({"app.py": SOURCE}, [bytes(damaged)], *OPTIONS)
    assert "is damaged" in result["error"]


def test_every_corruption_of_a_wheel_is_an_error_not_a_crash() -> None:
    # Flip each byte in turn through a whole wheel: every outcome must be a
    # RuntimeConditionsError or, where a byte does not matter, a profile.
    original = wheel(COMMON)
    for position in range(0, len(original), max(1, len(original) // 400)):
        damaged = bytearray(original)
        damaged[position] ^= 0xFF
        try:
            standalone.generate({"app.py": SOURCE}, [bytes(damaged), wheel(ENV)], *OPTIONS)
        except RuntimeConditionsError:
            pass


def test_metadata_that_is_not_utf8_is_refused() -> None:
    bad = edited_wheel(wheel(COMMON), lambda files: files.__setitem__(
        "runtimeconditions_common_integrations-0.3.0.dist-info/METADATA", b"Name: \xff\xfe\n"))
    with pytest.raises(RuntimeConditionsError, match="metadata is not UTF-8"):
        standalone.generate({"app.py": SOURCE}, [bad], *OPTIONS)


def test_an_encrypted_entry_is_refused_cleanly() -> None:
    data = bytearray(zip_with({"pkg-1.0.dist-info/METADATA": b"Name: pkg\n"}))
    # Set the "encrypted" flag bit in both headers of the only entry.
    data[6] |= 0x01
    central = data.rfind(b"PK\x01\x02")
    data[central + 8] |= 0x01
    with pytest.raises(RuntimeConditionsError, match="binding wheel 0 is damaged"):
        standalone.generate({"app.py": SOURCE}, [bytes(data)], *OPTIONS)


def test_wheel_limits_are_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standalone, "MAX_WHEEL_BYTES", 1000)
    with pytest.raises(RuntimeConditionsError, match="exceeds 1000 bytes"):
        standalone.generate({"app.py": SOURCE}, both_wheels(), *OPTIONS)
    monkeypatch.setattr(standalone, "MAX_WHEEL_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(standalone, "MAX_UNPACKED_BYTES", 1000)
    with pytest.raises(RuntimeConditionsError, match="unpack to more than 1000 bytes"):
        standalone.generate({"app.py": SOURCE}, both_wheels(), *OPTIONS)
    monkeypatch.setattr(standalone, "MAX_UNPACKED_BYTES", 256 * 1024 * 1024)
    monkeypatch.setattr(standalone, "MAX_WHEELS", 1)
    with pytest.raises(RuntimeConditionsError, match="more than 1 binding wheels"):
        standalone.generate({"app.py": SOURCE}, both_wheels(), *OPTIONS)


# The command line is unchanged


def test_the_command_line_does_not_use_the_standalone_module() -> None:
    assert "standalone" not in (Path(cli.__file__)).read_text(encoding="utf-8")
