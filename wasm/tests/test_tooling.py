"""Tests for wasm/build.py and wasm/release.py. No network.

Run: python -m pytest wasm/tests
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

WASM = Path(__file__).resolve().parents[1]


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"rc_wasm_{name}", WASM / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


build = load("build")
release = load("release")


def make_wheel(path: Path, name: str, version: str, requires: list[str] = ()) -> Path:
    wheel = path / f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        info = f"{name.replace('-', '_')}-{version}.dist-info"
        metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\nLicense-Expression: MIT\n"
        metadata += "".join(f"Requires-Dist: {item}\n" for item in requires)
        archive.writestr(f"{info}/METADATA", metadata)
        archive.writestr(f"{info}/top_level.txt", name.replace("-", "_") + "\n")
        archive.writestr(f"{name.replace('-', '_')}/__init__.py", "")
    return wheel


# build.py


def test_fetch_refuses_a_download_that_does_not_match_its_pin(tmp_path: Path) -> None:
    source = tmp_path / "pyodide-core.tar.bz2"
    source.write_bytes(b"not the release")
    cache = tmp_path / "cache"
    cache.mkdir()
    with pytest.raises(SystemExit, match="has SHA-256"):
        build.fetch(source.as_uri(), "0" * 64, cache)
    assert not list(cache.iterdir()), "a mismatching download must not stay in the cache"
    good = hashlib.sha256(b"not the release").hexdigest()
    assert build.fetch(source.as_uri(), good, cache).read_bytes() == b"not the release"
    source.unlink()
    assert build.fetch(source.as_uri(), good, cache).name == source.name, "a verified cached copy is reused"


def test_closure_follows_the_lock_file_and_refuses_unsupported_packages() -> None:
    packages = {
        "a": {"name": "a", "depends": ["b_c"], "package_type": "package"},
        "b-c": {"name": "b_c", "depends": [], "package_type": "package"},
        "lib": {"name": "lib", "depends": [], "package_type": "shared_library"},
    }
    assert build.closure(["a"], packages) == ["a", "b-c"]
    with pytest.raises(SystemExit, match="has no package missing"):
        build.closure(["missing"], packages)
    with pytest.raises(SystemExit, match="shared_library package"):
        build.closure(["lib"], packages)


def test_unpacking_packages_checks_each_against_the_lock_file(tmp_path: Path) -> None:
    full = tmp_path / "full.tar.bz2"
    with tarfile.open(full, "w:bz2") as archive:
        for name, data in (("pyodide/a-1.0-py3-none-any.whl", b"a"), ("pyodide/b-1.0-py3-none-any.whl", b"b")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    output = tmp_path / "out"
    output.mkdir()
    entry = {"file_name": "a-1.0-py3-none-any.whl", "sha256": hashlib.sha256(b"a").hexdigest()}
    build.unpack_packages(full, [entry], output)
    assert (output / entry["file_name"]).read_bytes() == b"a"
    with pytest.raises(SystemExit, match="does not match its SHA-256"):
        build.unpack_packages(full, [{"file_name": "b-1.0-py3-none-any.whl", "sha256": "0" * 64}], output)
    with pytest.raises(SystemExit, match="lacks pyodide/c-1.0-py3-none-any.whl"):
        build.unpack_packages(full, [{"file_name": "c-1.0-py3-none-any.whl", "sha256": "0" * 64}], output)


def test_extract_refuses_links_in_the_release(tmp_path: Path) -> None:
    core = tmp_path / "core.tar.bz2"
    with tarfile.open(core, "w:bz2") as archive:
        link = tarfile.TarInfo("pyodide/pyodide.mjs")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
    with tarfile.open(core) as archive, pytest.raises(SystemExit, match="not a regular file"):
        build.extract(archive, "pyodide/pyodide.mjs", tmp_path / "pyodide.mjs")


def test_wheel_metadata_and_lock_entries(tmp_path: Path) -> None:
    wheel = make_wheel(tmp_path, "runtimeconditions-profiler", "1.2.3", ["PyYAML>=6.0", 'tomli; python_version < "3.11"'])
    metadata = build.wheel_metadata(wheel)
    assert metadata["name"] == "runtimeconditions-profiler"
    assert metadata["requires_dist"] == ["PyYAML>=6.0", 'tomli; python_version < "3.11"']
    assert metadata["imports"] == ["runtimeconditions_profiler"]
    assert metadata["license"] == "MIT"
    entry = build.lock_entry(wheel, depends=["pyyaml"])
    assert entry == {
        "name": "runtimeconditions-profiler", "version": "1.2.3", "file_name": wheel.name, "install_dir": "site",
        "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(), "package_type": "package",
        "imports": ["runtimeconditions_profiler"], "depends": ["pyyaml"], "unvendored_tests": False, "tool": {},
    }


def test_the_marker_environment_is_pyodides() -> None:
    environment = build.marker_environment({"info": {"python": "3.14.2"}})
    from packaging.markers import Marker

    assert Marker('sys_platform == "emscripten" and python_version >= "3.14"').evaluate(environment)
    assert not Marker('python_version < "3.11"').evaluate(environment)


def test_the_pinned_pyodide_release_is_consistent() -> None:
    assert build.PYODIDE_CORE == f"pyodide-core-{build.PYODIDE_VERSION}.tar.bz2"
    assert all(len(value) == 64 for value in (build.PYODIDE_CORE_SHA256, build.PYODIDE_FULL_SHA256))
    assert set(build.WEB_FILES) <= {path.name for path in (WASM / "web").iterdir()}


# release.py


def bundle(tmp_path: Path, version: str = "1.2.3") -> Path:
    folder = tmp_path / "bundle"
    folder.mkdir(parents=True)
    (folder / "bundle.json").write_text(json.dumps({"profiler": version}))
    (folder / "pyodide.asm.wasm").write_bytes(b"\0asm")
    return folder


def test_package_writes_a_flat_archive_and_its_checksum(tmp_path: Path) -> None:
    archive, checksums = release.package(bundle(tmp_path), "1.2.3", tmp_path / "out")
    assert archive.name == "runtimeconditions-profiler-1.2.3-wasm.tgz"
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        assert sorted(member.name for member in members) == ["README.md", "bundle.json", "pyodide.asm.wasm"]
        assert all(member.isfile() and member.mode == 0o644 and member.uid == 0 for member in members)
    assert checksums.read_text() == f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n"
    assert release.verified_assets(tmp_path / "out") == [archive, checksums]


def test_package_refuses_a_bundle_of_another_version_or_with_folders(tmp_path: Path) -> None:
    folder = bundle(tmp_path)
    with pytest.raises(ValueError, match="holds profiler 1.2.3, not 2.0.0"):
        release.package(folder, "2.0.0", tmp_path / "out")
    (folder / "nested").mkdir()
    with pytest.raises(ValueError, match="only hold plain files"):
        release.package(folder, "1.2.3", tmp_path / "out")


def test_verified_assets_catches_a_changed_archive(tmp_path: Path) -> None:
    archive, _ = release.package(bundle(tmp_path), "1.2.3", tmp_path / "out")
    archive.write_bytes(archive.read_bytes() + b"x")
    with pytest.raises(ValueError, match="checksum mismatch"):
        release.verified_assets(tmp_path / "out")


class FakeGitHub:
    def __init__(self, release_info: dict, stored: dict[str, bytes]) -> None:
        self.release = release_info
        self.stored = stored
        self.uploaded: list[str] = []

    def __call__(self, *args: str) -> str:
        if args[0] == "api":
            return json.dumps(self.release)
        if args[:2] == ("release", "download"):
            name = args[args.index("--pattern") + 1]
            Path(args[args.index("--dir") + 1], name).write_bytes(self.stored[name])
            return ""
        if args[:2] == ("release", "upload"):
            self.uploaded += [Path(item).name for item in args[3:] if Path(item).is_file()]
            return ""
        raise AssertionError(args)


def attach_with(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, release_info: dict, stored: dict[str, bytes], tag: str = "v1.2.3"):
    release.package(bundle(tmp_path), "1.2.3", tmp_path / "out")
    github = FakeGitHub(release_info, stored)
    monkeypatch.setattr(release, "checked_gh", github)
    monkeypatch.setattr(release, "verify_remote_tag", lambda *args: None)
    return github, release.attach(tmp_path / "out", "runtimeconditions/python-rc-profiler", tag, "abc")


def test_attach_uploads_only_what_the_release_lacks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    github, added = attach_with(monkeypatch, tmp_path, {"draft": False, "assets": [{"name": "SHA256SUMS"}]}, {})
    assert added == github.uploaded == ["runtimeconditions-profiler-1.2.3-wasm.tgz", "WASM-SHA256SUMS"]


def test_attach_confirms_existing_assets_and_never_replaces_them(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    names = ["runtimeconditions-profiler-1.2.3-wasm.tgz", "WASM-SHA256SUMS"]
    folder = tmp_path / "same"
    folder.mkdir()
    archive, checksums = release.package(bundle(folder), "1.2.3", folder / "out")
    stored = {archive.name: archive.read_bytes(), checksums.name: checksums.read_bytes()}
    github = FakeGitHub({"draft": False, "assets": [{"name": name} for name in names]}, stored)
    monkeypatch.setattr(release, "checked_gh", github)
    monkeypatch.setattr(release, "verify_remote_tag", lambda *args: None)
    assert release.attach(folder / "out", "o/r", "v1.2.3", "abc") == [] and github.uploaded == []
    stored[archive.name] = b"different"
    with pytest.raises(ValueError, match="never overwritten"):
        release.attach(folder / "out", "o/r", "v1.2.3", "abc")


def test_attach_refuses_a_draft_or_another_tag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="still a draft"):
        attach_with(monkeypatch, tmp_path, {"draft": True, "assets": []}, {})
    with pytest.raises(ValueError, match="is not the archive of v2.0.0"):
        attach_with(monkeypatch, tmp_path / "other", {"draft": False, "assets": []}, {}, tag="v2.0.0")
