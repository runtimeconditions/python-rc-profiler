"""Choose binding wheels from a Python package index, for the profiler's
WebAssembly build.

The profiler is handed one wheel per binding distribution. This module works
out which ones, as pip would: it follows each binding's Requires-Dist and picks,
for every distribution, the newest release that meets every requirement on it,
has a pure Python wheel, and supports this Python. It reads the index's JSON
API (https://pypi.org/pypi/<name>/json by default), through the fetch_json
function it is given, so it runs in Pyodide with the browser's fetch and in
tests with no network.

It only chooses wheels. The profiler still verifies everything it is given.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

DEFAULT_INDEX = "https://pypi.org/pypi"
MAX_ROUNDS = 50
# fetch_json(url) returns the decoded JSON document, or None when the index has no such page.
FetchJson = Callable[[str], Awaitable[Any]]


class ResolutionError(Exception):
    """No set of wheels meets the requirements."""


async def resolve(requirements: list[str], fetch_json: FetchJson, index: str = DEFAULT_INDEX) -> list[dict[str, Any]]:
    """The wheel of every distribution the requirements need, sorted by name.

    requirements are PEP 508 strings, such as
    ``runtimeconditions-env-configuration==0.3.0`` or a bare name for the newest
    release. Each result is {name, version, filename, url, sha256}.
    """
    index = index.rstrip("/")
    roots = [_requirement(text, "requirement") for text in requirements]
    if not roots:
        raise ResolutionError("no binding distributions were given")
    environment = _environment()
    projects: dict[str, dict[str, Any]] = {}
    releases: dict[tuple[str, str], dict[str, Any]] = {}

    async def project(name: str) -> dict[str, Any]:
        if name not in projects:
            document = await fetch_json(f"{index}/{name}/json")
            if document is None:
                raise ResolutionError(f"{index} has no distribution named {name}")
            projects[name] = document
        return projects[name]

    async def release(name: str, version: str) -> dict[str, Any]:
        if (name, version) not in releases:
            document = await fetch_json(f"{index}/{name}/{version}/json")
            if document is None:
                raise ResolutionError(f"{index} has no {name} {version}")
            releases[(name, version)] = document
        return releases[(name, version)]

    chosen: dict[str, str] = {}
    for _ in range(MAX_ROUNDS):
        # Every requirement on each distribution: the roots, and those of the
        # releases chosen so far.
        constraints: dict[str, list[tuple[Requirement, str]]] = {}
        for requirement in roots:
            if _applies(requirement, environment, ()):
                constraints.setdefault(canonicalize_name(requirement.name), []).append((requirement, "the request"))
        for name, version in sorted(chosen.items()):
            info = (await release(name, version))["info"]
            extras = _requested_extras(name, roots, constraints)
            for text in info.get("requires_dist") or ():
                requirement = _requirement(text, f"{name} {version} Requires-Dist")
                if _applies(requirement, environment, extras):
                    constraints.setdefault(canonicalize_name(requirement.name), []).append((requirement, f"{name} {version}"))
        selection: dict[str, str] = {}
        for name, wants in sorted(constraints.items()):
            selection[name] = _best(name, await project(name), wants, environment)
        if selection == chosen:
            break
        chosen = selection
    else:
        raise ResolutionError(f"the requirements did not settle on one set of versions in {MAX_ROUNDS} rounds")

    result = []
    for name, version in sorted(chosen.items()):
        document = await release(name, version)
        wheel = _pure_wheel(document.get("urls") or [])
        if wheel is None:
            raise ResolutionError(f"{name} {version} has no pure Python wheel")
        result.append({
            "name": document["info"].get("name") or name,
            "version": version,
            "filename": wheel["filename"],
            "url": wheel["url"],
            "sha256": wheel["digests"]["sha256"],
        })
    return result


async def detect(sources: Mapping[str, str], fetch_json: FetchJson, index: str = DEFAULT_INDEX) -> dict[str, list[str]]:
    """Guess the binding distributions a workload's imports need.

    Generated bindings are named after their import package:
    runtimeconditions_env_configuration is runtimeconditions-env-configuration.
    Each import outside the standard library and the workload itself is looked
    up under that name. Returns {"found": [names], "unknown": [imports]}; the
    profiler later checks that each found wheel really is the binding imported.
    """
    index = index.rstrip("/")
    local = _local_modules(sources)
    imported: set[str] = set()
    for path, text in sources.items():
        try:
            tree = ast.parse(text, filename=path)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.partition(".")[0])
    found, unknown = [], []
    for module in sorted(imported - local - set(sys.stdlib_module_names) - {"__future__"}):
        name = canonicalize_name(module)
        document = await fetch_json(f"{index}/{name}/json")
        if document is None:
            unknown.append(module)
        else:
            found.append(document["info"].get("name") or name)
    return {"found": found, "unknown": unknown}


def _requirement(text: str, origin: str) -> Requirement:
    try:
        return Requirement(text)
    except InvalidRequirement as exc:
        raise ResolutionError(f"{origin} {text!r} is not a valid requirement: {exc}") from exc


def _environment() -> dict[str, str]:
    return dict(default_environment())


def _applies(requirement: Requirement, environment: dict[str, str], extras: tuple[str, ...]) -> bool:
    if requirement.marker is None:
        return True
    return any(requirement.marker.evaluate({**environment, "extra": extra}) for extra in ("", *extras))


def _requested_extras(name: str, roots: list[Requirement], constraints: dict[str, list[tuple[Requirement, str]]]) -> tuple[str, ...]:
    extras: set[str] = set()
    for requirement, _ in constraints.get(name, ()):
        extras.update(requirement.extras)
    for requirement in roots:
        if canonicalize_name(requirement.name) == name:
            extras.update(requirement.extras)
    return tuple(sorted(extras))


def _best(name: str, document: dict[str, Any], wants: list[tuple[Requirement, str]], environment: dict[str, str]) -> str:
    specifier = SpecifierSet()
    for requirement, _ in wants:
        specifier &= requirement.specifier
    python = Version(environment["python_full_version"])
    candidates = []
    for text, files in (document.get("releases") or {}).items():
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        files = [file for file in files or () if not file.get("yanked")]
        wheel = _pure_wheel(files)
        if wheel is None:
            continue
        requires_python = wheel.get("requires_python") or ""
        try:
            if requires_python and not SpecifierSet(requires_python).contains(python, prereleases=True):
                continue
        except ValueError:
            continue
        candidates.append(version)
    allowed = sorted(specifier.filter(candidates), reverse=True)
    if not allowed:
        reasons = "; ".join(f"{requirement} (from {origin})" for requirement, origin in wants)
        raise ResolutionError(
            f"no release of {name} meets {reasons} with a pure Python wheel for Python {python}")
    return str(allowed[0])


def _pure_wheel(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    for file in files:
        if file.get("packagetype") != "bdist_wheel" or file.get("yanked"):
            continue
        try:
            _, _, _, tags = parse_wheel_filename(file["filename"])
        except (InvalidWheelFilename, KeyError):
            continue
        if any(tag.abi == "none" and tag.platform == "any" and tag.interpreter.startswith("py3") for tag in tags):
            return file
    return None


def _local_modules(sources: Mapping[str, str]) -> set[str]:
    """Top-level modules the workload provides itself, at its root or under src/."""
    names = set()
    for path in sources:
        parts = path.split("/")
        if parts[0] == "src" and len(parts) > 1:
            parts = parts[1:]
        names.add(parts[0][:-3] if len(parts) == 1 and parts[0].endswith(".py") else parts[0])
    return names
