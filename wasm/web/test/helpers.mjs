// Shared test fixtures: the built bundle, the example, and the command line's
// expected profile for it.

import { readFile, readdir } from "node:fs/promises";
import { fileURLToPath, pathToFileURL } from "node:url";

export const web = fileURLToPath(new URL("../", import.meta.url));
export const repo = fileURLToPath(new URL("../../../", import.meta.url));
export const bundle = `${web}bundle/`;
export const index = process.env.RC_PYPI_INDEX || "https://pypi.org/pypi";

const missingBundle =
  "wasm/web/bundle/ has no WebAssembly build. Run wasm/testbed.sh build first.";

export async function readExample() {
  const example = JSON.parse(await readFile(`${web}examples/cache.json`, "utf8"));
  const files = {};
  for (const [path, file] of Object.entries(example.files)) files[path] = await readFile(`${web}examples/${file}`, "utf8");
  return {
    ...example,
    files,
    // The profile the command line writes for the same source and bindings.
    profile: await readFile(`${repo}tests/fixtures/standalone/cache.profile.yaml`, "utf8"),
  };
}

// The published binding wheels the Python tests use, so a test can run offline.
export async function fixtureWheels() {
  const folder = `${repo}tests/fixtures/wheels/`;
  const names = (await readdir(folder)).filter((name) => name.endsWith(".whl")).sort();
  return Promise.all(names.map(async (name) => ({ name, data: new Uint8Array(await readFile(folder + name)) })));
}

// loadInProcess loads the bundle's Pyodide in this Node process, exactly as
// worker.js does in a browser, and returns the same generate/resolve/detect
// calls as createWorkerProfiler(), so generateProfile() works with either.
export async function loadInProcess() {
  let loadPyodide;
  try {
    ({ loadPyodide } = await import(pathToFileURL(`${bundle}pyodide.mjs`).href));
  } catch {
    throw new Error(missingBundle);
  }
  const pyodide = await loadPyodide({ indexURL: bundle, lockFileURL: `${bundle}pyodide-lock.json`, stdout: () => {}, stderr: () => {} });
  await pyodide.loadPackage("runtimeconditions-profiler", { messageCallback: () => {}, errorCallback: () => {} });
  pyodide.FS.mkdirTree("/rc_wasm");
  for (const [file, module] of [["resolve.py", "rc_wasm_resolve"], ["glue.py", "rc_wasm_glue"]]) {
    pyodide.FS.writeFile(`/rc_wasm/${module}.py`, await readFile(bundle + file, "utf8"));
  }
  pyodide.runPython("import sys; sys.path.insert(0, '/rc_wasm')");
  const glue = pyodide.pyimport("rc_wasm_glue");
  const timed = async (work) => {
    const started = performance.now();
    const result = JSON.parse(await work());
    return { ...result, ms: Math.round(performance.now() - started) };
  };
  return {
    pyodide,
    info: { ...JSON.parse(glue.info()), pyodide: pyodide.version },
    async generate(sources, wheels, options = {}) {
      if (!options.name || !options.workloadUri) return { error: "profile name and workload URI are required", ms: 0 };
      return timed(() => glue.generate(
        typeof sources === "string" ? { "app.py": sources } : sources,
        wheels.map((wheel) => new Uint8Array(wheel)),
        options.name, options.workloadUri, options.workloadVersion ?? null,
      ));
    },
    async resolve(requirements, { index: from = index } = {}) {
      return timed(() => glue.resolve([...requirements], from));
    },
    async detect(sources, { index: from = index } = {}) {
      return JSON.parse(await glue.detect(typeof sources === "string" ? { "app.py": sources } : sources, from));
    },
  };
}
