# Runtime Conditions Python profiler

The profiler turns declarations in a Python codebase into a validated Runtime
Conditions Profile. Your code imports **generated binding distributions
installed in your workload's Python environment**. The profiler finds those
distributions through that environment's package metadata, reads their fixed
binding resources, and analyzes your source without importing the bindings or
your code. Python 3.11 or newer is required.

## Install

The profiler is published to PyPI as `runtimeconditions-profiler`. Install the binding distributions
your workload imports into the workload's virtual environment, as with any dependency:

```sh
PROJECT_DIR=/Users/alex/work/orders
python3 -m venv "$PROJECT_DIR/.venv"
"$PROJECT_DIR/.venv/bin/python" -m pip install \
  runtimeconditions-common-integrations \
  runtimeconditions-env-configuration
```

Install the profiler itself in either of two ways:

- **In its own environment**, with `brew install runtimeconditions/tools/rc-profiler-python`,
  `pipx install runtimeconditions-profiler`, or `uv tool install runtimeconditions-profiler`. It then reads the workload's environment, chosen in
  this order: the `--python` option, the active virtual environment (`$VIRTUAL_ENV`), and `.venv` or
  `venv` in the project directory.
- **In the workload's environment**, with `"$PROJECT_DIR/.venv/bin/python" -m pip install
  runtimeconditions-profiler`. It then reads the environment it runs in.

For an environment somewhere else, such as one Poetry or uv manages, pass its interpreter:
`--python "$(poetry env info -e)"`. Whichever interpreter is chosen, from `--python`, `$VIRTUAL_ENV`,
or the project's `.venv` or `venv`, the profiler runs it once to ask for its module search path and
Python version. That starts the interpreter's own site setup, such as `.pth` files, as running your
workload would, but it imports nothing from the workload or the bindings. Because the interpreter in
the project's `.venv` or `venv` is run, use the profiler only on checkouts you trust, as you would
before installing their dependencies, or pass `--python` to choose the interpreter yourself.

Keep `PROJECT_DIR` set in the same shell for the commands below. The bindings are resolved by name and
version from PyPI, or from your organization's configured Python package index.
`runtimeconditions-common-integrations` and `runtimeconditions-env-configuration` are the first-party
ones; a binding for another extension comes from whoever publishes it.

A binding distribution must include Python distribution metadata and these four resources at the
installed import package's fixed location: `runtimeconditions.bindings.yaml`,
`runtimeconditions.binding-model.yaml`, `runtimeconditions.extension.yaml`, and
`runtimeconditions.binding-release.yaml`. The profiler verifies their package ownership, identities,
versions, digests, and dependency closure. Installing loose generated `.py` files does not provide that
contract. No `extensions` repository checkout, local binding file path, editable install, or
checkout-based `PYTHONPATH` is part of this workflow.

With the [`rc` CLI](https://github.com/runtimeconditions/rc-cli), run `rc profile python generate ...`;
everything after `python` goes to this profiler unchanged, including `--python`. `rc` finds the
profiler as `runtimeconditions-python-profiler` on `PATH`. If it is not on `PATH`, set
`RC_PYTHON_PROFILER` to its full path:

```sh
export RC_PYTHON_PROFILER="$HOME/.local/bin/runtimeconditions-python-profiler"
rc profile python generate --project "$PROJECT_DIR" --name orders --workload-uri https://services.example.com/orders
```

## Declare conditions in your workload

Use the API exported by your installed generated binding. For example, an
organization's jobs binding might provide:

```python
from acme_runtimeconditions_jobs import Command, Process, job

job(Command(value="sample"), Process())
```

The exact import, declaration functions, data classes, enum members, and
fields come from the binding publisher. Declarations may use supported static
values, collections, maps, optional fields, unions, aliases, and references
across your project modules. A recognized declaration whose value cannot be
determined statically produces a source-located error.

## Verify bindings and generate a profile

The project and output paths below are absolute paths to **your workload**,
independent of where the profiler or binding packages were built. The
profiler finds `$PROJECT_DIR/.venv` by itself, and `verify-bindings` prints the interpreter whose
packages it read:

```sh
runtimeconditions-python-profiler verify-bindings --project "$PROJECT_DIR"

runtimeconditions-python-profiler \
  generate \
  --project "$PROJECT_DIR" \
  --name orders \
  --workload-uri https://services.example.com/orders \
  --workload-version 1.0.0 \
  --out "$PROJECT_DIR/runtimeconditions.profile.yaml"
```

`verify-bindings` lists the distributions found through workload imports, with
the ones only a dependency of those marked `(dependency)`; add `--json` for
machine-readable output, where each package has a `direct` flag. `profile
generate` uses the installed profiler's approved core schema and the verified
extension definitions from the binding distributions. It validates the complete
profile, including schemas from transitive dependencies, before atomically
writing the YAML file. The profile lists extensions that directly contribute
declarations; validation-only dependencies remain in the checked closure. An
error exits nonzero and leaves an existing output file untouched. Omit `--out`
to print the profile to standard output.

`--workload-version` is optional; without it the profile's `workload` has only
its `uri`. The `profile` word is optional too, so `runtimeconditions-python-profiler
generate ...` works, which lets the `rc` command pass its arguments straight
through. `--version --json` prints the profiler's name, version, and the core
profile schemas it emits, which `rc` checks before it runs the profiler.

The profile is written the way the Go, TypeScript, and Java profilers write it,
so the same declarations give the same YAML in every language.

## Extension IDs and remote resolution

Each Profile `extensions` item is a string containing the extension's required
`metadata.id`. When `metadata.version` is present, the profiler appends it after
a colon:

```yaml
extensions:
  - https://extensions.example.com/runtimeconditions/jobs:1.2.3
```

`metadata.id` is required and `metadata.version` is optional. Profile references
may be bare IDs or append any version string after a colon. The Python
distribution name used by `pip` is separate from this extension identity.
Profile consumers resolve the declared references and their transitive
dependencies through their configured resolver.

During **profile generation**, this CLI validates the definitions packaged in
the installed binding distributions. It does not fetch definitions directly
from extension URIs. URI-only network resolution without an installed binding
package is outside the current profiler command. No step requires an end user
to pull the `extensions` repository or point the profiler at an extension file.

## Generate a profile in a browser

The [`wasm`](wasm/) folder runs the profiler on Pyodide, CPython compiled to
WebAssembly, so a web page can generate a validated profile where no Python
environment exists, such as a documentation site, a playground or a demo. The
page supplies the workload's source files and the binding wheels it uses, which
`runtimeconditions_profiler.standalone` unpacks in place of an installed
environment, and the profile comes back after the same checks `generate`
makes, byte for byte the same. Each release attaches the bundle as
`runtimeconditions-profiler-<version>-wasm.tgz`, and each stable release's
files are served at `https://runtimeconditions.io/wasm/python/<tag>/` so any
page can load them. The [WebAssembly README](wasm/README.md) covers the
motivation, the build, the JavaScript interface and how it behaves in a
browser. To build it and open the demo page at <http://127.0.0.1:8080/>, with
a Python that has the profiler's test dependencies installed:

```sh
PYTHON=.venv/bin/python wasm/testbed.sh demo
```

## Continuous integration

The [test workflow](.github/workflows/test.yml) runs the complete `tests/` suite
on every pull request and push to `main`, using Python 3.11–3.14. It also supports
manual runs. The suite runs in isolation using files in this repository.

To run the same suite locally from the profiler checkout:

```sh
python -m pip install '.[test]'
python -m pytest -q -ra
```

## Build and check distributions (maintainers)

From the profiler source directory, use a separate build environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install build
.venv/bin/python -m build
.venv/bin/python scripts/check_distributions.py dist/*.whl dist/*.tar.gz
```

The default `build` command creates a source distribution and builds the wheel
from that archive. `setuptools-scm` derives local build versions from Git tags
and commit state. The source archive records the resolved version in `PKG-INFO`,
so installing it requires neither Git nor a version override. The check compares
every runtime module and resource with the source, verifies the console entry
point and runtime dependency metadata,
and rejects missing resources, stale runtime files, and build output in the
source archive. Run it against a fresh `dist` directory containing one release.

Both distributions contain the CLI implementation, the four binding validation
schemas in `schemas.json`, and the pinned v0.4.0 core profile schema. Runtime
dependencies are declared in `pyproject.toml`; generated bindings supply their
own extension definitions. The source archive also includes the distribution
checker, tests, and local test fixtures. This maintainer build needs no sibling
repository. End users install the published package and their bindings as shown
above.

## Tagged GitHub Releases (maintainers)

Commit the release changes, then push a tag `v<version>` (for example `v0.0.1`).
The tag is the source of the package version; no version file needs editing.
The [release workflow](.github/workflows/release.yml) validates a canonical
PEP 440 version without a local suffix, then passes that exact version to the
build through `SETUPTOOLS_SCM_PRETEND_VERSION_FOR_RUNTIMECONDITIONS_PROFILER`.
Both distribution metadata and installed-package checks must match it.
Prerelease tags such as `v0.2.0rc1` produce prerelease GitHub Releases.

The workflow builds the wheel and source archive once, runs strict Twine
metadata validation and distribution-content checks, and records `SHA256SUMS`.
Separate jobs install those exact files in fresh environments on Linux with
Python 3.11–3.14 and on macOS and Windows with Python 3.12. Each job checks the
installed CLI, package version, runtime dependencies, and schema resources
outside the checkout. Logs and JSON results remain as Actions artifacts.

After every check passes, a job with `contents: write` verifies that the remote
tag still points at the tested commit and attaches the wheel, source archive,
and `SHA256SUMS` to the GitHub Release. A new release remains a draft until its
assets are uploaded. An existing draft can be completed; retries verify any
existing assets and refuse to replace different bytes. Released versions need
new version numbers and tags for changed artifacts. The workflow uses the
repository's `GITHUB_TOKEN`; no publication secret is needed for this step.

After a stable release is published, the `notify-homebrew` job sends the tag to
[runtimeconditions/homebrew-tools](https://github.com/runtimeconditions/homebrew-tools), which
updates the `rc-profiler-python` formula to the new source archive. The job runs in the
`package-distribution` environment and needs its `HOMEBREW_REPO_DISPATCH_TOKEN` secret, as in the
other profiler repositories. Without the secret it prints a notice and the release still succeeds.
Prerelease tags, and stable tags not of the form `vMAJOR.MINOR.PATCH` such as `v1.0`, do not
update the formula.

The `build-wasm` job builds the WebAssembly bundle around the release's own wheel, runs its Node
suite with the release version required, and packages it. After the GitHub Release is published,
`release-wasm` attaches `runtimeconditions-profiler-<version>-wasm.tgz` and `WASM-SHA256SUMS` under
the same rule: it confirms existing assets and never replaces bytes. `SHA256SUMS` and the PyPI upload
still cover only the wheel and the source archive. For stable `vMAJOR.MINOR.PATCH` tags,
`notify-site` then asks runtimeconditions.io to serve the release under `/wasm/python/`; it needs a
`DOCS_REPO_DISPATCH_TOKEN` secret that can dispatch to `runtimeconditions/runtimeconditions.github.io`,
and without it prints a notice. See [wasm/README.md](wasm/README.md).

To reproduce a tagged release locally, use a fresh `dist` directory:

```sh
.venv/bin/python -m pip install -r requirements/release.txt
RELEASE_TAG=v0.0.1
.venv/bin/python scripts/release_artifacts.py check-tag "$RELEASE_TAG"
RELEASE_VERSION=${RELEASE_TAG#v}
SETUPTOOLS_SCM_PRETEND_VERSION_FOR_RUNTIMECONDITIONS_PROFILER="$RELEASE_VERSION" \
  .venv/bin/python -m build
.venv/bin/python -m twine check --strict dist/*.whl dist/*.tar.gz
.venv/bin/python scripts/check_distributions.py dist/*.whl dist/*.tar.gz \
  --expected-version "$RELEASE_VERSION"
.venv/bin/python scripts/release_artifacts.py checksums --dist-dir dist
.venv/bin/python scripts/smoke_install.py --dist-dir dist \
  --expected-version "$RELEASE_VERSION"
```

### Build and test manually from GitHub

After pushing the workflow changes to the default branch, open **Actions →
Tagged Python release → Run workflow**. Select the branch containing the changes
to test, keep **mode** set to `build-and-test`, and enter **release_tag**, such as
`v0.0.1`. This sets the test package version; the Git tag does not need to exist
and the workflow does not create it. When dispatching at an existing tag,
`release_tag` can be omitted to use that tag's version.

The manual run builds distributions, runs metadata/content validation and
regression tests, and runs the same Linux, macOS, and Windows installed-package
smoke checks as a tagged release. It retains distributions and evidence as
Actions artifacts. GitHub Release creation and PyPI publication are skipped,
including when `PYPI_PUBLISH_ENABLED=true` or the selected ref is a tag.

The equivalent CLI command is:

```sh
gh workflow run release.yml --repo runtimeconditions/python-rc-profiler \
  --ref main -f mode=build-and-test -f release_tag=v0.0.1
```

GitHub's **Re-run jobs** repeats the original commit. To test later changes,
start a new manual run on the updated branch.

## PyPI publication

The release workflow has a separate `pypi` job. It runs after the verified
GitHub Release is published and only when the **repository Actions variable**
`PYPI_PUBLISH_ENABLED` equals `true`. Keep that variable `false` while the PyPI
organization **`runtimeconditions.io`** is awaiting approval.

The protected GitHub environment is `pypi`: deployments are restricted to tags
matching `v*` and require approval from the repository's current sole
maintainer, `colinjlacy`; administrator bypass is disabled. Self-review is allowed so that maintainer can approve
their own tagged releases. Add another reviewer and prevent self-review if the
maintainer team grows. Environment settings live in GitHub, independently of
the workflow file.

The job downloads the published Release's wheel, source distribution, and
`SHA256SUMS`; checks the tag's commit, package version, checksums, metadata, and
contents against the tagged source; then copies only the two distributions
into the upload directory. It does not rebuild them. Only this job has
`id-token: write`; the pinned PyPA upload action uses Trusted Publishing and
creates publication attestations. No PyPI password or API token is required.
Existing PyPI versions are not silently skipped or overwritten.

### Activate publishing after organization approval

1. In PyPI, open **Your organizations → runtimeconditions.io → Manage →
   Projects**, and create `runtimeconditions-profiler` (or transfer that
   project into the organization if it already belongs to you). The PyPI
   organization name and the installable project name are separate.
2. Open the project's **Publishing** settings and add this GitHub Trusted
   Publisher:

   | Setting | Exact value |
   | --- | --- |
   | PyPI project | `runtimeconditions-profiler` |
   | GitHub owner | `runtimeconditions` |
   | GitHub repository | `python-rc-profiler` |
   | Workflow filename | `release.yml` |
   | Environment | `pypi` |

   Use just the workflow filename, without `.github/workflows/`. See the
   [PyPI organization project instructions](https://docs.pypi.org/organization-accounts/actions/project-actions/)
   and [Trusted Publisher setup](https://docs.pypi.org/trusted-publishers/adding-a-publisher/).
3. Set the repository Actions variable `PYPI_PUBLISH_ENABLED` to `true`.
   Future matching release tags will request `pypi` environment approval after
   all build and installed-package checks pass.

To publish a previously verified GitHub Release after activation, dispatch
this same workflow **at its existing release tag**, for example:

```sh
gh workflow run release.yml --repo runtimeconditions/python-rc-profiler --ref v0.1.0 \
  -f mode=promote-pypi
```

The workflow must exist on the default branch and at that tag. The explicit
`promote-pypi` mode skips building, smoke checks, and GitHub Release creation;
it promotes the existing Release's assets. The environment reviewer should
confirm the original tagged build and smoke jobs passed before approving this
promotion.
Dispatching at a branch cannot publish to PyPI. If an upload fails, retry the
PyPI job or dispatch in `promote-pypi` mode at the same tag after fixing the cause;
a partially published version requires inspection because PyPI files cannot be
replaced.

**TODO — external PyPI activation:** After `runtimeconditions.io` is approved
and activated, create the organization-owned project, register the exact
Trusted Publisher above, and set `PYPI_PUBLISH_ENABLED=true`. The workflow and
artifact promotion code are ready; publishing remains disabled until this
setup is complete.
