"""Generate a profile from source text and binding wheels, without a workload
environment or project directory.

The command line reads a workload's project directory and the binding
distributions installed in its Python environment. Where neither exists, such
as the profiler's WebAssembly build in a web page, this module stands in for
both. It writes the given source files into a temporary project directory and
unpacks the given binding wheels into a temporary module search path, as pip
installs them. Then it runs the same discovery, verification, extraction and
validation as ``generate``, so the same source and bindings give the same
profile. Nothing from the sources or the wheels is imported or run.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from email.parser import HeaderParser
from pathlib import Path, PurePosixPath
from typing import Any

from packaging.utils import canonicalize_name

from .errors import RuntimeConditionsError
from .profile.generated import GeneratedBindingExtractor
from .profile.semantic import GeneratedProfileValidator
from .profile.writer import ProfileYamlWriter
from .project.environment import PythonEnvironment
from .project.installed import InstalledBindingDiscovery, _source_imports
from .project.verify import InstalledBindingVerifier
from .source.python import workload_source_files

MAX_SOURCE_FILES = 1000
MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_WHEELS = 100
MAX_WHEEL_BYTES = 64 * 1024 * 1024
MAX_UNPACKED_BYTES = 256 * 1024 * 1024
# How the environment is named in messages, where the command line names an interpreter.
SUPPLIED_WHEELS = "the supplied binding wheels"


@dataclass(frozen=True)
class StandaloneProfile:
    """A validated profile and the binding packages it was verified with."""

    profile: dict[str, Any]
    yaml: str
    packages: tuple[dict[str, Any], ...]


def generate(
    sources: Mapping[str, str],
    wheels: Iterable[bytes],
    name: str,
    workload_uri: str,
    workload_version: str | None = None,
) -> StandaloneProfile:
    """Generate and validate a profile, as ``generate`` does for a project.

    sources maps each file's path in the project, such as ``app.py`` or
    ``src/orders/service.py``, to its text. Only ``.py`` files are allowed, and
    the same files are read as in a project directory. wheels holds one binding
    wheel per distribution: every binding the sources import and every binding
    those depend on. Raises RuntimeConditionsError when the profile cannot be
    generated; locations in errors are paths within sources.
    """
    with tempfile.TemporaryDirectory(prefix="rc-profiler-") as temporary:
        root = Path(temporary).resolve()
        project = root / "workload"
        site = root / "site-packages"
        try:
            _write_sources(project, sources)
            _install_wheels(site, wheels)
            environment = PythonEnvironment(SUPPLIED_WHEELS, tuple(sys.version_info[:3]), (str(site),))
            discovery = InstalledBindingDiscovery().discover(project, environment)
            if not discovery.packages:
                imported = sorted(set(_imported_roots(project)))
                raise RuntimeConditionsError(
                    "none of the supplied binding wheels provides a package the source imports"
                    + (f"; the source imports {', '.join(imported)}" if imported else "")
                )
            verified = InstalledBindingVerifier().verify(discovery)
            extracted = GeneratedBindingExtractor(verified).extract(project)
            profile = GeneratedProfileValidator(verified).build(extracted, name, workload_uri, workload_version)
            direct = {item.installed.distribution for item in verified.imported_packages}
            packages = tuple(
                {
                    "distribution": item.installed.distribution,
                    "direct": item.installed.distribution in direct,
                    "version": item.installed.version,
                    "importPackage": item.installed.import_package,
                    "extensionId": item.model["rootExtension"]["id"],
                    "extensionVersion": item.model["rootExtension"]["version"],
                    "modelSha256": item.model["metadata"]["semanticSha256"],
                }
                for item in verified.packages
            )
            return StandaloneProfile(profile, ProfileYamlWriter.write(profile), packages)
        except RuntimeConditionsError as exc:
            raise _relative_error(exc, project) from exc.__cause__


def generate_result(
    sources: Mapping[str, str],
    wheels: Iterable[bytes],
    name: str,
    workload_uri: str,
    workload_version: str | None = None,
) -> dict[str, Any]:
    """generate(), with the outcome as plain data for a JavaScript caller.

    Returns ``{"profile": yaml, "profileJSON": json, "packages": [...]}``, or
    ``{"error": message, "stage": stage, "location": location}`` when the
    profile cannot be generated. Only a fault in the profiler itself raises.
    """
    try:
        result = generate(sources, wheels, name, workload_uri, workload_version)
    except RuntimeConditionsError as exc:
        location = exc.location
        message = exc.args[0]
        return {
            "error": f"{location}: {message}" if location else message,
            "stage": exc.stage,
            "location": location,
        }
    return {
        "profile": result.yaml,
        "profileJSON": json.dumps(result.profile, ensure_ascii=False),
        "packages": list(result.packages),
    }


def _write_sources(project: Path, sources: Mapping[str, str]) -> None:
    if not isinstance(sources, Mapping) or not sources:
        raise RuntimeConditionsError("no Python source files were supplied")
    if len(sources) > MAX_SOURCE_FILES:
        raise RuntimeConditionsError(f"more than {MAX_SOURCE_FILES} source files were supplied")
    total = 0
    seen: set[str] = set()
    for name, text in sources.items():
        path = _safe_relative(name, "source file")
        if path.suffix != ".py":
            raise RuntimeConditionsError(f"source file {name!r} is not a .py file")
        if not isinstance(text, str):
            raise RuntimeConditionsError(f"source file {name!r} is not text")
        key = path.as_posix().casefold()
        if key in seen:
            raise RuntimeConditionsError(f"source file {name!r} is supplied twice")
        seen.add(key)
        data = text.encode("utf-8", errors="strict")
        total += len(data)
        if total > MAX_SOURCE_BYTES:
            raise RuntimeConditionsError(f"the source files exceed {MAX_SOURCE_BYTES} bytes")
        destination = project.joinpath(*path.parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)


def _safe_relative(name: object, kind: str) -> PurePosixPath:
    """A relative path that stays inside its folder on every platform."""
    if not isinstance(name, str) or not name or "\\" in name or "\0" in name:
        raise RuntimeConditionsError(f"{kind} name {name!r} is not a relative path")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts) or ":" in path.parts[0]:
        raise RuntimeConditionsError(f"{kind} name {name!r} is not a relative path inside its folder")
    return path


def _install_wheels(site: Path, wheels: Iterable[bytes]) -> None:
    """Unpack wheels as pip installs them into one site-packages folder."""
    site.mkdir(parents=True)
    owners: dict[str, str] = {}
    distributions: dict[str, str] = {}
    total = 0
    count = 0
    for index, data in enumerate(wheels):
        count += 1
        if count > MAX_WHEELS:
            raise RuntimeConditionsError(f"more than {MAX_WHEELS} binding wheels were supplied")
        if isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        if not isinstance(data, bytes):
            raise RuntimeConditionsError(f"binding wheel {index} is not bytes")
        if len(data) > MAX_WHEEL_BYTES:
            raise RuntimeConditionsError(f"binding wheel {index} exceeds {MAX_WHEEL_BYTES} bytes")
        label = f"binding wheel {index}"
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise RuntimeConditionsError(f"{label} is not a wheel: {exc}") from exc
        with archive:
            try:
                files = _wheel_files(archive, label)
            except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, ValueError) as exc:
                # A damaged entry only shows when it is read: a bad CRC, broken
                # compressed data, or an encrypted or unsupported entry.
                raise RuntimeConditionsError(f"{label} is damaged: {exc}") from exc
            dist_info = _dist_info(files, label)
            try:
                wheel_metadata = HeaderParser().parsestr(files[f"{dist_info}/WHEEL"].decode("utf-8"))
                metadata = HeaderParser().parsestr(files[f"{dist_info}/METADATA"].decode("utf-8"))
            except UnicodeError as exc:
                raise RuntimeConditionsError(f"{label}: {dist_info} metadata is not UTF-8") from exc
            if not wheel_metadata.get("Wheel-Version", "").startswith("1."):
                raise RuntimeConditionsError(f"{label}: unsupported Wheel-Version {wheel_metadata.get('Wheel-Version')!r}")
            distribution = metadata.get("Name") or ""
            label = f"binding wheel {index} ({distribution or dist_info})"
            key = canonicalize_name(distribution)
            if not distribution or not metadata.get("Version"):
                raise RuntimeConditionsError(f"{label}: METADATA has no Name or Version")
            if key in distributions:
                raise RuntimeConditionsError(f"{label}: {distribution} is supplied twice")
            distributions[key] = distribution
            installed = _installed_paths(files, dist_info, label)
            _check_record(files, dist_info, installed, label)
            for name, target in installed.items():
                if target in owners:
                    raise RuntimeConditionsError(f"{label}: {target} is also installed by {owners[target]}")
                owners[target] = distribution
                total += len(files[name])
                if total > MAX_UNPACKED_BYTES:
                    raise RuntimeConditionsError(f"the binding wheels unpack to more than {MAX_UNPACKED_BYTES} bytes")
                destination = site.joinpath(*PurePosixPath(target).parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(files[name])
            record = site.joinpath(*PurePosixPath(f"{dist_info}/RECORD").parts)
            record.write_text(_rewritten_record(files, dist_info, installed), encoding="utf-8")


def _wheel_files(archive: zipfile.ZipFile, label: str) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for info in archive.infolist():
        if info.is_dir():
            continue
        # The name as stored: on Windows, zipfile turns backslashes in
        # info.filename into slashes, and a backslash must be refused everywhere.
        path = _wheel_path(info.orig_filename, label)
        if path in files:
            raise RuntimeConditionsError(f"{label}: {path} appears twice")
        if info.file_size > MAX_WHEEL_BYTES:
            raise RuntimeConditionsError(f"{label}: {path} is too large")
        # Symbolic links stored in a zip carry a Unix file type in the high bits.
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise RuntimeConditionsError(f"{label}: {path} is a symbolic link")
        files[path] = archive.read(info)
    return files


def _wheel_path(name: str, label: str) -> str:
    try:
        return _safe_relative(name, f"{label} entry").as_posix()
    except RuntimeConditionsError as exc:
        raise RuntimeConditionsError(f"{label}: unsafe entry {name!r}") from exc


def _dist_info(files: Mapping[str, bytes], label: str) -> str:
    folders = {path.split("/", 1)[0] for path in files if "/" in path and path.split("/", 1)[0].endswith(".dist-info")}
    if len(folders) != 1:
        raise RuntimeConditionsError(f"{label}: a wheel must have exactly one .dist-info folder, found {sorted(folders)}")
    folder = folders.pop()
    for required in ("METADATA", "WHEEL", "RECORD"):
        if f"{folder}/{required}" not in files:
            raise RuntimeConditionsError(f"{label}: {folder}/{required} is missing")
    return folder


def _installed_paths(files: Mapping[str, bytes], dist_info: str, label: str) -> dict[str, str]:
    """Where each wheel file lands in site-packages, as pip installs it.

    The files of <name>.data/purelib and platlib go to site-packages itself.
    Scripts, headers and data files go elsewhere and are never on the module
    search path, so they are left out. RECORD is rewritten, not copied.
    """
    data_folder = dist_info[: -len(".dist-info")] + ".data"
    installed: dict[str, str] = {}
    for path in files:
        if path == f"{dist_info}/RECORD":
            continue
        top, _, rest = path.partition("/")
        if top.endswith(".data"):
            if top != data_folder:
                raise RuntimeConditionsError(f"{label}: unexpected data folder {top}")
            scheme, _, inner = rest.partition("/")
            if scheme in ("purelib", "platlib") and inner:
                installed[path] = inner
            elif scheme not in ("scripts", "headers", "data"):
                raise RuntimeConditionsError(f"{label}: unknown install scheme {scheme!r} in {path}")
            continue
        installed[path] = path
    return installed


def _check_record(files: Mapping[str, bytes], dist_info: str, installed: Mapping[str, str], label: str) -> None:
    """Every file the wheel installs is listed in RECORD with its digest, as pip requires."""
    record = _record_rows(files[f"{dist_info}/RECORD"], label)
    for path in installed:
        entry = record.get(path)
        if entry is None:
            raise RuntimeConditionsError(f"{label}: {path} is not listed in RECORD")
        digest, size = entry
        if not digest:
            raise RuntimeConditionsError(f"{label}: RECORD has no digest for {path}")
        algorithm, _, value = digest.partition("=")
        if algorithm not in ("sha256", "sha384", "sha512"):
            raise RuntimeConditionsError(f"{label}: RECORD uses unsupported digest {algorithm!r} for {path}")
        actual = base64.urlsafe_b64encode(hashlib.new(algorithm, files[path]).digest()).rstrip(b"=").decode("ascii")
        if actual != value:
            raise RuntimeConditionsError(f"{label}: {path} does not match its RECORD digest")
        if size and size != str(len(files[path])):
            raise RuntimeConditionsError(f"{label}: {path} does not match its RECORD size")


def _record_rows(data: bytes, label: str) -> dict[str, tuple[str, str]]:
    rows: dict[str, tuple[str, str]] = {}
    try:
        for row in csv.reader(io.StringIO(data.decode("utf-8"))):
            if not row:
                continue
            if len(row) != 3:
                raise ValueError(f"malformed row {row!r}")
            rows[row[0]] = (row[1], row[2])
    except (UnicodeError, ValueError, csv.Error) as exc:
        raise RuntimeConditionsError(f"{label}: unreadable RECORD: {exc}") from exc
    return rows


def _rewritten_record(files: Mapping[str, bytes], dist_info: str, installed: Mapping[str, str]) -> str:
    record = _record_rows(files[f"{dist_info}/RECORD"], "wheel")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    for path, target in sorted(installed.items(), key=lambda item: item[1]):
        writer.writerow([target, *record[path]])
    writer.writerow([f"{dist_info}/RECORD", "", ""])
    return out.getvalue()


def _imported_roots(project: Path) -> Iterable[str]:
    for item in _source_imports(workload_source_files(project)):
        if item.package_root not in sys.stdlib_module_names:
            yield item.package_root


def _relative_error(exc: RuntimeConditionsError, project: Path) -> RuntimeConditionsError:
    """The same error, with paths in the temporary project shown as the source names."""
    prefixes = {f"{project}{os.sep}", f"{project}/"}

    def strip(text: str | None) -> str | None:
        for prefix in prefixes:
            text = text.replace(prefix, "") if text else text
        return text

    return RuntimeConditionsError(strip(exc.args[0]) or "", exc.stage, strip(exc.location))


__all__ = ["StandaloneProfile", "generate", "generate_result"]
