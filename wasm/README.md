# The Python profiler in the browser

This folder builds the profiler for the web: it runs on
[Pyodide](https://pyodide.org/), CPython compiled to WebAssembly, so a web
page can turn Python source into a validated Runtime Conditions profile with
no Python installation and no server. It holds everything about that build:

- `build.py`: builds the bundle, Pyodide with the profiler and the packages it
  needs, every file verified.
- `release.py`: packages the bundle for a release and attaches it.
- `testbed.sh`: builds the bundle and runs the demo page or the tests.
- `web/`: the browser side.
  - `profiler.js`, `worker.js`, `glue.py` and `resolve.py`: a small library
    that runs the profiler in a Web Worker and chooses the binding wheels it
    needs from PyPI.
  - `index.html`: a demo page built on that library.
  - `test/`: a Node suite and a headless-browser suite.
  - `examples/`: the example they share.
- `tests/`: tests of the build and release tooling.

## Motivation

The `runtimeconditions-python-profiler` command reads a workload's project
directory and the binding distributions installed in its Python environment.
That suits a developer machine or a CI job, but not the places where people
first meet Runtime Conditions: a documentation site, a playground or a demo,
where nobody has a Python environment and nothing should run on a server.

The WebAssembly build brings the profiler to those places without writing a
second profiler. Pyodide runs the profiler's own wheel, so the declaration
reader, the binding verification and the schema validation are the command
line's. For the same source and the same bindings the browser gives the same
profile, byte for byte, and rejects the same mistakes; the tests check exactly
that against the command line's output.

What changes is where the inputs come from:

- **The workload's source files**, as text, by path, such as
  `{"app.py": "..."}` or a whole `src/` layout.
- **One wheel per binding distribution**: every binding the source imports and
  every binding those depend on, exactly as PyPI serves them.

`runtimeconditions_profiler.standalone` takes those in place of a project
directory and an environment. It writes the files into a temporary project,
unpacks the wheels into a temporary module search path as pip installs them,
and then runs the same discovery, verification, extraction and validation as
`generate`. Nothing from the source or the wheels is imported or run. The
module is part of the profiler package, so Python programs can use it too.

## Release builds

Every tagged release on
[GitHub Releases](https://github.com/runtimeconditions/python-rc-profiler/releases)
includes `runtimeconditions-profiler-<version>-wasm.tgz`, with its SHA-256 in
`WASM-SHA256SUMS`. The release's `SHA256SUMS` keeps covering exactly the wheel
and the source distribution, which are what PyPI receives. The archive is the
bundle, built around the release's own wheel:

| File | Purpose |
| --- | --- |
| `pyodide.mjs`, `pyodide.asm.mjs`, `pyodide.asm.wasm`, `python_stdlib.zip` | Pyodide: CPython compiled to WebAssembly, and its standard library. |
| `pyodide-lock.json` | The packages in the bundle and their SHA-256, and nothing else, so Pyodide never fetches a package from anywhere else. |
| `runtimeconditions_profiler-<version>-py3-none-any.whl` | The profiler, the same wheel the release publishes. |
| The other `.whl` files | The profiler's dependencies, built for Pyodide. |
| `profiler.js`, `worker.js`, `glue.py`, `resolve.py` | The browser library described below. |
| `bundle.json` | The versions of the profiler, Pyodide, Python and every package. |
| `THIRD-PARTY-NOTICES.md` | Pyodide's and each package's license. |
| `README.md` | This file. |

Before the archive is published, the release workflow runs the Node suite
against the exact files in it, with the release version required.

Each stable release is also served from runtimeconditions.io. Once a stable
release is published, the release workflow asks the site to rebuild (the
`notify-site` job), and the site checks the archive against
`WASM-SHA256SUMS` and serves its files, and nothing else, at:

```text
https://runtimeconditions.io/wasm/python/<tag>/<file>    one release
https://runtimeconditions.io/wasm/python/latest/<file>   the newest stable release
```

Those files allow cross-origin requests, so a page on any site can import
`profiler.js` from there. `latest` moves with every release.
Only the five newest stable releases are served, because GitHub Pages caps a
published site at 1 GB; older releases remain on GitHub Releases. To host a release yourself, download the archive and
`WASM-SHA256SUMS` from the same release, verify the archive's SHA-256, and
serve its files together from one folder.

## Build

You need Python 3.11 or newer with pip and `packaging` (any environment with
the profiler's test dependencies has both) and network access to GitHub and
PyPI. Node 20 or later is only needed for the demo and the JavaScript tests.

```sh
python wasm/build.py --output "$PWD/out"                  # bundle a wheel built from this checkout
python wasm/build.py --output "$PWD/out" --wheel dist/runtimeconditions_profiler-1.2.3-py3-none-any.whl
```

The script:

1. Downloads Pyodide's core release from GitHub and checks it against the
   pinned `PYODIDE_CORE_SHA256`.
2. Reads the profiler wheel's `Requires-Dist` and takes each dependency, and
   its dependencies, from Pyodide's full release, checking every wheel against
   the SHA-256 that Pyodide's lock file records. `rfc8785`, which Pyodide does
   not provide, comes from PyPI through `requirements/wasm.txt` with pip's
   `--require-hashes`.
3. Stops if any requirement the wheel declares is not met by the version
   bundled.
4. Writes the bundle's own `pyodide-lock.json`, listing only what it holds.

Downloads are kept in `~/.cache/rc-profiler-wasm` (or `--cache`, or
`$RC_WASM_CACHE`) and reused once they match their pins. The bundle is about
13.5 MB.

To move to a newer Pyodide, change `PYODIDE_VERSION` and the two pinned
digests in `build.py`; GitHub shows each release asset's SHA-256. The tests
then show whether the profiler still gives the command line's profile.

## The JavaScript interface

There are two levels: `profiler.js`, which most pages want, and the worker
protocol beneath it.

### profiler.js

An ES module with no dependencies. Everything that touches the network takes
`index` (default `https://pypi.org/pypi`, the JSON API of PyPI) and `fetch`.

#### `createWorkerProfiler({ workerURL, baseURL })`

Starts Python and the profiler in a module Web Worker. By default it uses the
`worker.js` and Pyodide files beside `profiler.js`, wherever `profiler.js` was
loaded from; URLs given here are resolved against the page.

Browsers only start a worker from the page's own origin. When `worker.js` is
on another origin, such as runtimeconditions.io, `createWorkerProfiler` starts
it through a one-line `blob:` module worker that imports it, which may cross
origins. A page whose Content-Security-Policy forbids `blob:` workers
(`worker-src`) has to host the files itself.

| Member | Meaning |
| --- | --- |
| `ready` | A promise of `{ version, python, pyodide }` once Python and the profiler are loaded. It rejects if they cannot load. |
| `generate(sources, wheels, options)` | Runs the profiler. `sources` is `{path: text}`, or one file's text, which becomes `app.py`. `wheels` are `Uint8Array`s, copied before they are sent. `options` is `{ name, workloadUri, workloadVersion }`; the version is optional. Returns a promise of the result below, plus `ms`. |
| `resolve(requirements, { index })` | Chooses the wheels for PEP 508 requirements, such as `runtimeconditions-env-configuration==0.3.0`, as pip would: it follows each binding's `Requires-Dist` and picks the newest release that meets every requirement, has a pure Python wheel and supports the worker's Python. Returns `{ wheels: [{ name, version, filename, url, sha256 }] }` or `{ error }`. |
| `detect(sources, { index })` | Guesses the binding distributions from the imports: a generated binding imported as `runtimeconditions_env_configuration` is the distribution `runtimeconditions-env-configuration`. Imports from the standard library and the workload itself are left out. Returns `{ found, unknown }`. |
| `terminate()` | Stops the worker and frees its memory. |

`generate` returns, and never throws for a profile that cannot be made:

- `{ profile, profileJSON, packages }` on success: the profile as YAML and as
  JSON, and each verified binding as `{ distribution, version, importPackage,
  direct, extensionId, extensionVersion, modelSha256 }`, where `direct` is
  false for a binding only another binding depends on.
- `{ error, stage, location }` otherwise, where `error` names source files by
  the paths given, such as `app.py:12:5: ...`.

There is never a partial profile. Some errors to expect:

| Cause | `error` contains |
| --- | --- |
| No supplied wheel provides a package the source imports | `none of the supplied binding wheels provides a package the source imports` |
| A binding's dependency was not supplied | the missing distribution, such as `runtimeconditions-common-integrations` |
| A declaration's value cannot be worked out without running the code | the source location and the value |
| A wheel is damaged, or a file in it does not match its `RECORD` | `binding wheel 0 is damaged` or `does not match its RECORD digest` |
| A source path leaves the project, or is not a `.py` file | `is not a relative path`, `is not a .py file` |

#### `generateProfile({ sources, requirements, options, profiler, index, fetch, onProgress })`

The whole flow: takes `requirements` (or, when there are none, detects them
from the imports), resolves the wheels, downloads them with `fetchWheels`, and
calls `profiler.generate`. It resolves to the generate result plus `wheels`. A
profiler error is in `result.error`; a resolution or network failure rejects.
`onProgress` receives `{ step: "detected" | "resolved" | "downloaded" |
"generated", ... }` as each stage finishes.

#### `fetchWheels(wheels, { fetch })` and `normalizeSources(sources)`

`fetchWheels` downloads each resolved wheel and rejects any whose SHA-256
differs from the one the index published. `normalizeSources` turns one file's
text into `{ "app.py": text }`.

### The worker protocol

`worker.js` is a module worker; Pyodide only runs in module workers. To run it
yourself:

| Direction | Message |
| --- | --- |
| To the worker | `{ id, type: "init", base }`, where `base` is the bundle folder's URL |
| From the worker | `{ id, type: "ready", version, python, pyodide }` |
| To the worker | `{ id, type: "generate", sources, wheels, options }` |
| To the worker | `{ id, type: "resolve", requirements, index }` |
| To the worker | `{ id, type: "detect", sources, index }` |
| From the worker | `{ id, type: "result", result, ms }` |
| From the worker | `{ id, type: "error", message }` if a message could not be handled at all |

## What happens in the browser

**Loading.** The worker imports `pyodide.mjs`, which compiles
`pyodide.asm.wasm` and loads the standard library, then installs the profiler
and its dependencies from the bundle's wheels, checking each against
`pyodide-lock.json`. That is about 13.5 MB the first time, and takes a second
or two once downloaded. Serve `.wasm` as `application/wasm` so it compiles while it downloads,
and `.mjs` as JavaScript: browsers do not run a module served as anything else.

**Network.** The profiler itself makes no network requests and writes
nothing: no cookies, no storage, no files outside Python's in-memory file
system. All other traffic goes to the package index, through `resolve`,
`detect` and `fetchWheels`:

- `<index>/<name>/json` and `<index>/<name>/<version>/json` for each
  distribution considered
- each chosen wheel, from wherever the index says (for PyPI,
  `files.pythonhosted.org`)

PyPI allows cross-origin requests to both. A private index must send
`Access-Control-Allow-Origin` for the page's origin, and serve PyPI's JSON
API.

**Running.** Everything runs in the worker, so the page stays responsive.
Calls to one worker run one at a time, in order. The example takes one to two
seconds to verify and generate.

**Checks.** Before a profile is returned, the wheels are unpacked only as pip
would install them, with every file checked against the wheel's `RECORD`, and
then every binding passes the same verification as an installed binding:
package ownership, identity, versions, digests, dependency closure, and the
core and extension schemas.

**Limits.** The browser has no `pip` and no lock file of the workload's own,
so the bindings are chosen by `resolve` or given by the page. The profiler
checks whatever it is given, so a wrong choice is reported, never used.

## Run it and interact with it

### The demo page

From the repository root, with a Python that has pip and `packaging`:

```sh
PYTHON=.venv/bin/python wasm/testbed.sh demo     # optional argument: port
```

Open <http://127.0.0.1:8080/>. Once Python has loaded, the page shows the
profiler's version and runtime. Select **Generate profile**, and four steps
fill in as they run: choose bindings, resolve versions, download wheels, and
check and generate. The profile appears with **Copy YAML** and **Download**,
with the bindings that were verified and the wheels that were supplied. If
anything fails, the step that failed turns red and the profiler's message
appears above the profile.

Things worth trying:

- Clear **Binding distributions**, or select **Find from imports**, to look the
  bindings up from the imports.
- Add a file with **+ New file**, move a value into it, such as the variable
  name, and import it from `app.py`: the profiler follows references across
  the workload's modules.
- Replace `"REDIS_URL"` with `input()` to see a declaration rejected because
  its value cannot be known without running the code.
- Change `runtimeconditions-env-configuration==0.3.0` to a version that does
  not exist, to see resolution fail.
- Add `?autorun` to the URL to generate as soon as Python loads, and
  `?index=https://your.index/pypi` to start with another package index.

`web/serve.mjs` is a small static server with no dependencies that sends the
right content types and allows cross-origin requests, as GitHub Pages does.
The demo uses the built bundle in `web/bundle/`, exactly as it would be
released.

### The tests

```sh
PYTHON=.venv/bin/python wasm/testbed.sh test     # the resolver, then the bundle in Node
python -m pytest wasm/tests                      # the build and release tooling

(cd wasm/web && npm ci && npx playwright install chromium)    # once
PYTHON=.venv/bin/python wasm/testbed.sh browser  # the demo page in Chromium
```

The Python suite in `tests/` also covers `standalone` itself: the same profile
as the command line, run against a real virtual environment, and every rule
about the wheels and source paths it accepts. The browser suite saves a
screenshot of the finished demo to `web/test-results/demo.png`. Set
`RC_BROWSER_CHANNEL=chrome` to use an installed Google Chrome, and
`RC_PYPI_INDEX` to use another package index. The tests that resolve or
download bindings need network access to the index; the rest use the binding
wheels in `tests/fixtures/wheels/`.

| Check | Python | Node | Browser |
| --- | :-: | :-: | :-: |
| The same profile as the command line, byte for byte | ✓ | ✓ | ✓ |
| A workload of several files read as in a project | ✓ | ✓ | ✓ |
| `src/` layouts and skipped `tests/` files | ✓ | ✓ | |
| Wheels refused unless pip would install them; damaged wheels give errors, never crashes | ✓ | ✓ | |
| Errors name source files by the paths given | ✓ | ✓ | ✓ |
| The bundle holds exactly what its lock file lists, with matching digests | | ✓ | |
| Bindings resolved from PyPI as pip would, and found from the imports | ✓ | ✓ | ✓ |
| Downloaded wheels checked against the index's SHA-256 | | ✓ | ✓ |
| Python runs in a Web Worker, with no page errors | | | ✓ |
| A page on another origin loads the bundle, as from runtimeconditions.io | | | ✓ |

In CI, the `wasm` job in [`.github/workflows/test.yml`](../.github/workflows/test.yml)
runs all of these, and the release workflow builds, tests and attaches the
bundle (`build-wasm` and `release-wasm`).

### Files

| Path | Purpose |
| --- | --- |
| `build.py` | Builds the bundle, verifying every file. |
| `release.py` | Packages the bundle and attaches it to a release. |
| `testbed.sh` | Builds the bundle, then serves the demo or runs a test suite. |
| `tests/` | Tests of `build.py` and `release.py`. |
| `web/profiler.js`, `web/worker.js` | The JavaScript library and its worker. |
| `web/glue.py`, `web/resolve.py` | The Python they run beside the profiler: the calls from JavaScript, and wheel resolution. |
| `web/index.html`, `web/examples/` | The demo page and its example. |
| `web/serve.mjs` | The static server for the demo and the browser suite. |
| `web/test/` | The resolver's, Node and browser suites. |
| `web/bundle/` | The built bundle; not committed. |
