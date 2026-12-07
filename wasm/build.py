#!/usr/bin/env python3
"""Build the profiler's WebAssembly bundle.

    python wasm/build.py --output DIR [--wheel PATH] [--cache DIR]

The profiler runs in a web page on Pyodide, CPython compiled to WebAssembly.
The bundle is one flat folder holding Pyodide, the packages the profiler needs,
the profiler wheel and the JavaScript that runs it, so a page can load it from
one place with nothing fetched from anywhere else. Every file is verified:

- Pyodide's core files come from its GitHub release, checked against
  PYODIDE_CORE_SHA256.
- Package wheels come from Pyodide's full release, each checked against the
  SHA-256 that the core's pyodide-lock.json records for it.
- Packages Pyodide lacks come from PyPI through requirements/wasm.txt, with
  pip's --require-hashes.
- The profiler wheel is --wheel, such as the exact wheel of a release, or is
  built from this checkout. Every requirement it declares must be met by the
  version bundled, or the build stops.

The bundle's pyodide-lock.json lists only the bundled packages, so Pyodide can
never fetch a package from anywhere else. Downloads are kept in --cache.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from email.parser import HeaderParser
from pathlib import Path

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

HERE = Path(__file__).resolve().parent
REPOSITORY = HERE.parent
PYODIDE_VERSION = "314.0.8"
PYODIDE_RELEASE = f"https://github.com/pyodide/pyodide/releases/download/{PYODIDE_VERSION}/"
PYODIDE_CORE = f"pyodide-core-{PYODIDE_VERSION}.tar.bz2"
PYODIDE_CORE_SHA256 = "ff3e5f9d9bc8e98ff30b99515535fc24d375994f47a978c61975d653e162ca37"
PYODIDE_FULL = f"pyodide-{PYODIDE_VERSION}.tar.bz2"
PYODIDE_FULL_SHA256 = "ce4ac9b450c22b1cee278ddda7c12ee5b83acb1f967d0675fff189be6739e574"
# The runtime files a page loads. pyodide-lock.json is written anew.
CORE_FILES = ("pyodide.mjs", "pyodide.asm.mjs", "pyodide.asm.wasm", "python_stdlib.zip")
WEB_FILES = ("profiler.js", "worker.js", "resolve.py", "glue.py")
PROFILER = "runtimeconditions-profiler"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output", type=Path, required=True, help="a new or empty folder for the bundle")
    parser.add_argument("--wheel", type=Path, help="the profiler wheel to bundle; built from this checkout if left out")
    parser.add_argument("--cache", type=Path, default=Path(os.environ.get("RC_WASM_CACHE", Path.home() / ".cache" / "rc-profiler-wasm")),
                        help="where downloads are kept between builds (default: $RC_WASM_CACHE or ~/.cache/rc-profiler-wasm)")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        raise SystemExit(f"build: {output} is not empty")
    output.mkdir(parents=True, exist_ok=True)
    args.cache.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="rc-wasm-build-") as temporary:
        work = Path(temporary)
        core = fetch(PYODIDE_RELEASE + PYODIDE_CORE, PYODIDE_CORE_SHA256, args.cache)
        lock = unpack_core(core, output)
        python = Version(lock["info"]["python"])
        wheel = args.wheel.resolve() if args.wheel else build_wheel(work)
        profiler = wheel_metadata(wheel)
        if profiler["name"] != PROFILER:
            raise SystemExit(f"build: {wheel.name} is {profiler['name']}, not {PROFILER}")
        if not SpecifierSet(profiler["requires_python"] or ">=0").contains(python):
            raise SystemExit(f"build: {PROFILER} requires Python {profiler['requires_python']}, Pyodide has {python}")

        packages = {canonicalize_name(name): entry for name, entry in lock["packages"].items()}
        # Pyodide finds packages by their key in the lock file, so the bundle keeps those keys.
        keys = {canonicalize_name(name): name for name in lock["packages"]}
        environment = marker_environment(lock)
        wanted: dict[str, Requirement] = {}
        for text in profiler["requires_dist"]:
            requirement = Requirement(text)
            if requirement.marker is None or requirement.marker.evaluate(environment):
                wanted[canonicalize_name(requirement.name)] = requirement
        from_pyodide = closure([name for name in wanted if name in packages], packages)
        from_pypi = download_pypi(work, python)
        missing = sorted(name for name in wanted if name not in packages and name not in from_pypi)
        if missing:
            raise SystemExit(f"build: no bundled package provides {', '.join(missing)}; add it to requirements/wasm.txt")
        bundled_versions = {name: packages[name]["version"] for name in from_pyodide}
        bundled_versions.update({name: item["version"] for name, item in from_pypi.items()})
        for name, requirement in wanted.items():
            if not requirement.specifier.contains(bundled_versions[name], prereleases=True):
                raise SystemExit(f"build: {PROFILER} requires {requirement}, but the bundle has {name} {bundled_versions[name]}")

        full = fetch(PYODIDE_RELEASE + PYODIDE_FULL, PYODIDE_FULL_SHA256, args.cache)
        unpack_packages(full, [packages[name] for name in from_pyodide], output)
        entries = {keys[name]: packages[name] for name in from_pyodide}
        for name, item in sorted(from_pypi.items()):
            shutil.copyfile(item["path"], output / item["path"].name)
            entries[name] = lock_entry(output / item["path"].name, depends=[])
        shutil.copyfile(wheel, output / wheel.name)
        entries[PROFILER] = lock_entry(output / wheel.name, depends=sorted(
            keys[name] if name in packages else name for name in wanted))
        (output / "pyodide-lock.json").write_text(
            json.dumps({"info": lock["info"], "packages": dict(sorted(entries.items()))}, indent=2) + "\n", encoding="utf-8")

        for name in WEB_FILES:
            shutil.copyfile(HERE / "web" / name, output / name)
        notices(output, entries, lock)
        (output / "bundle.json").write_text(json.dumps({
            "profiler": profiler["version"],
            "pyodide": PYODIDE_VERSION,
            "python": str(python),
            "packages": {key: entry["version"] for key, entry in sorted(entries.items())},
        }, indent=2) + "\n", encoding="utf-8")

    total = sum(path.stat().st_size for path in output.iterdir())
    print(f"Built the WebAssembly bundle of {PROFILER} {profiler['version']} in {output}: "
          f"Pyodide {PYODIDE_VERSION} (Python {python}), {len(entries)} packages, {total / 1048576:.1f} MB")
    return 0


def fetch(url: str, sha256: str, cache: Path) -> Path:
    """A download, verified against sha256 and kept in cache."""
    path = cache / url.rsplit("/", 1)[1]
    if not path.is_file() or digest(path) != sha256:
        print(f"Downloading {url}", flush=True)
        partial = path.with_suffix(path.suffix + ".partial")
        request = urllib.request.Request(url, headers={"User-Agent": "runtimeconditions-profiler-wasm-build"})
        with urllib.request.urlopen(request, timeout=600) as response, partial.open("wb") as stream:
            shutil.copyfileobj(response, stream, 1 << 20)
        actual = digest(partial)
        if actual != sha256:
            partial.unlink()
            raise SystemExit(f"build: {url} has SHA-256 {actual}, expected {sha256}")
        partial.replace(path)
    return path


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def unpack_core(core: Path, output: Path) -> dict:
    with tarfile.open(core, "r:bz2") as archive:
        for name in CORE_FILES:
            extract(archive, f"pyodide/{name}", output / name)
        member = archive.extractfile(archive.getmember("pyodide/pyodide-lock.json"))
        return json.load(member)


def extract(archive: tarfile.TarFile, member: str, destination: Path) -> None:
    info = archive.getmember(member)
    if not info.isfile():
        raise SystemExit(f"build: {member} in the Pyodide release is not a regular file")
    with archive.extractfile(info) as source, destination.open("wb") as target:
        shutil.copyfileobj(source, target)
    destination.chmod(0o644)


def unpack_packages(full: Path, entries: list[dict], output: Path) -> None:
    wanted = {f"pyodide/{entry['file_name']}": entry for entry in entries}
    found = set()
    with tarfile.open(full, "r:bz2") as archive:
        for info in archive:
            entry = wanted.get(info.name)
            if entry is None:
                continue
            destination = output / entry["file_name"]
            extract(archive, info.name, destination)
            if digest(destination) != entry["sha256"]:
                raise SystemExit(f"build: {entry['file_name']} does not match its SHA-256 in pyodide-lock.json")
            found.add(info.name)
            if found == set(wanted):
                break
    if found != set(wanted):
        raise SystemExit(f"build: the Pyodide release lacks {', '.join(sorted(set(wanted) - found))}")


def closure(roots: list[str], packages: dict[str, dict]) -> list[str]:
    """The packages roots need, following the dependencies pyodide-lock.json records."""
    seen: list[str] = []
    pending = list(roots)
    while pending:
        name = canonicalize_name(pending.pop(0))
        if name in seen:
            continue
        if name not in packages:
            raise SystemExit(f"build: pyodide-lock.json has no package {name}")
        entry = packages[name]
        if entry.get("package_type", "package") != "package" or entry.get("shared_library"):
            raise SystemExit(f"build: {name} is a {entry.get('package_type')} package, which the bundle does not support")
        seen.append(name)
        pending.extend(entry.get("depends", []))
    return sorted(seen)


def marker_environment(lock: dict) -> dict[str, str]:
    """The environment markers of Pyodide's Python, for the profiler's requirements."""
    python = Version(lock["info"]["python"])
    return {
        "implementation_name": "cpython", "implementation_version": str(python),
        "os_name": "posix", "platform_machine": "wasm32", "platform_python_implementation": "CPython",
        "platform_release": "", "platform_system": "Emscripten", "platform_version": "",
        "python_full_version": str(python), "python_version": f"{python.major}.{python.minor}",
        "sys_platform": "emscripten", "extra": "",
    }


def build_wheel(work: Path) -> Path:
    destination = work / "profiler-wheel"
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--disable-pip-version-check", "-q",
                    "-w", str(destination), str(REPOSITORY)], check=True)
    wheels = list(destination.glob("runtimeconditions_profiler-*.whl"))
    if len(wheels) != 1:
        raise SystemExit("build: building the profiler wheel gave no single wheel")
    return wheels[0]


def wheel_metadata(path: Path) -> dict:
    with zipfile.ZipFile(path) as archive:
        name = next((item for item in archive.namelist() if item.endswith(".dist-info/METADATA") and item.count("/") == 1), None)
        if name is None:
            raise SystemExit(f"build: {path.name} has no METADATA")
        top_level = next((item for item in archive.namelist() if item.endswith(".dist-info/top_level.txt") and item.count("/") == 1), None)
        metadata = HeaderParser().parsestr(archive.read(name).decode("utf-8"))
        imports = archive.read(top_level).decode("utf-8").split() if top_level else sorted({
            item.split("/", 1)[0] for item in archive.namelist()
            if "/" in item and not item.split("/", 1)[0].endswith((".dist-info", ".data"))})
    return {
        "name": canonicalize_name(metadata["Name"]),
        "version": metadata["Version"],
        "requires_dist": metadata.get_all("Requires-Dist") or [],
        "requires_python": metadata.get("Requires-Python", ""),
        "imports": imports,
        "license": metadata.get("License-Expression") or metadata.get("License") or "; ".join(
            item.split(" :: ")[-1] for item in metadata.get_all("Classifier") or [] if item.startswith("License ::")),
        "home": metadata.get("Home-page") or next(
            (item.split(", ", 1)[1] for item in metadata.get_all("Project-URL") or [] if ", " in item), ""),
    }


def download_pypi(work: Path, python: Version) -> dict[str, dict]:
    destination = work / "pypi"
    subprocess.run([
        sys.executable, "-m", "pip", "download", "--disable-pip-version-check", "-q", "--no-deps",
        "--require-hashes", "--only-binary=:all:", "--implementation", "py", "--abi", "none",
        "--platform", "any", "--python-version", f"{python.major}.{python.minor}",
        "-r", str(REPOSITORY / "requirements" / "wasm.txt"), "-d", str(destination),
    ], check=True)
    found: dict[str, dict] = {}
    for path in sorted(destination.glob("*.whl")):
        name, version, _, tags = parse_wheel_filename(path.name)
        if not all(tag.abi == "none" and tag.platform == "any" for tag in tags):
            raise SystemExit(f"build: {path.name} from requirements/wasm.txt is not a pure Python wheel")
        found[canonicalize_name(name)] = {"path": path, "version": str(version)}
    return found


def lock_entry(path: Path, depends: list[str]) -> dict:
    metadata = wheel_metadata(path)
    return {
        "name": metadata["name"],
        "version": metadata["version"],
        "file_name": path.name,
        "install_dir": "site",
        "sha256": digest(path),
        "package_type": "package",
        "imports": metadata["imports"],
        "depends": depends,
        "unvendored_tests": False,
        "tool": {},
    }


def notices(output: Path, entries: dict[str, dict], lock: dict) -> None:
    lines = [
        "# Third-party software in this bundle",
        "",
        f"This bundle runs the profiler on [Pyodide](https://github.com/pyodide/pyodide) {PYODIDE_VERSION},",
        f"which is CPython {lock['info']['python']} compiled to WebAssembly. Pyodide is under the Mozilla",
        "Public License 2.0, and CPython under the Python Software Foundation License; their sources are",
        "at https://github.com/pyodide/pyodide and https://github.com/python/cpython.",
        "",
        "| Package | Version | License | Project |",
        "| --- | --- | --- | --- |",
    ]
    for entry in sorted(entries.values(), key=lambda item: item["name"]):
        metadata = wheel_metadata(output / entry["file_name"])
        lines.append(f"| {entry['name']} | {entry['version']} | {metadata['license'] or 'see the project'} | {metadata['home']} |")
    (output / "THIRD-PARTY-NOTICES.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
