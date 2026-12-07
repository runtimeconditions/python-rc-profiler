// Runs the WebAssembly bundle in Node: Pyodide loaded from the bundle, the
// profiler installed from it, and the same profile as the command line.
//
//   node --test test/wasm.test.mjs
//
// Needs wasm/web/bundle/ (wasm/testbed.sh build). Set RC_EXPECT_VERSION to
// require that profiler version in the bundle. The tests marked "PyPI" need
// network access to the package index; set RC_PYPI_INDEX to use another one.

import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile, readdir } from "node:fs/promises";
import { before, describe, test } from "node:test";
import { fetchWheels, generateProfile, normalizeSources } from "../profiler.js";
import { bundle, fixtureWheels, index, loadInProcess, readExample, repo, web } from "./helpers.mjs";

const sha256 = (data) => createHash("sha256").update(data).digest("hex");

describe("the bundle", () => {
  test("lists exactly the files it holds, with their digests", async () => {
    const lock = JSON.parse(await readFile(`${bundle}pyodide-lock.json`, "utf8"));
    const files = (await readdir(bundle)).sort();
    const wheels = files.filter((file) => file.endsWith(".whl"));
    assert.deepEqual(Object.values(lock.packages).map((entry) => entry.file_name).sort(), wheels);
    for (const entry of Object.values(lock.packages)) {
      assert.equal(sha256(await readFile(bundle + entry.file_name)), entry.sha256, entry.file_name);
    }
    assert.deepEqual(files.filter((file) => !file.endsWith(".whl")), [
      "THIRD-PARTY-NOTICES.md", "bundle.json", "glue.py", "profiler.js", "pyodide-lock.json", "pyodide.asm.mjs",
      "pyodide.asm.wasm", "pyodide.mjs", "python_stdlib.zip", "resolve.py", "worker.js",
    ]);
  });

  test("holds the same JavaScript and Python helpers as the source", async () => {
    for (const file of ["profiler.js", "worker.js", "resolve.py", "glue.py"]) {
      assert.equal(await readFile(bundle + file, "utf8"), await readFile(web + file, "utf8"), file);
    }
  });

  test("the profiler depends on every package bundled, and nothing more", async () => {
    const lock = JSON.parse(await readFile(`${bundle}pyodide-lock.json`, "utf8"));
    const seen = new Set();
    const visit = (name) => {
      if (seen.has(name)) return;
      seen.add(name);
      const key = Object.keys(lock.packages).find((candidate) => candidate.replace(/[-_.]+/g, "-") === name.replace(/[-_.]+/g, "-"));
      assert.ok(key, `pyodide-lock.json lacks ${name}`);
      lock.packages[key].depends.forEach(visit);
    };
    visit("runtimeconditions-profiler");
    assert.equal(seen.size, Object.keys(lock.packages).length);
  });

  test("the demo's example is the Python tests' example", async () => {
    assert.equal(await readFile(`${web}examples/app.py`, "utf8"), await readFile(`${repo}tests/fixtures/standalone/app.py`, "utf8"));
  });
});

describe("the profiler on Pyodide", () => {
  let profiler, example, wheels;

  before(async () => {
    profiler = await loadInProcess();
    example = await readExample();
    wheels = await fixtureWheels();
  });

  test("reports its version and Python", async () => {
    const info = JSON.parse(await readFile(`${bundle}bundle.json`, "utf8"));
    assert.equal(profiler.info.version, info.profiler);
    assert.equal(profiler.info.python, info.python);
    assert.match(profiler.info.python, /^3\.1[2-9]\./);
    // The release workflow sets this to check the version of the wheel bundled.
    if (process.env.RC_EXPECT_VERSION) assert.equal(profiler.info.version, process.env.RC_EXPECT_VERSION);
  });

  test("gives exactly the profile the command line gives", async () => {
    const result = await profiler.generate(example.files, wheels.map((wheel) => wheel.data), example.options);
    assert.equal(result.error, undefined);
    assert.equal(result.profile, example.profile);
    const profile = JSON.parse(result.profileJSON);
    assert.equal(profile.conditions[0].kind, "cache");
    assert.deepEqual(result.packages.map((item) => [item.distribution, item.version, item.direct]), [
      ["runtimeconditions-common-integrations", "0.3.0", true],
      ["runtimeconditions-env-configuration", "0.3.0", true],
    ]);
  });

  test("leaves the workload version out when none is given", async () => {
    const { workloadVersion, ...options } = example.options;
    const result = await profiler.generate(example.files, wheels.map((wheel) => wheel.data), options);
    assert.equal(result.profile, example.profile.replace(`  version: ${workloadVersion}\n`, ""));
  });

  test("reads a project of several files, ignoring tests", async () => {
    const files = {
      "src/orders/__init__.py": "",
      "src/orders/settings.py": 'CACHE_VARIABLE = "SESSION_CACHE_URL"\n',
      "src/orders/service.py": `from orders import settings\n${example.files["app.py"].replace('"REDIS_URL"', "settings.CACHE_VARIABLE")}`,
      "tests/test_service.py": "import not_installed\n",
    };
    const result = await profiler.generate(files, wheels.map((wheel) => wheel.data), example.options);
    assert.equal(result.error, undefined);
    assert.equal(result.profile, example.profile.replace("REDIS_URL", "SESSION_CACHE_URL"));
  });

  test("allows imports from the standard library", async () => {
    const source = `import os\nimport json\n${example.files["app.py"]}`;
    assert.equal((await profiler.generate({ "app.py": source }, wheels.map((wheel) => wheel.data), example.options)).profile, example.profile);
  });

  test("fails when a binding's dependency is missing", async () => {
    const env = wheels.find((wheel) => wheel.name.includes("env_configuration"));
    const result = await profiler.generate(example.files, [env.data], example.options);
    assert.match(result.error, /runtimeconditions-common-integrations/);
    assert.equal(result.profile, undefined);
  });

  test("names source files as they were given in errors", async () => {
    const result = await profiler.generate({ "pkg/app.py": example.files["app.py"].replace('"REDIS_URL"', "input()") },
      wheels.map((wheel) => wheel.data), example.options);
    assert.match(result.error, /^pkg\/app\.py:\d+:\d+: /);
    assert.doesNotMatch(result.error, /\/tmp\//);
  });

  test("refuses a wheel whose files do not match its RECORD", async () => {
    const tampered = wheels[0].data.slice();
    tampered[Math.floor(tampered.length / 2)] ^= 0xff;
    const result = await profiler.generate(example.files, [tampered, wheels[1].data], example.options);
    assert.ok(result.error, "a damaged wheel must not give a profile");
  });

  test("refuses unsafe source names and missing details", async () => {
    assert.match((await profiler.generate({ "../app.py": "" }, [], example.options)).error, /relative path/);
    assert.match((await profiler.generate(example.files, [], { name: "x" })).error, /workload URI are required/);
  });

  test("normalizes a single file's text into app.py", () => {
    assert.deepEqual(normalizeSources("x = 1\n"), { "app.py": "x = 1\n" });
    assert.throws(() => normalizeSources(["x"]), /sources must be/);
  });

  test("checks downloaded wheels against the index's SHA-256", async () => {
    const fake = async () => new Response(wheels[0].data);
    const wheel = { filename: wheels[0].name, url: "https://example.invalid/w.whl" };
    const [ok] = await fetchWheels([{ ...wheel, sha256: sha256(wheels[0].data) }], { fetch: fake });
    assert.equal(ok.bytes, wheels[0].data.byteLength);
    await assert.rejects(fetchWheels([{ ...wheel, sha256: "0".repeat(64) }], { fetch: fake }), /but the index published/);
  });

  test("PyPI: resolves the pinned bindings to the published wheels", async () => {
    const resolved = await profiler.resolve(["runtimeconditions-env-configuration==0.3.0"], { index });
    assert.equal(resolved.error, undefined);
    assert.deepEqual(resolved.wheels.map((wheel) => [wheel.name, wheel.version, wheel.sha256]), [
      ["runtimeconditions-common-integrations", "0.3.0", sha256(wheels[0].data)],
      ["runtimeconditions-env-configuration", "0.3.0", sha256(wheels[1].data)],
    ]);
  });

  test("PyPI: reports a requirement nothing meets", async () => {
    const resolved = await profiler.resolve(["runtimeconditions-env-configuration==0.0.1"], { index });
    assert.match(resolved.error, /no release of runtimeconditions-env-configuration meets/);
  });

  test("PyPI: finds the bindings from the imports", async () => {
    const found = await profiler.detect(example.files, { index });
    assert.deepEqual(found, { found: ["runtimeconditions-common-integrations", "runtimeconditions-env-configuration"], unknown: [] });
  });

  test("PyPI: the whole flow gives the command line's profile", async () => {
    const steps = [];
    const result = await generateProfile({
      sources: example.files, requirements: example.requirements, options: example.options, profiler, index,
      onProgress: (event) => steps.push(event.step),
    });
    assert.equal(result.error, undefined);
    assert.equal(result.profile, example.profile);
    assert.deepEqual(steps, ["resolved", "downloaded", "generated"]);
  });
});
