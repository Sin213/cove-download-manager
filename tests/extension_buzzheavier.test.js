const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const TOKEN = "signed_TEST-token.012~";
const URL_BH = `https://ts.buzzheavier.com/d/c0b3atqr4k4y?v=${TOKEN}`;
const CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/157.0.8103.39 Safari/537.36";
const SIZE = 204800;
const settle = async () => { await new Promise(setImmediate); await new Promise(setImmediate); };
function deferred() {
  let resolve;
  const promise = new Promise(yes => { resolve = yes; });
  return { promise, resolve };
}
function event() {
  const listeners = [];
  return { addListener: fn => listeners.push(fn), emit: (...args) => listeners.forEach(fn => fn(...args)) };
}
function item(overrides = {}) {
  return { id: 14, url: URL_BH, finalUrl: URL_BH, referrer: "https://buzzheavier.com/",
    mime: "application/octet-stream", totalBytes: SIZE, fileSize: SIZE, bytesReceived: 0,
    filename: "", state: "in_progress", paused: false, canResume: false, danger: "safe",
    exists: true, incognito: false, startTime: new Date().toISOString(), ...overrides };
}

// Minimal loadBackground-style VM, using the real onCreated listener and persistent
// storage across fresh workers. No network, real deadline, or native host is used.
function loadBackground({ settings = { minSizeBytes: 0 }, response = {}, native = { status: "ok" },
  ua = CHROME, store = {}, records = new Map(), permissionGate = null } = {}) {
  const calls = { native: [], fetch: [], pause: [], resume: [], cancel: [], erase: [],
    console: [], diag: [], notifications: [], order: [], bodyCancel: 0, bodyRead: 0 };
  const timers = new Map();
  let now = Date.now();
  let timerId = 0;
  const setTimer = (callback, ms) => { timers.set(++timerId, { callback, ms }); return timerId; };
  class DeadlineSignal extends AbortSignal {
    static timeout(ms) {
      const controller = new AbortController();
      setTimer(() => controller.abort(new DOMException("Timed out", "TimeoutError")), ms);
      return controller.signal;
    }
  }
  const created = event();
  const changed = event(), erased = event();
  const storage = {
    async get(key) { return key === "settings" ? (settings ? { settings } : {}) : { [key]: store[key] }; },
    async set(values) { Object.assign(store, values); },
    async remove(key) { delete store[key]; },
  };
  const browser = {
    downloads: { onCreated: created, onChanged: changed, onErased: erased,
      async pause(id) { calls.pause.push(id); calls.order.push("pause"); },
      async resume(id) { calls.resume.push(id); calls.order.push("resume"); },
      async cancel(id) {
        calls.cancel.push(id); calls.order.push("cancel");
        if (records.has(id)) records.set(id, { ...records.get(id), state: "interrupted" });
      },
      async erase(query) { calls.erase.push(query); records.delete(query.id); },
      async search(query) { return records.has(query.id) ? [records.get(query.id)] : []; },
    },
    runtime: { onMessage: event(), onInstalled: event(), lastError: null,
      getManifest: () => ({ version: "test" }), getURL: path => `chrome-extension://test/${path}`,
      async sendNativeMessage(_host, message) {
        if (message.action === "ping") return { status: "ok" };
        calls.native.push(message); calls.order.push("native");
        const result = await (typeof native === "function" ? native(message) : native);
        calls.order.push(`native:${result && result.status}`);
        return result;
      },
    },
    storage: { local: storage, session: storage, onChanged: event() },
    action: { async setBadgeText() {}, async setBadgeBackgroundColor() {} },
    contextMenus: { create(_props, callback) { if (callback) callback(); },
      async removeAll(callback) { if (callback) callback(); }, onClicked: event() },
    commands: { onCommand: event() }, permissions: { async getAll() {
      if (permissionGate) await permissionGate.promise;
      return {};
    } },
    notifications: { async create(value) { calls.notifications.push(value); } },
    tabs: { onRemoved: event(), onUpdated: event(), async query() { return []; } },
  };
  const context = vm.createContext({ browser, navigator: { userAgent: ua }, URL, Headers,
    Date: class extends Date { static now() { return now; } },
    AbortController, AbortSignal: DeadlineSignal, DOMException,
    setTimeout: setTimer, clearTimeout: id => timers.delete(id),
    console: Object.fromEntries(["log", "error", "warn", "info", "debug"].map(
      level => [level, (...args) => calls.console.push({ level, args })])),
    async fetch(url, init) {
      calls.fetch.push({ url, init }); calls.order.push("probe");
      if (response.error) throw new Error(response.error);
      if (response.hang) return new Promise((_resolve, reject) => {
        if (init.signal.aborted) reject(init.signal.reason);
        else init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true });
      });
      if (response.gate) await response.gate.promise;
      const headers = new Headers({ "content-type": "application/octet-stream",
        "content-range": `bytes 0-0/${SIZE}`,
        "content-disposition": "attachment; filename=\"fallback.bin\"; filename*=UTF-8''cove-test-200k.bin",
        ...response.headers });
      for (const key of response.omit || []) headers.delete(key);
      const body = { async cancel() { calls.bodyCancel++; }, getReader() {
        return { async read() { calls.bodyRead++; throw new Error("Probe must not consume the file"); },
          async cancel() { calls.bodyCancel++; }, releaseLock() {} };
      } };
      return { status: response.status ?? 206, ok: [200, 206].includes(response.status ?? 206),
        type: response.type || "basic", redirected: !!response.redirected, headers, body,
        async text() { calls.bodyRead++; throw new Error("Probe must not consume the file"); },
        async arrayBuffer() { calls.bodyRead++; throw new Error("Probe must not consume the file"); } };
    },
    // Capture raw diagnostic fields before any reporting redaction can hide leaks.
    CoveDiag: { browserLabel: () => "Chrome", createDiagnostics: () => ({
      async load() {}, record: (...args) => calls.diag.push(args), flush() {}, setEnvironment() {},
    }) },
  });
  vm.runInContext(fs.readFileSync("extension/background.js", "utf8"), context,
    { filename: "extension/background.js" });
  return { calls, context, store, records,
    emit(download = item()) { records.set(download.id, download); created.emit(download); },
    advance(ms) { now += ms; },
    end(state, id = 14) {
      if (state === "erased") erased.emit(id);
      else changed.emit({ id, state: { current: state } });
    },
    fireDeadline(ms = 10000) {
      for (const [id, timer] of [...timers]) if (timer.ms === ms) {
        timers.delete(id); timer.callback();
      }
    },
    hasDeadline: (ms = 10000) => [...timers.values()].some(timer => timer.ms === ms),
  };
}
async function run(options, download = item()) {
  const loaded = loadBackground(options);
  await settle(); loaded.emit(download); await settle();
  return loaded;
}
function untouched(calls) {
  for (const key of ["fetch", "native", "pause", "resume", "cancel", "erase"]) {
    assert.equal(calls[key].length, 0, `${key}: browser download must be untouched`);
  }
}
function kept(calls) {
  assert.deepEqual(calls.pause, [14]); assert.deepEqual(calls.resume, [14]);
  assert.deepEqual(calls.cancel, []); assert.deepEqual(calls.erase, []);
}
const permissive = { minSizeBytes: 0, interceptExtensions: [] };

test("A real Chrome delivery uses CD filename and exact native payload once", async () => {
  const { calls } = await run();
  assert.equal(calls.native.length, 1, "extensionless delivery must reach native host");
  assert.deepEqual(JSON.parse(JSON.stringify(calls.native[0])), { action: "download", url: URL_BH,
    filename: "cove-test-200k.bin", referrer: "https://buzzheavier.com/", fileSize: SIZE, userAgent: CHROME });
  assert.equal(calls.fetch.length, 1); assert.deepEqual(calls.cancel, [14]);
  assert.deepEqual(calls.erase.map(query => query.id), [14]); assert.deepEqual(calls.resume, []);
  assert.ok(calls.order.indexOf("pause") < calls.order.indexOf("probe"));
  assert.ok(calls.order.indexOf("native:ok") < calls.order.indexOf("cancel"));
});

test("B malformed and non-delivery original URLs never probe or bypass allowlist", async () => {
  const paths = ["/c0b3atqr4k4y", "/d/", "/d/a/b", "/d/abc12", `/d/${"a".repeat(33)}`,
    "/d/abcdef/extra", "/x/../d/abcdef", "/%2e/d/abcdef", "/d/abc%64ef"];
  const hosts = ["buzzheavier.com", "www.buzzheavier.com", "w.buzzheavier.com",
    "ts.buzzheavier.com.evil.test", "evilbuzzheavier.com", "a.b.buzzheavier.com",
    "-ts.buzzheavier.com", "ts-.buzzheavier.com", `${"a".repeat(64)}.buzzheavier.com`,
    "ts.buzzheavier.com.", "TS.buzzheavier.com", "ts.buzzheavier\u3002com", "t\u017f.buzzheavier.com",
    "xn--bcher-kva.buzzheavier.com:8443", "user@ts.buzzheavier.com", "ts.buzzheavier.com:444"];
  const urls = [...hosts.map(host => `https://${host}/d/abcdef`),
    ...paths.map(path => `https://ts.buzzheavier.com${path}`),
    "http://ts.buzzheavier.com/d/abcdef", "https://ts.buzzheavier.com\\d\\abcdef",
    ` ${URL_BH}`, `${URL_BH} `, "https://t\ns.buzzheavier.com/d/abcdef",
    "https://ts.buzzheavier.com/d/abc\u0000def", `${URL_BH}&x=1`, `${URL_BH}&v=two`,
    `${URL_BH}#fragment`, `${URL_BH}#`, "https://ts.buzzheavier.com/d/abcdef?v=",
    "https://ts.buzzheavier.com/d/abcdef?other=token", "https://ts.buzzheavier.com/d/abcdef?v=a%2Eb",
    `https://ts.buzzheavier.com/d/abcdef?v=${"x".repeat(513)}`];
  for (const url of urls) {
    const { calls } = await run(undefined, item({ url, finalUrl: url }));
    assert.doesNotThrow(() => untouched(calls), JSON.stringify(url));
  }
});

test("B valid host path and token boundary variants are delivered", async () => {
  for (const url of ["https://a.buzzheavier.com/d/ABC123", "https://a-1.buzzheavier.com:443/d/ABC123?v=a._~-",
    `https://${"a".repeat(63)}.buzzheavier.com/d/${"Z".repeat(32)}?v=${"x".repeat(512)}`]) {
    const { calls } = await run(undefined, item({ url, finalUrl: url }));
    assert.equal(calls.native.length, 1, url); assert.equal(calls.fetch.length, 1);
  }
});

test("C default settings admit large Buzzheavier but drop ordinary extensionless URL", async () => {
  untouched((await run({ settings: null }, item({ url: "https://example.test/d/abcdef", totalBytes: 2097152 }))).calls);
  const { calls } = await run({ settings: null, response: { headers: { "content-range": "bytes 0-0/2097152" } } },
    item({ totalBytes: 2097152 }));
  assert.equal(calls.native.length, 1); assert.equal(calls.native[0].fileSize, 2097152);
});

test("D existing browser filename basename wins over CD", async () => {
  const { calls } = await run({ settings: permissive }, item({ filename: "C:\\Downloads\\chosen.zip" }));
  assert.equal(calls.native[0].filename, "chosen.zip"); assert.equal(calls.fetch.length, 1);
});
test("D CD prefers UTF-8 filename star and falls back to quoted filename", async () => {
  for (const [cd, expected] of [["attachment; filename=\"fallback.bin\"; filename*=UTF-8''caf%C3%A9.bin", "café.bin"],
    ["attachment; filename=\"plain.bin\"", "plain.bin"]]) {
    const { calls } = await run({ settings: permissive, response: { headers: { "content-disposition": cd } } });
    assert.equal(calls.native[0].filename, expected);
  }
});
test("D unsafe or absent CD filenames become null", async () => {
  for (const value of ["../bad.bin", "dir/bad.bin", "dir\\bad.bin", "a..b", "CON", "nul.txt", "COM1.bin",
    "LPT9", "bad.", "bad ", "x".repeat(256), "bad%00.bin", "bad%0A.bin", "bad%2Fname.bin"]) {
    const cd = value.includes("%") ? `attachment; filename*=UTF-8''${value}` : `attachment; filename="${value}"`;
    const { calls } = await run({ settings: permissive, response: { headers: { "content-disposition": cd } } });
    assert.equal(calls.fetch.length, 1); assert.equal(calls.native[0].filename, null, value);
  }
  const { calls } = await run({ settings: permissive, response: { omit: ["content-disposition"] } });
  assert.equal(calls.native[0].filename, null);
});
test("D unknown browser size uses positive probe total", async () => {
  for (const totalBytes of [0, -1]) {
    const { calls } = await run({ settings: permissive }, item({ totalBytes }));
    assert.equal(calls.native[0].fileSize, SIZE);
  }
});
test("D 200 with matching Content-Length is accepted", async () => {
  const { calls } = await run({ settings: permissive, response: { status: 200,
    omit: ["content-range"], headers: { "content-length": String(SIZE) } } });
  assert.equal(calls.fetch.length, 1); assert.equal(calls.native.length, 1);
  assert.equal(calls.native[0].fileSize, SIZE);
});

const refused = [
  ["browser size mismatch", { headers: { "content-range": "bytes 0-0/204801" } }],
  ["HTML 200", { status: 200, omit: ["content-range"], headers: { "content-type": "text/html", "content-length": String(SIZE) } }],
  ["text plain", { headers: { "content-type": "text/plain" } }],
  ["XHTML", { headers: { "content-type": "application/xhtml+xml" } }],
  ["JSON", { headers: { "content-type": "application/json" } }],
  ...[403, 404, 500, 302].map(status => [`status ${status}`, { status }]),
  ["opaque redirect", { status: 0, type: "opaqueredirect" }],
  ["network error", { error: `network failed ${URL_BH}` }],
  ["missing length", { omit: ["content-range", "content-length"] }],
  ["zero length", { headers: { "content-range": "bytes 0-0/0", "content-length": "0" } }],
  ["unsafe total", { headers: { "content-range": "bytes 0-0/9007199254740992" } }],
  ["malformed range", { headers: { "content-range": `bytes 1-1/${SIZE}` } }],
];
for (const [name, response] of refused) test(`E refusal: ${name}; keep Chrome and release dedup`, async () => {
  const loaded = await run({ settings: permissive, response });
  assert.equal(loaded.calls.native.length, 0, "unproved delivery must never reach native");
  assert.equal(loaded.calls.fetch.length, 1); kept(loaded.calls);
  loaded.emit(item({ id: 15 })); await settle();
  assert.equal(loaded.calls.fetch.length, 2, "failure must release URL dedup for retry");
  assert.deepEqual(loaded.calls.resume, [14, 15]);
});
test("E timeout aborts at ten seconds and resumes without native or cancel", async () => {
  const loaded = await run({ settings: permissive, response: { hang: true } });
  assert.equal(loaded.calls.native.length, 0, "pending proof cannot send native");
  assert.equal(loaded.calls.fetch.length, 1); assert.equal(loaded.hasDeadline(), true);
  assert.deepEqual(loaded.calls.cancel, []); loaded.fireDeadline(); await settle();
  assert.equal(loaded.calls.fetch[0].init.signal.aborted, true); kept(loaded.calls);
  loaded.emit(item({ id: 15 })); await settle(); assert.equal(loaded.calls.fetch.length, 2);
  loaded.fireDeadline(); await settle(); assert.deepEqual(loaded.calls.resume, [14, 15]);
});

for (const name of ["error", "null", "throws", "offline"]) test(`F native ${name} keeps Chrome`, async () => {
  const native = name === "error" ? { status: "error" } : name === "null" ? null : () => {
    throw new Error(name === "offline" ? "Specified native messaging host not found" : "native failure");
  };
  const { calls } = await run({ settings: permissive, native });
  assert.equal(calls.native.length, 1); kept(calls);
});
test("G fast duplicate and post-ack replay send and probe once", async () => {
  const loaded = loadBackground({ settings: permissive }); await settle();
  loaded.emit(item()); loaded.emit(item({ id: 15 })); await settle();
  loaded.emit(item()); await settle();
  assert.equal(loaded.calls.native.length, 1); assert.equal(loaded.calls.fetch.length, 1);
});
test("G duplicate during native wait never cancels early", async () => {
  const gate = deferred(); const loaded = await run({ settings: permissive, native: () => gate.promise });
  loaded.emit(item({ id: 15 })); await settle();
  const snapshot = [loaded.calls.native.length, loaded.calls.fetch.length, loaded.calls.cancel.length];
  gate.resolve({ status: "ok" }); await settle();
  assert.deepEqual(snapshot, [1, 1, 0]); assert.deepEqual(loaded.calls.cancel, [14]);
});
test("G complete and old replay items remain untouched", async () => {
  for (const overrides of [{ state: "complete" }, { state: "interrupted" },
    { startTime: new Date(Date.now() - 60000).toISOString() }]) untouched((await run({ settings: permissive }, item(overrides))).calls);
});
test("G fresh worker does not resend cancelled browser history", async () => {
  const first = await run({ settings: permissive });
  assert.equal(first.calls.native.length, 1);
  const replay = first.records.get(14); // Chrome retains cancelled history until erase; recreate that event.
  const second = await run({ settings: permissive, store: first.store }, replay || item({ state: "interrupted" }));
  untouched(second.calls);
});
test("H enabled domain size MIME and normal-context guards remain active", async () => {
  const fixtures = [[{ enabled: false }, {}], [{ excludedDomains: ["buzzheavier.com"] }, {}],
    [{ minSizeBytes: 1048576 }, {}], [{}, { incognito: true }], [{}, { incognito: undefined }],
    ...["text/html", "text/plain", "application/xhtml+xml", "application/json"].map(mime => [{}, { mime }])];
  for (const [settings, overrides] of fixtures) {
    untouched((await run({ settings: { ...permissive, ...settings } }, item(overrides))).calls);
  }
});
test("H unknown size proceeds even under default minimum", async () => {
  const { calls } = await run({ settings: null }, item({ totalBytes: -1 }));
  assert.equal(calls.native.length, 1); assert.equal(calls.native[0].fileSize, SIZE);
});
test("H probe sends only Range without credentials or redirect and cancels body", async () => {
  const { calls } = await run({ settings: permissive });
  assert.equal(calls.fetch.length, 1);
  const { url, init } = calls.fetch[0]; assert.equal(url, URL_BH);
  assert.equal(init.method, "GET"); assert.equal(init.credentials, "omit");
  assert.equal(init.redirect, "manual"); assert.equal(init.cache, "no-store");
  assert.equal(init.referrerPolicy, "no-referrer"); assert.ok(init.signal instanceof AbortSignal);
  assert.deepEqual([...new Headers(init.headers)], [["range", "bytes=0-0"]]);
  assert.equal(calls.bodyRead, 0); assert.ok(calls.bodyCancel > 0 || init.signal.aborted);
});
test("H URL token never appears in console diagnostics or notifications", async () => {
  for (const native of [{ status: "ok" }, { status: "error", message: URL_BH },
    () => { throw new Error(`unavailable ${URL_BH}`); }]) {
    const { calls } = await run({ settings: permissive, native, response: { omit: ["content-disposition"] } });
    assert.equal(calls.native.length, 1);
    const output = JSON.stringify([calls.console, calls.diag, calls.notifications]);
    assert.equal(output.includes(URL_BH), false, "full URL must stay private");
    assert.equal(output.includes(TOKEN), false, "signed token must stay private");
  }
});
test("I Firefox retains original extension filter without Buzzheavier probing", async () => {
  const ua = "Mozilla/5.0 Firefox/159.0";
  untouched((await run({ ua })).calls);
  const { calls } = await run({ ua, settings: permissive }, item({ filename: "chosen.zip" }));
  assert.equal(calls.native.length, 1); assert.equal(calls.fetch.length, 0);
  assert.equal(calls.native[0].filename, "chosen.zip");
});
test("J manifests preserve browser capabilities without Buzzheavier-specific scripts", () => {
  const chrome = JSON.parse(fs.readFileSync("extension/manifest.chrome.json", "utf8"));
  assert.equal(chrome.manifest_version, 3);
  assert.deepEqual(chrome.permissions, ["downloads", "contextMenus", "nativeMessaging", "notifications", "storage"]);
  assert.deepEqual(chrome.host_permissions, ["<all_urls>"]);
  assert.equal(chrome.background.service_worker, "background.js");
  for (const content of chrome.content_scripts || []) {
    for (const script of content.js || []) assert.doesNotMatch(script, /buzzheavier/i);
  }
  const firefoxText = fs.readFileSync("extension/manifest.json", "utf8");
  assert.doesNotThrow(() => JSON.parse(firefoxText));
  assert.doesNotMatch(firefoxText, /buzzheavier/i);
});

for (const stage of ["probe", "native"]) test(`R1 duplicate after dedup expiry during ${stage} stays single`, async () => {
  const gate = deferred();
  const loaded = await run({ response: stage === "probe" ? { gate } : {},
    native: stage === "native" ? () => gate.promise : { status: "ok" } });
  loaded.advance(6001); loaded.emit(item({ id: 15 })); await settle();
  gate.resolve({ status: "ok" }); await settle();
  assert.equal(loaded.calls.fetch.length, 1, "pending handoff must survive the five-second dedup expiry");
  assert.equal(loaded.calls.native.length, 1); assert.deepEqual(loaded.calls.cancel, [14]);
});
test("R1 refused probe and native attempts release the in-flight guard", async () => {
  for (const options of [{ response: { status: 403 } }, { native: { status: "error" } }]) {
    const loaded = await run(options); kept(loaded.calls);
    loaded.emit(item({ id: 15 })); await settle();
    assert.equal(loaded.calls.fetch.length, 2); assert.deepEqual(loaded.calls.resume, [14, 15]);
  }
});
test("R2 native never replies: thirty-second deadline resumes and permits retry", async () => {
  const loaded = await run({ native: () => new Promise(() => {}) });
  loaded.fireDeadline(30000); await settle(); kept(loaded.calls);
  assert.equal(loaded.hasDeadline(30000), false);
  loaded.emit(item({ id: 15 })); await settle();
  assert.equal(loaded.calls.fetch.length, 2); assert.equal(loaded.calls.native.length, 2);
  loaded.fireDeadline(30000); await settle(); assert.deepEqual(loaded.calls.resume, [14, 15]);
});
test("R2 native success after timeout cannot cancel or erase Chrome", async () => {
  const gate = deferred(); const loaded = await run({ native: () => gate.promise });
  loaded.fireDeadline(30000); await settle(); kept(loaded.calls);
  gate.resolve({ status: "ok" }); await settle(); kept(loaded.calls);
});
for (const stage of ["probe", "user-agent lookup"]) {
  for (const state of ["interrupted", "complete", "erased"]) {
    test(`R3 ${state} during ${stage} prevents dispatch and releases guard`, async () => {
      const gate = deferred();
      const loaded = await run(stage === "probe" ? { response: { gate } } : { permissionGate: gate });
      assert.equal(loaded.calls.fetch.length, 1); assert.equal(loaded.calls.native.length, 0);
      loaded.end(state); await settle(); gate.resolve(); await settle();
      assert.equal(loaded.calls.native.length, 0, "terminal browser item cannot be sent after an async lookup");
      for (const key of ["resume", "cancel", "erase"]) assert.deepEqual(loaded.calls[key], []);
      loaded.advance(6001); loaded.emit(item({ id: 15 })); await settle();
      assert.equal(loaded.calls.fetch.length, 2); assert.equal(loaded.calls.native.length, 1);
      assert.deepEqual(loaded.calls.cancel, [15]);
    });
  }
}
for (const name of ["file.bin:payload", "COM\u00b9.txt", "LPT\u00b2.bin", "a<b>.bin"]) {
  test(`R4 unsafe Windows filename ${name} is null`, async () => {
    const { calls } = await run({ response: { headers: {
      "content-disposition": `attachment; filename*=UTF-8''${encodeURIComponent(name)}`,
    } } });
    assert.equal(calls.native.length, 1); assert.equal(calls.native[0].filename, null);
  });
}
test("R4 all Windows-invalid characters and superscript devices are rejected; Unicode remains usable", async () => {
  for (const name of ['a>b.bin', 'a"b.bin', "a|b.bin", "a?b.bin", "a*b.bin", "COM\u00b2", "COM\u00b3.bin",
    "LPT\u00b9.txt", "LPT\u00b3.bin", "caf\u00e9.bin"]) {
    const { calls } = await run({ response: { headers: {
      "content-disposition": `attachment; filename*=UTF-8''${encodeURIComponent(name)}`,
    } } });
    assert.equal(calls.native[0].filename, name === "caf\u00e9.bin" ? name : null, name);
  }
});
test("R5 206 without Content-Range cannot use Content-Length as unknown total", async () => {
  const { calls } = await run({ response: { omit: ["content-range"], headers: { "content-length": "1" } } },
    item({ totalBytes: 0 }));
  assert.equal(calls.native.length, 0); kept(calls);
});
test("R5 206 foreign Content-Range is refused despite usable Content-Length", async () => {
  const { calls } = await run({ response: { headers: { "content-range": "bytes 5-5/10", "content-length": "10" } } },
    item({ totalBytes: -1 }));
  assert.equal(calls.native.length, 0); kept(calls);
});
