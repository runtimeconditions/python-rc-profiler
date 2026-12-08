// Browser helpers for the Python profiler's WebAssembly build.
//
// The profiler runs on Pyodide in a Web Worker. It takes the workload's Python
// source files and one wheel per binding distribution, and does no network
// access of its own. This file does the rest:
//
//   createWorkerProfiler()    starts the profiler in a worker
//   profiler.detect(sources)  binding distributions guessed from the imports
//   profiler.resolve(reqs)    the wheels those need, chosen as pip would
//   fetchWheels(wheels)       downloads them and checks their SHA-256
//   generateProfile(...)      all of the above in one call
//
// Network calls take an injectable fetch, and the index defaults to PyPI.

export const DEFAULT_INDEX = "https://pypi.org/pypi";

// startWorker starts the module worker at url. Browsers only start a worker
// from the page's own origin, so a worker hosted elsewhere (such as
// https://runtimeconditions.io/wasm/) is started through a one-line
// same-origin bootstrap that imports it, which may cross origins. A page whose
// Content-Security-Policy blocks blob: workers must host the files itself.
function startWorker(url) {
  if (!globalThis.location || url.origin === globalThis.location.origin) return new Worker(url, { type: "module" });
  const bootstrap = new Blob([`import ${JSON.stringify(url.href)};`], { type: "text/javascript" });
  const bootstrapURL = URL.createObjectURL(bootstrap);
  try {
    return new Worker(bootstrapURL, { type: "module" });
  } finally {
    URL.revokeObjectURL(bootstrapURL);
  }
}

// normalizeSources accepts one file's text, which becomes app.py, or an object
// of {path: text} for a whole project.
export function normalizeSources(sources) {
  if (typeof sources === "string") return { "app.py": sources };
  if (!sources || typeof sources !== "object" || Array.isArray(sources)) {
    throw new Error("sources must be a Python file's text or an object of {path: text}");
  }
  return { ...sources };
}

// createWorkerProfiler loads the profiler in a Web Worker, so loading Python
// and generating a profile never block the page. By default the worker and
// Pyodide are the files beside this profiler.js, wherever it is served from;
// a baseURL or workerURL given here is resolved against the page.
export function createWorkerProfiler({ workerURL, baseURL } = {}) {
  const page = globalThis.location?.href;
  const base = baseURL === undefined ? new URL(".", import.meta.url) : new URL(baseURL, page);
  const worker = startWorker(workerURL === undefined ? new URL("worker.js", base) : new URL(workerURL, page));
  const pending = new Map();
  let nextID = 0;
  const call = (message, transfer = []) =>
    new Promise((resolve, reject) => {
      const id = nextID++;
      pending.set(id, { resolve, reject });
      worker.postMessage({ ...message, id }, transfer);
    });
  worker.onmessage = ({ data }) => {
    const waiter = pending.get(data.id);
    if (!waiter) return;
    pending.delete(data.id);
    if (data.type === "error") waiter.reject(new Error(data.message));
    else waiter.resolve(data);
  };
  worker.onerror = (event) => {
    for (const waiter of pending.values()) waiter.reject(new Error(event.message || "profiler worker failed"));
    pending.clear();
  };
  const ready = call({ type: "init", base: base.href });
  return {
    ready: ready.then(({ version, python, pyodide }) => ({ version, python, pyodide })),
    async generate(sources, wheels, options = {}) {
      await ready;
      if (!options.name || !options.workloadUri) return { error: "profile name and workload URI are required", ms: 0 };
      const copies = wheels.map((wheel) => new Uint8Array(wheel).slice());
      const { result, ms } = await call(
        { type: "generate", sources: normalizeSources(sources), wheels: copies, options },
        copies.map((copy) => copy.buffer),
      );
      return { ...result, ms };
    },
    async resolve(requirements, { index = DEFAULT_INDEX } = {}) {
      await ready;
      const { result, ms } = await call({ type: "resolve", requirements: [...requirements], index });
      return { ...result, ms };
    },
    async detect(sources, { index = DEFAULT_INDEX } = {}) {
      await ready;
      const { result } = await call({ type: "detect", sources: normalizeSources(sources), index });
      return result;
    },
    terminate() {
      worker.terminate();
    },
  };
}

async function sha256Hex(data) {
  const digest = await crypto.subtle.digest("SHA-256", data);
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

// fetchWheels downloads each chosen wheel and checks it against the SHA-256
// the index published for it.
export async function fetchWheels(wheels, { fetch: fetchImpl = globalThis.fetch } = {}) {
  return Promise.all(
    wheels.map(async (wheel) => {
      const response = await fetchImpl(wheel.url);
      if (!response.ok) throw new Error(`${wheel.filename}: HTTP ${response.status}`);
      const data = new Uint8Array(await response.arrayBuffer());
      const actual = await sha256Hex(data);
      if (actual !== wheel.sha256) {
        throw new Error(`${wheel.filename} has SHA-256 ${actual}, but the index published ${wheel.sha256}`);
      }
      return { ...wheel, data, bytes: data.byteLength };
    }),
  );
}

// generateProfile runs the whole flow: take the requirements (or guess them
// from the imports when none are given), resolve the wheels they need,
// download them and generate the profile. It resolves to the profiler's result
// plus `wheels`, the wheels that were used; a profiler error is in
// result.error, while a network or resolution failure rejects.
// onProgress receives {step, ...details} as each stage finishes.
export async function generateProfile({
  sources,
  requirements = [],
  options,
  profiler,
  index = DEFAULT_INDEX,
  fetch: fetchImpl = globalThis.fetch,
  onProgress = () => {},
}) {
  const files = normalizeSources(sources);
  let wanted = requirements.map((item) => String(item).trim()).filter(Boolean);
  if (wanted.length === 0) {
    const { found, unknown } = await profiler.detect(files, { index });
    if (found.length === 0) {
      throw new Error(`no binding distribution on the index matches the imports${unknown.length ? ` (${unknown.join(", ")})` : ""}`);
    }
    wanted = found;
    onProgress({ step: "detected", requirements: found, unknown });
  }
  const resolved = await profiler.resolve(wanted, { index });
  if (resolved.error) throw new Error(resolved.error);
  onProgress({ step: "resolved", wheels: resolved.wheels });
  const downloaded = await fetchWheels(resolved.wheels, { fetch: fetchImpl });
  onProgress({ step: "downloaded", wheels: downloaded.map(({ data, ...wheel }) => wheel) });
  const result = await profiler.generate(files, downloaded.map((wheel) => wheel.data), options);
  onProgress({ step: "generated", ms: result.ms, error: result.error });
  return { ...result, wheels: resolved.wheels };
}
