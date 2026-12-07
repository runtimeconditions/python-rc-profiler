"""Calls from the JavaScript side of the WebAssembly build into the profiler.

worker.js loads this module into Pyodide beside resolve.py (as
rc_wasm_resolve). Each function takes JavaScript values and returns JSON text,
so results cross back to JavaScript as plain data.
"""

from __future__ import annotations

import json
import sys
from importlib.metadata import version

import rc_wasm_resolve as resolver
from runtimeconditions_profiler import standalone


async def fetch_json(url: str):
    """The decoded JSON at url, or None for a 404, through the browser's fetch."""
    from pyodide.http import pyfetch

    response = await pyfetch(url)
    if response.status == 404:
        return None
    if not response.ok:
        raise resolver.ResolutionError(f"{url}: HTTP {response.status}")
    return await response.json()


def generate(sources, wheels, name: str, workload_uri: str, workload_version: str | None) -> str:
    files = sources.to_py()
    data = [wheel.to_bytes() for wheel in wheels]
    return json.dumps(standalone.generate_result(files, data, name, workload_uri, workload_version))


async def resolve(requirements, index: str) -> str:
    try:
        return json.dumps({"wheels": await resolver.resolve(list(requirements.to_py()), fetch_json, index)})
    except resolver.ResolutionError as error:
        return json.dumps({"error": str(error)})


async def detect(sources, index: str) -> str:
    return json.dumps(await resolver.detect(sources.to_py(), fetch_json, index))


def info() -> str:
    return json.dumps({"version": version("runtimeconditions-profiler"), "python": sys.version.split()[0]})
