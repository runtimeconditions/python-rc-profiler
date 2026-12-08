// Runs the Python profiler on Pyodide, off the page's main thread.
//
// Messages in:  {id, type: "init", base}                       base: the bundle folder's URL
//               {id, type: "generate", sources, wheels, options}
//               {id, type: "resolve", requirements, index}
//               {id, type: "detect", sources, index}
// Messages out: {id, type: "ready", version, python, pyodide}
//               {id, type: "result", result, ms}
//               {id, type: "error", message}
//
// This is a module worker: Pyodide only runs in module workers.

let pyodide;
let profiler;

async function start(base) {
  const { loadPyodide } = await import(new URL("pyodide.mjs", base).href);
  pyodide = await loadPyodide({
    indexURL: base,
    // The bundle's lock file lists only bundled packages, each with its SHA-256,
    // so nothing can be fetched from anywhere else.
    lockFileURL: new URL("pyodide-lock.json", base).href,
    stdout: () => {},
    stderr: () => {},
  });
  await pyodide.loadPackage("runtimeconditions-profiler", { messageCallback: () => {}, errorCallback: () => {} });
  // resolve.py and glue.py become the modules rc_wasm_resolve and rc_wasm_glue.
  pyodide.FS.mkdirTree("/rc_wasm");
  for (const [file, module] of [["resolve.py", "rc_wasm_resolve"], ["glue.py", "rc_wasm_glue"]]) {
    const response = await fetch(new URL(file, base));
    if (!response.ok) throw new Error(`${file}: HTTP ${response.status}`);
    pyodide.FS.writeFile(`/rc_wasm/${module}.py`, await response.text());
  }
  pyodide.runPython("import sys; sys.path.insert(0, '/rc_wasm')");
  const glue = pyodide.pyimport("rc_wasm_glue");
  profiler = { generate: glue.generate, resolve: glue.resolve, detect: glue.detect, info: JSON.parse(glue.info()) };
}

self.onmessage = async ({ data }) => {
  const { id } = data;
  try {
    if (data.type === "init") {
      await start(data.base);
      self.postMessage({ id, type: "ready", ...profiler.info, pyodide: pyodide.version });
      return;
    }
    if (!profiler) throw new Error("the profiler is not loaded");
    const started = performance.now();
    let result;
    if (data.type === "generate") {
      const options = data.options ?? {};
      result = profiler.generate(
        data.sources,
        data.wheels,
        String(options.name ?? ""),
        String(options.workloadUri ?? ""),
        options.workloadVersion ? String(options.workloadVersion) : null,
      );
    } else if (data.type === "resolve") {
      result = await profiler.resolve(data.requirements, data.index);
    } else if (data.type === "detect") {
      result = await profiler.detect(data.sources, data.index);
    } else {
      throw new Error(`unknown message type ${data.type}`);
    }
    self.postMessage({ id, type: "result", result: JSON.parse(result), ms: Math.round(performance.now() - started) });
  } catch (error) {
    self.postMessage({ id, type: "error", message: String(error?.message ?? error) });
  }
};
