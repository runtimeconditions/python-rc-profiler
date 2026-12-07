"""Tests for resolve.py, against a fake package index. No network.

Run: python -m pytest wasm/web/test/test_resolve.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("rc_wasm_resolve", Path(__file__).resolve().parents[1] / "resolve.py")
resolve = importlib.util.module_from_spec(spec)
sys.modules["rc_wasm_resolve"] = resolve
spec.loader.exec_module(resolve)

PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"


def wheel_file(name: str, version: str, *, tag: str = "py3-none-any", yanked: bool = False, requires_python: str = ">=3.8") -> dict:
    filename = f"{name.replace('-', '_')}-{version}-{tag}.whl"
    return {
        "filename": filename, "packagetype": "bdist_wheel", "yanked": yanked, "requires_python": requires_python,
        "url": f"https://files.example/{filename}", "digests": {"sha256": f"{name}-{version}".encode().hex()[:64].ljust(64, "0")},
    }


class Index:
    """A fake JSON API: projects[name][version] = (requires_dist, files)."""

    def __init__(self, projects: dict[str, dict[str, tuple[list[str], list[dict]]]]) -> None:
        self.projects = projects
        self.requests: list[str] = []

    async def fetch_json(self, url: str):
        self.requests.append(url)
        parts = url.removeprefix("https://index.example/").split("/")
        name = parts[0]
        if name not in self.projects:
            return None
        releases = self.projects[name]
        if len(parts) == 2:
            return {"info": {"name": name}, "releases": {version: files for version, (_, files) in releases.items()}}
        version = parts[1]
        if version not in releases:
            return None
        requires, files = releases[version]
        return {"info": {"name": name, "version": version, "requires_dist": requires or None}, "urls": files}


def project(name: str, *versions: str, requires: list[str] | None = None, **kwargs) -> dict:
    return {version: (requires or [], [wheel_file(name, version, **kwargs)]) for version in versions}


def run(index: Index, requirements: list[str]) -> dict[str, str]:
    result = asyncio.run(resolve.resolve(requirements, index.fetch_json, "https://index.example"))
    return {item["name"]: item["version"] for item in result}


BINDINGS = {
    "common": project("common", "0.2.0", "0.3.0", "0.3.1", "0.4.0"),
    "env": {
        "0.2.0": (["common<0.3,>=0.2"], [wheel_file("env", "0.2.0")]),
        "0.3.0": (["common<0.4.0,>=0.3.0"], [wheel_file("env", "0.3.0")]),
    },
}


def test_follows_requirements_and_picks_the_newest_allowed_version() -> None:
    assert run(Index(BINDINGS), ["env==0.3.0"]) == {"common": "0.3.1", "env": "0.3.0"}
    assert run(Index(BINDINGS), ["env"]) == {"common": "0.3.1", "env": "0.3.0"}
    assert run(Index(BINDINGS), ["env==0.2.0"]) == {"common": "0.2.0", "env": "0.2.0"}


def test_combines_every_requirement_on_a_distribution() -> None:
    assert run(Index(BINDINGS), ["env==0.3.0", "common<0.3.1"]) == {"common": "0.3.0", "env": "0.3.0"}


def test_a_root_requirement_alone_takes_the_newest_release() -> None:
    assert run(Index(BINDINGS), ["common"]) == {"common": "0.4.0"}


def test_reports_requirements_no_release_can_meet() -> None:
    with pytest.raises(resolve.ResolutionError, match=r"no release of common meets .*env 0.3.0"):
        run(Index(BINDINGS), ["env==0.3.0", "common>=0.4"])


def test_reports_an_unknown_distribution_and_an_unknown_version() -> None:
    with pytest.raises(resolve.ResolutionError, match="has no distribution named missing"):
        run(Index(BINDINGS), ["missing"])
    with pytest.raises(resolve.ResolutionError, match="no release of env meets env==9.9"):
        run(Index(BINDINGS), ["env==9.9"])


def test_prereleases_are_used_only_when_asked_for() -> None:
    index = Index({"common": project("common", "1.0.0", "1.1.0rc1")})
    assert run(index, ["common"]) == {"common": "1.0.0"}
    assert run(index, ["common==1.1.0rc1"]) == {"common": "1.1.0rc1"}


def test_yanked_files_and_binary_only_releases_are_skipped() -> None:
    index = Index({"common": {
        "1.0.0": ([], [wheel_file("common", "1.0.0")]),
        "1.1.0": ([], [wheel_file("common", "1.1.0", yanked=True)]),
        "1.2.0": ([], [wheel_file("common", "1.2.0", tag="cp312-cp312-manylinux_2_17_x86_64")]),
        "1.3.0": ([], [{"filename": "common-1.3.0.tar.gz", "packagetype": "sdist", "url": "x", "digests": {"sha256": "0" * 64}}]),
    }})
    assert run(index, ["common"]) == {"common": "1.0.0"}


def test_releases_that_need_a_newer_python_are_skipped() -> None:
    index = Index({"common": {
        "1.0.0": ([], [wheel_file("common", "1.0.0")]),
        "2.0.0": ([], [wheel_file("common", "2.0.0", requires_python=">=9.0")]),
    }})
    assert run(index, ["common"]) == {"common": "1.0.0"}


def test_markers_decide_whether_a_requirement_applies() -> None:
    index = Index({
        "env": project("env", "1.0.0", requires=[
            "common>=1", f'never; python_version < "2"', 'tool; extra == "cli"',
        ]),
        "common": project("common", "1.0.0"),
    })
    assert run(index, ["env"]) == {"common": "1.0.0", "env": "1.0.0"}


def test_a_requirement_added_later_moves_an_earlier_choice() -> None:
    # extra requires common<1.1 only once it is chosen, so common moves down.
    index = Index({
        "common": project("common", "1.0.0", "1.1.0"),
        "app": project("app", "1.0.0", requires=["common", "extra"]),
        "extra": project("extra", "1.0.0", requires=["common<1.1"]),
    })
    assert run(index, ["app"]) == {"app": "1.0.0", "common": "1.0.0", "extra": "1.0.0"}


def test_results_carry_the_wheel_to_download() -> None:
    result = asyncio.run(resolve.resolve(["env==0.3.0"], Index(BINDINGS).fetch_json, "https://index.example"))
    env = next(item for item in result if item["name"] == "env")
    assert env == {
        "name": "env", "version": "0.3.0", "filename": "env-0.3.0-py3-none-any.whl",
        "url": "https://files.example/env-0.3.0-py3-none-any.whl", "sha256": wheel_file("env", "0.3.0")["digests"]["sha256"],
    }


def test_rejects_invalid_requirements_and_empty_requests() -> None:
    with pytest.raises(resolve.ResolutionError, match="is not a valid requirement"):
        run(Index(BINDINGS), ["env=="])
    with pytest.raises(resolve.ResolutionError, match="no binding distributions"):
        run(Index(BINDINGS), [])


def test_detect_looks_up_imports_outside_the_standard_library_and_the_workload() -> None:
    index = Index({"runtimeconditions-env-configuration": project("runtimeconditions-env-configuration", "0.3.0")})
    sources = {
        "app.py": "import os, json\nimport helpers\nfrom runtimeconditions_env_configuration import x\nimport requests\nfrom . import y\n",
        "helpers.py": "",
        "src/orders/__init__.py": "import orders.service\n",
        "broken.py": "def (:\n",
    }
    result = asyncio.run(resolve.detect(sources, index.fetch_json, "https://index.example"))
    assert result == {"found": ["runtimeconditions-env-configuration"], "unknown": ["requests"]}
    assert all("/os/" not in url and "/helpers/" not in url and "/orders/" not in url for url in index.requests)
