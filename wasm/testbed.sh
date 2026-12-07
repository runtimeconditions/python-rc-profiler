#!/usr/bin/env bash
set -euo pipefail

# Builds the Python profiler's WebAssembly bundle and runs its demo page and tests.
#
#   wasm/testbed.sh build            build the bundle into wasm/web/bundle/
#   wasm/testbed.sh test             build, then the Node suite and the resolver's tests
#   wasm/testbed.sh browser          build, then the headless-browser suite
#   wasm/testbed.sh demo [port]      build, then serve the demo page (default port 8080)
#
# PYTHON is the Python that builds the bundle; it needs pip and packaging, as a
# virtual environment with the profiler's test dependencies has (default:
# python3). RC_WASM_WHEEL bundles that profiler wheel instead of building one
# from this checkout. RC_PYPI_INDEX sets the package index the tests use.
# browser needs the npm dependencies: run "npm ci && npx playwright install
# chromium" in wasm/web/ once.

usage() {
  echo 'usage: wasm/testbed.sh build|test|browser|demo [port]' >&2
  exit 2
}
[[ $# -ge 1 ]] || usage
command=$1
repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
web="$repo/wasm/web"
python=${PYTHON:-python3}

build() {
  rm -rf "$web/bundle"
  # No arrays: macOS's bash 3.2 treats an empty one as unset under set -u.
  if [[ -n "${RC_WASM_WHEEL:-}" ]]; then
    "$python" "$repo/wasm/build.py" --output "$web/bundle" --wheel "$RC_WASM_WHEEL"
  else
    "$python" "$repo/wasm/build.py" --output "$web/bundle"
  fi
}

case "$command" in
  build) build ;;
  test)
    build
    "$python" -m pytest -q -p no:cacheprovider "$web/test/test_resolve.py"
    (cd "$web" && node --test test/wasm.test.mjs)
    ;;
  browser) build && (cd "$web" && node --test test/browser.test.mjs) ;;
  demo) build && exec node "$web/serve.mjs" "${2:-8080}" ;;
  *) usage ;;
esac
