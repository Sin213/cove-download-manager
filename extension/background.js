// extension/background.js

// Cross-browser shim: Firefox exposes `browser` (promise-based); Chromium
// exposes `chrome`. Chrome MV3 APIs used here are all promise-based, so the
// same code runs on both.
const browser = globalThis.browser || globalThis.chrome;

const HOST_NAME = "cove_download_manager";

// ---- Diagnostics ----
//
// The background context owns the extension's diagnostic ring. It is the only
// context that outlives a popup closing or a tab navigating, and it is still
// running when Cove is not - which is exactly the failure the user needs to be
// able to report. Content scripts and the popup send their events here rather
// than keeping rings of their own.
//
// extension/diagnostics.js is loaded by the browser, not imported: the
// manifest lists one background script, so this picks whichever loader the
// current browser offers. Anything recorded before it lands is buffered.

let coveDiag = null;
let diagPendingAppVersion = null;
// Resolves once diagnostics exist and their stored ring has been hydrated.
// A report served before that would be missing the previous session.
let resolveDiagReady = null;
const diagReady = new Promise((resolve) => { resolveDiagReady = resolve; });
const diagPending = [];
const DIAG_PENDING_MAX = 100;
let diagFlushTimer = null;

function diagFlushSoon() {
  if (diagFlushTimer || !coveDiag) return;
  diagFlushTimer = setTimeout(() => {
    diagFlushTimer = null;
    try {
      coveDiag.flush();
    } catch (e) { /* diagnostics never break a download */ }
  }, 1000);
}

function diagRecord(component, event, level, fields, requestId) {
  try {
    if (!coveDiag) {
      diagPending.push([component, event, level, fields, requestId]);
      if (diagPending.length > DIAG_PENDING_MAX) diagPending.shift();
      return;
    }
    coveDiag.record(component, event, level, fields, requestId);
    diagFlushSoon();
  } catch (e) { /* diagnostics never break a download */ }
}

function diagSetAppVersion(version) {
  try {
    if (coveDiag) coveDiag.setEnvironment({ appVersion: version });
    else diagPendingAppVersion = version;
  } catch (e) { /* diagnostics never break a download */ }
}

function diagInit() {
  if (coveDiag || typeof CoveDiag === "undefined") return;
  try {
    coveDiag = CoveDiag.createDiagnostics({
      storage: browser.storage.local,
      context: "background",
      version: (browser.runtime.getManifest && browser.runtime.getManifest().version) ||
        "unknown",
      browser: CoveDiag.browserLabel(navigator && navigator.userAgent),
    });
    if (diagPendingAppVersion) {
      coveDiag.setEnvironment({ appVersion: diagPendingAppVersion });
      diagPendingAppVersion = null;
    }
    Promise.resolve(coveDiag.load()).then(() => {
      const pending = diagPending.splice(0, diagPending.length);
      for (const entry of pending) coveDiag.record(...entry);
      diagFlushSoon();
    }).catch(() => {}).then(() => resolveDiagReady());
  } catch (e) {
    coveDiag = null;
    resolveDiagReady();
  }
}

function diagLoadScript() {
  try {
    if (typeof CoveDiag !== "undefined") {
      diagInit();
      return;
    }
    if (typeof importScripts === "function") {
      importScripts("diagnostics.js");
      diagInit();
      return;
    }
    if (typeof document !== "undefined" && document.head) {
      const element = document.createElement("script");
      element.src = browser.runtime.getURL("diagnostics.js");
      element.onload = diagInit;
      element.onerror = () => resolveDiagReady();
      document.head.appendChild(element);
      return;
    }
    // No loader at all: nothing will ever hydrate, so unblock the waiters.
    resolveDiagReady();
  } catch (e) {
    // Diagnostics are optional, downloads are not.
    resolveDiagReady();
  }
}

diagLoadScript();

// ---- Media ----
//
// The media runtime is two scripts: media-core.js, which publishes CoveMedia,
// and a per-browser capability it resolves - media-sites.js on Firefox,
// media-chrome.js on Chrome. Firefox's MV2 manifest lists both ahead of this
// script, so they are already loaded by the time this runs. Chrome's MV3
// manifest can name a single service worker file, so this script is the
// loader there.
//
// Synchronously, during ordinary top-level evaluation. An MV3 worker is woken
// by the event it has to serve and gets no install or startup event on that
// path, so anything deferred to onInstalled, onStartup, a later message or an
// asynchronous fetch would leave a woken worker answering a pill click, and
// registering a context menu, as if the build shipped no media at all.

function mediaLoadScripts() {
  // Firefox: the manifest already did it. Also the guard that keeps a worker
  // restart from importing twice on a context that somehow kept the binding.
  if (typeof CoveMedia !== "undefined") return;
  // No importScripts and nothing preloaded: a build with no media runtime.
  // Everything downstream already degrades to links and images.
  if (typeof importScripts !== "function") return;
  try {
    // One call on purpose: a worker fetches every argument before evaluating
    // any of them, so a missing file leaves neither half loaded rather than a
    // core with no capability behind it.
    importScripts("media-core.js", "media-chrome.js");
  } catch (e) {
    // The bundle is wrong, not the page. Degrade the way a media-less build
    // does - CoveMedia stays undefined and the menu below reads it - but say
    // so, because from the outside those two are indistinguishable and only
    // one of them is a bug.
    diagRecord("extension.background", "media_load_failed", "ERROR", {
      reason: "import_failed",
    });
  }
}

mediaLoadScripts();

// The browser's user-agent is browser information, which Firefox's built-in
// data-collection consent puts under `technicalAndInteraction`. Mozilla
// requires that category to be OPTIONAL - it "cannot be required" - so the
// user can grant or revoke it at any time from about:addons, and every handoff
// has to ask again rather than trust a value cached at startup.
//
// Returns the user-agent this handoff is allowed to carry, or null for "send
// none". Never throws: a consent lookup that fails withholds the user-agent
// but must not take the download down with it.
async function permittedUserAgent() {
  const perms = browser.permissions;
  if (!perms || typeof perms.getAll !== "function") return null;

  let granted;
  try {
    granted = await perms.getAll();
  } catch (e) {
    return null;
  }
  if (!granted || typeof granted !== "object") return null;

  const consent = granted.data_collection;
  // Mozilla documents the presence or absence of `data_collection` as the way
  // to feature-detect the built-in consent experience. Absent means this
  // browser has no such model - Chrome, or a Firefox older than it - where
  // withholding the user-agent would be a silent regression, not compliance.
  if (consent === undefined) return navigator.userAgent;
  // Present but unreadable: treat unknown consent as no consent.
  if (!Array.isArray(consent)) return null;
  return consent.includes("technicalAndInteraction") ? navigator.userAgent : null;
}

// Spreads into a native payload as either one `userAgent` key or nothing at
// all. Omission is the existing "none supplied" representation on this
// protocol: the host reads msg.get("userAgent", "") and its consumers gate on
// a truthy value, so no schema change is needed to say nothing.
async function userAgentField() {
  const ua = await permittedUserAgent();
  return ua === null ? {} : { userAgent: ua };
}

function sendNativeMessage(msg, requestId) {
  const action = msg && typeof msg.action === "string" ? msg.action : "unknown";
  if (action === "download" && refuseGofileTarget(msg.url)) {
    return Promise.resolve({status:"error", reason:"gofile_page", message:GOFILE_PAGE_DOWNLOAD_MESSAGE});
  }
  diagRecord("extension.background", "native_message_sent", "INFO",
             { action }, requestId);
  return browser.runtime.sendNativeMessage(HOST_NAME, msg).then((result) => {
    diagRecord("extension.background", "native_message_result", "INFO", {
      action,
      status: (action === "download_gofile_relay" || (action === "download" && buzzheavierDelivery(msg.url)))
        ? (result && ["ok", "error"].includes(result.status) ? result.status : "none")
        : (result && result.status) || "none",
    }, requestId);
    return result;
  }).catch((err) => {
    // The error text can carry a path or a host name, so only its shape is
    // kept. transport: the host could not be reached at all (not installed,
    // or the browser refused to launch it), as opposed to a reply that says no.
    diagRecord("extension.background", "native_message_result", "WARNING", {
      action,
      status: "transport_error",
    }, requestId);
    return { status: "error", message: err.message || String(err), transport: "error" };
  });
}

// ---- Default settings ----

const DEFAULT_SETTINGS = {
  enabled: true,
  minSizeBytes: 1024 * 1024, // 1 MB
  interceptExtensions: [
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".msi", ".dmg", ".iso", ".img",
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".mp3", ".flac", ".aac", ".ogg", ".wav",
    ".pdf", ".torrent",
    ".deb", ".rpm", ".appimage",
  ],
  excludedDomains: [],
  mediaPillEnabled: true,
};

let settings = { ...DEFAULT_SETTINGS };

async function loadSettings() {
  const stored = await browser.storage.local.get("settings");
  if (stored.settings) {
    settings = { ...DEFAULT_SETTINGS, ...stored.settings };
  }
  return settings;
}

// On MV3 the service worker is torn down and this script re-runs on wake,
// resetting `settings` to defaults. Event handlers must await this before
// reading `settings`, or they'd act on defaults (ignoring excluded domains,
// re-enabling a disabled extension, etc.).
let settingsReady = loadSettings().catch(() => {
  settings = { ...DEFAULT_SETTINGS };
  return settings;
});

function ensureSettings() {
  return settingsReady;
}

// Keep the in-memory copy fresh if another context (the options page) writes.
// Counts committed settings changes. A permission answer is a snapshot, and a
// write can commit after that snapshot was taken but before the thing it
// authorized has been sent. Comparing this counter across that window gives the
// missing ordering: either the send happened first, or the newer settings cancel
// it. Bumped from the change notification and from saveSettings, since a write
// made in this context is not guaranteed to notify it.
let settingsGeneration = 0;

// How many times a pill permission read may be re-taken because settings changed
// under it. Small on purpose: each retry is one storage read, and a user cannot
// save settings fast enough to exhaust this, so reaching the end means something
// is writing settings continuously and no answer can be trusted.
const PILL_PERMISSION_ATTEMPTS = 3;

browser.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.settings) {
    settings = { ...DEFAULT_SETTINGS, ...(changes.settings.newValue || {}) };
    settingsGeneration += 1;
    updateBadge();
  }
});

// Settings are stored as one whole object, so two writes that overlap each
// write a snapshot taken before the other saw it and the later one silently
// undoes the earlier. Every settings write runs through this single chain -
// the same shape persistInterceptedIds() already uses - so they commit in call
// order. Work behind a rejected write still runs: a quota failure is not a
// reason for the user's next save to be dropped too.
let settingsChain = Promise.resolve();

function chainSettings(work) {
  const run = settingsChain.then(work, work);
  settingsChain = run.then(() => {}, () => {});
  return run;
}

// The settings there are. A patch is applied field by field from this list
// rather than spread wholesale, because a message body is caller-shaped data
// and nothing outside this list is part of the settings.
const SETTINGS_FIELDS = Object.keys(DEFAULT_SETTINGS);

// The one way settings change. Serializing the writes was never enough on its
// own: a caller holding a whole-object snapshot - an options page left open,
// a popup between its read and its write - writes fields it never touched, and
// a newer value in one of them is gone. So the stored object is read INSIDE the
// queued operation and only the supplied fields are laid over it. Everything
// else stays whatever it has since become.
async function updateSettings(patch) {
  return chainSettings(async () => {
    let current;
    try {
      const stored = await browser.storage.local.get("settings");
      current = stored && stored.settings
        ? { ...DEFAULT_SETTINGS, ...stored.settings }
        : { ...DEFAULT_SETTINGS };
    } catch {
      return { ok: false, reason: "unavailable" };
    }
    const next = { ...current };
    for (const field of SETTINGS_FIELDS) {
      if (patch && Object.prototype.hasOwnProperty.call(patch, field)) {
        next[field] = patch[field];
      }
    }
    try {
      await browser.storage.local.set({ settings: next });
    } catch {
      // Reported, never thrown: a quota failure the caller can see is a message
      // the user gets, and the chain stays usable for the next save.
      return { ok: false, reason: "unavailable" };
    }
    settings = next;
    settingsGeneration += 1;
    return { ok: true, settings: next };
  });
}

// Settings are profile-wide, so the general settings writer answers only to the
// extension's own pages. An extension page's sender.url carries the extension
// origin; a content script's is the address of the page it was injected into
// and never can.
function fromExtensionPage(sender, page) {
  const url = sender && typeof sender.url === "string" ? sender.url : "";
  if (!url) return false;
  let base;
  try {
    base = browser.runtime.getURL(page);
  } catch {
    return false;
  }
  return url === base || url.startsWith(base + "?") || url.startsWith(base + "#");
}

// ---- Download interception ----

function domainExcludedIn(url, excludedDomains) {
  try {
    const hostname = new URL(url).hostname;
    return (excludedDomains || []).some(
      (d) => hostname === d || hostname.endsWith("." + d)
    );
  } catch {
    return false;
  }
}

function isDomainExcluded(url) {
  return domainExcludedIn(url, settings.excludedDomains);
}

// ---- In-page pill permission ----

// A pill decision fails closed. isDomainExcluded() answers "not excluded" for
// an address it cannot parse, which is right for interception - there is
// nothing to compare - and wrong here: without a hostname the browser itself
// vouched for, permission to show the pill was never established.
function pillHostname(url) {
  if (typeof url !== "string" || !url) return null;
  try {
    return new URL(url).hostname || null;
  } catch {
    return null;
  }
}

// Only the browser's explicit normal classification authorizes a handoff.
function isNormalContext(record) {
  try {
    return record !== null && typeof record === "object" && record.incognito === false;
  } catch {
    return false;
  }
}

// Both identities come from the browser's own sender record: the top-level
// page on sender.tab.url and the frame that asked on sender.url. Content
// scripts run in every frame, so those differ whenever a player is embedded,
// and excluding either one is meant to take the pill away. Never the media
// address and never a url carried in the message body - a page chooses those.
function pillIdentityAllowed(sender, excludedDomains) {
  if (!isNormalContext(sender && sender.tab)) return false;
  const tabUrl = sender && sender.tab ? sender.tab.url : null;
  const frameUrl = sender ? sender.url : null;
  if (!pillHostname(tabUrl) || !pillHostname(frameUrl)) return false;
  return !domainExcludedIn(tabUrl, excludedDomains) &&
         !domainExcludedIn(frameUrl, excludedDomains);
}

// Read straight from storage rather than the cached `settings`: the content
// script requeries the moment it sees storage.onChanged, and nothing orders
// that notification against this context's own, so the cache can still hold
// the value the user just replaced. A read that throws is not permission -
// it means nothing was established, which is a different thing from a
// successful read of a first install that has stored nothing yet.
//
// The result is a fresh object per request. It is never written into
// `settings`, never persisted, and never reaches saveSettings.
async function resolvePillPermission(sender) {
  // The read itself is a window: a change can commit after storage has answered
  // with the old value and before this resumes. An answer computed from settings
  // that were already replaced is not an answer, and every caller acts on it -
  // the pill shows, and the admission gate claims the url before dispatch.
  //
  // Re-read rather than refuse. A refusal is indistinguishable from an exclusion
  // to every caller, and the content script asks once per change notification,
  // so refusing a crossed read would leave an allowed page with no pill until
  // the next change or a reload. Bounded, because a system that never settles
  // must not spin: after PILL_PERMISSION_ATTEMPTS tries nothing was established,
  // and that is a refusal.
  for (let attempt = 0; attempt < PILL_PERMISSION_ATTEMPTS; attempt += 1) {
    const generationBefore = settingsGeneration;
    let current;
    try {
      const stored = await browser.storage.local.get("settings");
      current = stored && stored.settings
        ? { ...DEFAULT_SETTINGS, ...stored.settings }
        : { ...DEFAULT_SETTINGS };
    } catch {
      return { mediaPillEnabled: false, pillAllowed: false };
    }
    if (settingsGeneration === generationBefore) {
      return {
        mediaPillEnabled: current.mediaPillEnabled !== false,
        pillAllowed: pillIdentityAllowed(sender, current.excludedDomains),
      };
    }
  }
  return { mediaPillEnabled: false, pillAllowed: false };
}

// The pill may show only when the page is allowed AND the explicit toggle is
// on. settings.enabled is the ordinary-interception switch and is deliberately
// not consulted here: the two have always been independent.
function pillPermitted(permission) {
  return permission.pillAllowed === true && permission.mediaPillEnabled !== false;
}

// ---- Secure "Exclude this site" confirmation ----

const EXCLUDE_CONFIRMATIONS_KEY = "_excludeConfirmations";
const EXCLUDE_CONFIRMATION_TTL_MS = 2 * 60 * 1000;

let newExcludeConfirmationToken = () => crypto.randomUUID();

let excludeConfirmationChain = Promise.resolve();

function chainExcludeConfirmations(work) {
  const run = excludeConfirmationChain.then(work, work);
  excludeConfirmationChain = run.then(() => {}, () => {});
  return run;
}

function confirmationStorage() {
  return browser.storage && browser.storage.session
    ? browser.storage.session
    : null;
}

function validConfirmationToken(token) {
  return typeof token === "string" && token.length > 0 && token.length <= 256;
}

async function readExcludeConfirmations() {
  const storage = confirmationStorage();
  if (!storage) throw new Error("storage.session unavailable");
  const stored = await storage.get(EXCLUDE_CONFIRMATIONS_KEY);
  const records = stored && stored[EXCLUDE_CONFIRMATIONS_KEY];
  return records && typeof records === "object" && !Array.isArray(records)
    ? records
    : {};
}

async function writeExcludeConfirmations(records) {
  const storage = confirmationStorage();
  if (!storage) throw new Error("storage.session unavailable");
  await storage.set({ [EXCLUDE_CONFIRMATIONS_KEY]: records });
}

function pendingConfirmation(records, token) {
  if (!validConfirmationToken(token) ||
      !Object.prototype.hasOwnProperty.call(records, token)) return null;
  const record = records[token];
  if (!record || record.token !== token || typeof record.host !== "string" ||
      !Number.isFinite(record.createdAt) || !Number.isInteger(record.sourceTabId)) {
    return null;
  }
  return record;
}

function confirmationExpired(record) {
  return Date.now() - record.createdAt >= EXCLUDE_CONFIRMATION_TTL_MS;
}

// Only the browser-authenticated top-level HTTP(S) page names the site.
function excludableHost(sender) {
  const tabUrl = sender && sender.tab ? sender.tab.url : null;
  if (typeof tabUrl !== "string" || !tabUrl) return null;
  let parsed;
  try {
    parsed = new URL(tabUrl);
  } catch {
    return null;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  return parsed.hostname || null;
}

async function excludeConfirmedHost(host) {
  return chainSettings(async () => {
    let current;
    try {
      const stored = await browser.storage.local.get("settings");
      current = stored && stored.settings
        ? { ...DEFAULT_SETTINGS, ...stored.settings }
        : { ...DEFAULT_SETTINGS };
    } catch {
      return { ok: false, reason: "unavailable" };
    }
    const excluded = Array.isArray(current.excludedDomains)
      ? current.excludedDomains
      : [];
    // Reuse the shipped matcher so parent coverage stays identical.
    if (domainExcludedIn("https://" + host + "/", excluded)) {
      return { ok: true, alreadyExcluded: true };
    }
    // Append without sorting or pruning user-owned narrower entries.
    const next = { ...current, excludedDomains: [...excluded, host] };
    try {
      await browser.storage.local.set({ settings: next });
    } catch {
      return { ok: false, reason: "unavailable" };
    }
    settings = { ...DEFAULT_SETTINGS, ...next };
    settingsGeneration += 1;
    return { ok: true, added: host };
  });
}

async function requestExcludeConfirmation(sender, expectHost) {
  const host = excludableHost(sender);
  const sourceTabId = sender && sender.tab ? sender.tab.id : null;
  if (!host || expectHost !== host || !Number.isInteger(sourceTabId)) {
    return { ok: false, reason: "unsupported" };
  }
  // Apply A2's pill admission while the authenticated page identity exists.
  if (!pillPermitted(await resolvePillPermission(sender))) {
    return { ok: false, reason: "unsupported" };
  }

  let token;
  try {
    const created = await chainExcludeConfirmations(async () => {
      const records = await readExcludeConfirmations();
      for (const candidate of Object.keys(records)) {
        const valid = pendingConfirmation(records, candidate);
        if (!valid) {
          delete records[candidate];
          continue;
        }
        if (confirmationExpired(valid)) {
          delete records[candidate];
          continue;
        }
        if (valid.sourceTabId === sourceTabId && valid.host === host) {
          return { duplicate: true };
        }
      }
      const candidate = newExcludeConfirmationToken();
      if (!validConfirmationToken(candidate) ||
          Object.prototype.hasOwnProperty.call(records, candidate)) {
        throw new Error("invalid confirmation token");
      }
      records[candidate] = { token: candidate, host, createdAt: Date.now(), sourceTabId };
      await writeExcludeConfirmations(records);
      return { token: candidate };
    });
    if (created.duplicate) return { ok: false, reason: "pending" };
    token = created.token;
    await browser.tabs.create({
      url: browser.runtime.getURL("confirm-exclude.html") + "#" + token,
    });
    return { ok: true };
  } catch {
    if (token) {
      try {
        await consumeExcludeConfirmation(token);
      } catch { /* an unavailable session store is already a refusal */ }
    }
    return { ok: false, reason: "unavailable" };
  }
}

async function getExcludeConfirmation(token) {
  try {
    return await chainExcludeConfirmations(async () => {
      const records = await readExcludeConfirmations();
      const record = pendingConfirmation(records, token);
      if (!record) return { ok: false, reason: "invalid" };
      if (confirmationExpired(record)) {
        delete records[token];
        await writeExcludeConfirmations(records);
        return { ok: false, reason: "expired" };
      }
      return {
        ok: true, host: record.host, status: "pending",
        expiresAt: record.createdAt + EXCLUDE_CONFIRMATION_TTL_MS,
      };
    });
  } catch {
    return { ok: false, reason: "unavailable" };
  }
}

async function consumeExcludeConfirmation(token) {
  return chainExcludeConfirmations(async () => {
    const records = await readExcludeConfirmations();
    const record = pendingConfirmation(records, token);
    if (!record) return { ok: false, reason: "invalid" };
    delete records[token];
    await writeExcludeConfirmations(records);
    if (confirmationExpired(record)) return { ok: false, reason: "expired" };
    return { ok: true, record };
  });
}

async function confirmExcludeSite(token) {
  let consumed;
  try {
    consumed = await consumeExcludeConfirmation(token);
  } catch {
    return { ok: false, reason: "unavailable" };
  }
  if (!consumed.ok) return consumed;
  // Consumption precedes the write; failure never makes the token reusable.
  return excludeConfirmedHost(consumed.record.host);
}

async function cancelExcludeConfirmation(token) {
  try {
    const consumed = await consumeExcludeConfirmation(token);
    return consumed.ok ? { ok: true } : consumed;
  } catch {
    return { ok: false, reason: "unavailable" };
  }
}

// Dedup guard: URLs intercepted recently (prevents re-intercept after
// cancel). Timestamp-based + pruned on read, so it survives without a
// setTimeout (unreliable in an MV3 service worker that may sleep).
const DEDUP_WINDOW_MS = 5000;

// An address is protected from re-interception for two different reasons, and
// keeping them apart is what makes overlapping handoffs decidable without
// caring about the order anything finishes in:
//
//   committed  - a download for this address WAS handed to Cove. Permanent for
//                the window. Nothing withdraws it; it only expires.
//   claims     - handoffs for this address that are still in flight. Each one
//                suppresses interception while it runs and is released when it
//                ends, whatever its outcome.
//
// Earlier attempts modelled this as a single mark that later handoffs displaced
// and withdrawals restored. Three review rounds found three different orderings
// where that restores something it should not, because a chain of displaced
// marks cannot say which of them are still wanted. A claim says exactly one
// thing about exactly one request, so none of those orderings exist here.
//
// Claims carry their own timestamp and expire with the same window: a handoff
// that somehow never releases (an unexpected throw) stops suppressing after the
// window rather than suppressing forever.
const recentIntercepted = new Map();  // url -> committed timestamp
const interceptClaims = new Map();    // url -> Map(token -> claimed-at)
let interceptTokenSeq = 0;

function sweepIntercepted(now) {
  for (const [u, at] of recentIntercepted) {
    if (now - at > DEDUP_WINDOW_MS) recentIntercepted.delete(u);
  }
  for (const [u, claims] of interceptClaims) {
    for (const [token, at] of claims) {
      if (now - at > DEDUP_WINDOW_MS) claims.delete(token);
    }
    if (claims.size === 0) interceptClaims.delete(u);
  }
}

// A download for this address reached Cove. Also the interception path's own
// mark, which has always meant exactly this.
function markIntercepted(url) {
  const now = Date.now();
  // Swept here so the maps can't grow unbounded over a long-lived (Firefox MV2)
  // background page.
  sweepIntercepted(now);
  recentIntercepted.set(url, now);
}

// Registers an in-flight handoff. Returns the token that releases it.
function claimIntercepted(url) {
  const now = Date.now();
  sweepIntercepted(now);
  interceptTokenSeq += 1;
  const claims = interceptClaims.get(url) || new Map();
  claims.set(interceptTokenSeq, now);
  interceptClaims.set(url, claims);
  return interceptTokenSeq;
}

// Ends one in-flight handoff. Never touches what was committed, and never
// touches another request's claim, so a refusal, a failure and a success can
// finish in any order.
function releaseIntercepted(url, token) {
  const claims = interceptClaims.get(url);
  if (!claims || !claims.delete(token)) return false;
  if (claims.size === 0) interceptClaims.delete(url);
  return true;
}

function wasRecentlyIntercepted(url) {
  const now = Date.now();
  const claims = interceptClaims.get(url);
  if (claims) {
    for (const at of claims.values()) {
      if (now - at <= DEDUP_WINDOW_MS) return true;
    }
  }
  const at = recentIntercepted.get(url);
  if (at === undefined) return false;
  if (now - at > DEDUP_WINDOW_MS) {
    recentIntercepted.delete(url);
    return false;
  }
  return true;
}

// Extension of the file being downloaded, preferring the suggested filename
// and falling back to the URL path. Returns "" when none can be determined.
function downloadExtension(item) {
  const name = (item.filename || item.url || "").split(/[?#]/)[0];
  const slash = Math.max(name.lastIndexOf("/"), name.lastIndexOf("\\"));
  const dot = name.lastIndexOf(".");
  if (dot === -1 || dot < slash) return "";
  return name.substring(dot).toLowerCase();
}

// A browser-reported size the native protocol may repeat, or null when the
// browser has not stated a usable one. Nothing is coerced or repaired here.
function knownByteSize(value) {
  return Number.isSafeInteger(value) && value > 0 ? value : null;
}

// Validate the original spelling as well as URL's parsed components: URL repairs
// dot segments, Unicode authorities, whitespace and backslashes before parsing.
const buzzheavierPending = new Set();
const BUZZHEAVIER_NATIVE_DEADLINE_MS = 30000;

function buzzheavierDelivery(url) {
  if (/Firefox\//.test(navigator.userAgent)) return false;
  if (typeof url !== "string" || /[\\\s\p{C}@]/u.test(url)) return false;
  const original = url.match(/^https:\/\/([^/?#]+)(\/d\/[A-Za-z0-9]{6,32})(?:\?v=[A-Za-z0-9._~-]{1,512})?$/);
  if (!original) return false;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && !parsed.username && !parsed.password &&
      !parsed.port && !parsed.hash && parsed.pathname === original[2] &&
      (original[1] === parsed.hostname || original[1] === parsed.hostname + ":443") &&
      /^(?!(?:www|w)\.)(?!xn--)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.buzzheavier\.com$/.test(parsed.hostname);
  } catch { return false; }
}

function buzzheavierNonFileMime(value) {
  const mime = String(value || "").split(";")[0].trim().toLowerCase();
  return mime.startsWith("text/") || mime === "application/xhtml+xml" || mime === "application/json";
}

function buzzheavierFilename(disposition) {
  const usable = value => typeof value === "string" && value.length > 0 && value.length <= 255 &&
    !/[\\/\p{C}<>:"|?*]/u.test(value) && !value.includes("..") && !/[. ]$/.test(value) &&
    !/^(?:con|prn|aux|nul|com[1-9\u00b9\u00b2\u00b3]|lpt[1-9\u00b9\u00b2\u00b3])(?:[ .]|$)/i.test(value);
  const extended = disposition.match(/(?:^|;)\s*filename\*\s*=\s*(?:"UTF-8''([^"]*)"|UTF-8''([^;]*))/i);
  if (extended) {
    try {
      const value = decodeURIComponent(extended[1] ?? extended[2].trim());
      if (usable(value)) return value;
    } catch { /* A malformed extended name may still have a safe fallback. */ }
  }
  const quoted = disposition.match(/(?:^|;)\s*filename\s*=\s*"([^"]*)"/i);
  return quoted && usable(quoted[1]) ? quoted[1] : null;
}

async function proveBuzzheavierDelivery(url, totalBytes) {
  if (!buzzheavierDelivery(url)) return null;
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), 10000);
  let response;
  try {
    response = await fetch(url, { method: "GET", headers: { Range: "bytes=0-0" },
      credentials: "omit", redirect: "manual", cache: "no-store",
      referrerPolicy: "no-referrer", signal: controller.signal });
    if (controller.signal.aborted || response.redirected ||
        response.type === "opaqueredirect" || response.type === "opaque" ||
        (response.status !== 206 && response.status !== 200)) return null;
    const mime = response.headers.get("content-type");
    if (!mime || buzzheavierNonFileMime(mime)) return null;
    const range = response.headers.get("content-range") || "";
    const length = response.headers.get("content-length") || "";
    const match = response.status === 206 ? /^bytes 0-0\/(\d+)$/.exec(range) : /^(\d+)$/.exec(length);
    const total = match ? knownByteSize(Number(match[1])) : null;
    if (!total || (typeof totalBytes === "number" && totalBytes > 0 && total !== totalBytes)) return null;
    return { total, filename: buzzheavierFilename(response.headers.get("content-disposition") || "") };
  } catch {
    // Fetch failures can contain the signed URL. Never retain their details.
    return null;
  } finally {
    clearTimeout(deadline);
    controller.abort();
    // Stop the body without reading it or waiting on a server to finish it.
    try { if (response && response.body) response.body.cancel().catch(() => {}); } catch {}
  }
}

browser.downloads.onCreated.addListener((downloadItem) => {
  // Don't await here; the handler kicks off async work itself.
  handleCreated(downloadItem);
});

// Max age of a download item we treat as new. Chromium replays restored
// history items through onCreated when the download manager initializes
// (crbug 41142658); on MV3 that can happen on every service worker wake.
// Replayed items carry their original startTime, fresh ones start "now".
const MAX_NEW_DOWNLOAD_AGE_MS = 10000;

function isGofileFamily(url) {
  if (typeof url !== "string") return false;
  const authority = url.trim().match(/^(?:https?|ftp):[\\/]*([^/?#]*)/i);
  if (!authority) return false;
  let raw = authority[1];
  try { raw = decodeURIComponent(raw); } catch {}
  try {
    if (raw.includes("\\")) throw new Error("Ambiguous authority");
    const host = new URL(url).hostname.toLowerCase().replace(/\.+$/, "");
    return host === "gofile.io" || host.endsWith(".gofile.io");
  } catch {
    return raw.normalize("NFKC").replace(/[\u3002\uff0e\uff61]/g, ".").toLowerCase().includes("gofile.io");
  }
}

function gofileStoreDelivery(url) {
  try {
    // Check the original, before WHATWG URL can repair slashes or authority.
    if (typeof url !== "string" || /[\\\s\p{C}?#]/u.test(url) ||
        !/^https:\/\/[^/]+\//i.test(url)) return false;
    const parsed = new URL(url);
    const authority = url.match(/^https:\/\/([^/]+)/i)[1];
    return parsed.protocol === "https:" && !parsed.username && !parsed.password &&
      !authority.includes("@") && !authority.endsWith(":") &&
      (!parsed.port || parsed.port === "443") && /^[\x00-\x7f]+$/.test(authority) &&
      authority.replace(/:\d+$/, "").toLowerCase() === parsed.hostname &&
      /^(?!(?:www|api|upload|uploads)\.gofile\.io$)[a-z][a-z0-9]*(?:-[a-z0-9]+)*\.gofile\.io$/.test(parsed.hostname) &&
      parsed.hostname.split(".")[0].length <= 63 &&
      /^\/download\/web\/[A-Za-z0-9-]{6,64}\/[^/]+$/.test(parsed.pathname) &&
      // Test the original path too: WHATWG URL normalizes dot segments.
      /^\/download\/web\/[A-Za-z0-9-]{6,64}\/[^/]+$/.test(url.slice(url.indexOf("/", url.indexOf("://") + 3)));
  } catch { return false; }
}

function gofileDownloadKind(item) {
  try {
    const target = new URL(item.url);
    if (["gofile.io", "www.gofile.io", "api.gofile.io"].includes(target.hostname)) return "page";
    if (!gofileStoreDelivery(item.url)) return null;
    const ref = new URL(item.referrer);
    if (ref.protocol === "https:" && !ref.username && !ref.password && !ref.port &&
        ["gofile.io", "www.gofile.io"].includes(ref.hostname) &&
        /^\/d\/[A-Za-z0-9]{6,8}$/.test(ref.pathname) &&
        typeof item.referrer === "string" && !/[\\\s\p{C}]/u.test(item.referrer) &&
        /^https:\/\/(?:www\.)?gofile\.io(?::0*443)?\//i.test(item.referrer)) return "delivery";
  } catch {}
  return null;
}

const gofileRefusals = new Map();
const gofilePending = new Set();
const GOFILE_CAPTURE_TTL_MS = 10000;
const GOFILE_CAPTURE_MAX = 8;
const GOFILE_CAPTURE_WAIT_MS = 2000;
const GOFILE_RELAY_DEADLINE_MS = 30000;
const gofileCaptures = new Map();
const gofileCaptureWaiters = new Map();
// Token-free evidence outlives consumption and pending tab verification.
const gofileCorrelations = new Map();
const GOFILE_PAGE_DOWNLOAD_MESSAGE = "Gofile downloads are handed to Cove from the Gofile page's Download button. Firefox is keeping the download.";

function refuseGofileTarget(url) {
  if (!isGofileFamily(url) && !gofileStoreDelivery(url)) return false;
  notifyGofileRefusal({reason:"gofile_page_button", message:GOFILE_PAGE_DOWNLOAD_MESSAGE});
  return true;
}

function invalidateGofileCapture(key) {
  const entry = gofileCaptures.get(key);
  if (entry) entry.token = null;
  if (!entry || !entry.ambiguous) gofileCaptures.delete(key);
}

function recordGofileCorrelation(key, tabId) {
  const now = Date.now(), previous = gofileCorrelations.get(key);
  const live = previous && now - previous.at <= GOFILE_CAPTURE_TTL_MS;
  const record = {tabId:live ? previous.tabId : tabId, at:now,
    conflicted:!!live && (previous.conflicted || previous.tabId !== tabId)};
  gofileCorrelations.delete(key);
  gofileCorrelations.set(key, record);
  while (gofileCorrelations.size > GOFILE_CAPTURE_MAX) {
    gofileCorrelations.delete(gofileCorrelations.keys().next().value);
  }
  setTimeout(() => {
    if (gofileCorrelations.get(key) === record) gofileCorrelations.delete(key);
  }, GOFILE_CAPTURE_TTL_MS);
  return record;
}

function gofileCorrelationCurrent(key, record) {
  return !!record && gofileCorrelations.get(key) === record && !record.conflicted &&
    Date.now() - record.at <= GOFILE_CAPTURE_TTL_MS;
}
// Protocol sentences only: a malformed native reply must never echo a
// credential into a notification or the refusal dedup map.
const GOFILE_RELAY_REFUSALS = {
  gofile_empty: "Cove does not take over empty Gofile files. Firefox is keeping the download.",
  gofile_needs_token: "Cove could not prepare this Gofile download. Download it again from Gofile in Firefox. Firefox is keeping the download.",
  gofile_denied: "Gofile refused access to this file. Download it again from Gofile in Firefox. Firefox is keeping the download.",
  gofile_gone: "This Gofile file is no longer available. Firefox is keeping the download.",
  gofile_rate_limited: "Gofile is limiting requests. Try again later. Firefox is keeping the download.",
  gofile_page: "Gofile did not return the file. Download it again from Gofile in Firefox. Firefox is keeping the download.",
  gofile_unavailable: "Cove could not verify this Gofile download. Try again shortly. Firefox is keeping the download.",
  gofile_restart: "Update or restart Cove to hand this Gofile download over. Firefox is keeping the download.",
  gofile_engine: "Gofile downloads need Cove's own download engine. Firefox is keeping the download.",
  gofile_token: "Cove could not complete this Gofile handoff. Download it again from Gofile in Firefox. Firefox is keeping the download.",
  gofile_duplicate: "This Gofile download is already in Cove. Firefox is keeping the download.",
};

function gofileCaptureKey(item) {
  return typeof item.cookieStoreId === "string" && item.cookieStoreId && item.incognito === false
    ? item.cookieStoreId + "\n" + item.url : null;
}

function consumeGofileCapture(key) {
  const entry = gofileCaptures.get(key);
  // An ambiguity tombstone must survive refusals until its TTL, so a later
  // click cannot revive either tab's session during that window.
  if (!entry || !entry.ambiguous) gofileCaptures.delete(key);
  return entry;
}

function captureGofileSession(details) {
  // A rejected newer request must invalidate an older session for the same
  // delivery/container, even if its method, type or privacy metadata is bad.
  if (!gofileStoreDelivery(details.url) || typeof details.cookieStoreId !== "string" || !details.cookieStoreId) return;
  const key = details.cookieStoreId + "\n" + details.url;
  if (details.method !== "GET" || details.type !== "main_frame" || details.incognito !== false ||
      !Number.isInteger(details.tabId) || details.tabId < 0) {
    invalidateGofileCapture(key);
    const record = gofileCorrelations.get(key);
    if (record && !record.conflicted) gofileCorrelations.delete(key);
    return;
  }
  const correlation = recordGofileCorrelation(key, details.tabId);
  // Clear the old value before parsing: every validation failure fails open.
  invalidateGofileCapture(key);
  if (!Array.isArray(details.requestHeaders)) return;
  const cookies = details.requestHeaders.filter(h => h && typeof h.name === "string" && h.name.toLowerCase() === "cookie");
  if (cookies.length !== 1 || typeof cookies[0].value !== "string") return;
  const pairs = cookies[0].value.split(";").map(p => p.trim()).filter(p => p.split("=", 1)[0] === "accountToken");
  if (pairs.length !== 1) return;
  let token = pairs[0].slice(pairs[0].indexOf("=") + 1);
  if (!/^[A-Za-z0-9_-]{16,128}$/.test(token) || !pairs[0].includes("=")) return;
  const now = Date.now();
  const previous = gofileCaptures.get(key);
  const ambiguous = correlation.conflicted || (!!previous && previous.ambiguous && now - previous.at <= GOFILE_CAPTURE_TTL_MS);
  if (previous) previous.token = null;
  const entry = {token:ambiguous ? null : token, tabId:details.tabId, requestId:details.requestId, at:now, ambiguous, correlation};
  token = null;
  gofileCaptures.delete(key);
  gofileCaptures.set(key, entry);
  while (gofileCaptures.size > GOFILE_CAPTURE_MAX) {
    const oldest = gofileCaptures.keys().next().value;
    gofileCaptures.get(oldest).token = null;
    gofileCaptures.delete(oldest);
  }
  setTimeout(() => {
    if (gofileCaptures.get(key) === entry) gofileCaptures.delete(key);
    entry.token = null;
  }, GOFILE_CAPTURE_TTL_MS);
  const wake = gofileCaptureWaiters.get(key);
  if (wake) wake();
}

if (/Firefox\//.test(navigator.userAgent) && browser.webRequest && browser.webRequest.onBeforeSendHeaders) {
  browser.webRequest.onBeforeSendHeaders.addListener(captureGofileSession,
    {urls:["https://*.gofile.io/download/web/*"], types:["main_frame"]}, ["requestHeaders"]);
}

async function takeGofileSession(item) {
  const key = gofileCaptureKey(item);
  if (!key) return null;
  // Consume before yielding, including when a header wakes a waiting download.
  let entry = consumeGofileCapture(key);
  if (!entry) entry = await new Promise(resolve => {
    let timer;
    const wake = () => {
      gofileCaptureWaiters.delete(key);
      clearTimeout(timer);
      resolve(consumeGofileCapture(key));
    };
    gofileCaptureWaiters.set(key, wake);
    timer = setTimeout(wake, GOFILE_CAPTURE_WAIT_MS);
  });
  if (!entry) return null;
  let token = entry.token;
  entry.token = null;
  try {
    if (!token || entry.ambiguous || !gofileCorrelationCurrent(key, entry.correlation) ||
        Date.now() - entry.at > GOFILE_CAPTURE_TTL_MS) return null;
    const tab = await browser.tabs.get(entry.tabId);
    if (!gofileCorrelationCurrent(key, entry.correlation) ||
        Date.now() - entry.at > GOFILE_CAPTURE_TTL_MS || !tab || tab.incognito !== false ||
        (tab.cookieStoreId !== undefined && tab.cookieStoreId !== item.cookieStoreId) ||
        gofileDownloadKind({url:item.url, referrer:tab.url}) !== "delivery") return null;
    const page = new URL(tab.url), ref = new URL(item.referrer);
    if (page.host !== ref.host || page.pathname !== ref.pathname) return null;
    return {token, key, correlation:entry.correlation};
  } catch {
    return null;
  } finally {
    token = null;
  }
}

function notifyGofileRefusal(result) {
  const now = Date.now();
  for (const [key, at] of gofileRefusals) if (now - at > DEDUP_WINDOW_MS) gofileRefusals.delete(key);
  const key = result.reason + ":" + result.message;
  if (gofileRefusals.has(key)) return;
  gofileRefusals.set(key, now);
  showNotification("Download left to Firefox", result.message);
}

async function handleCreated(downloadItem) {
  // Restored/replayed history items are never "in_progress". Without this
  // guard, Chrome re-sends the user's entire download history (e.g. items
  // another download manager cancelled) to Cove on every worker wake.
  if (downloadItem.state && downloadItem.state !== "in_progress") return;
  if (downloadItem.startTime) {
    const started = Date.parse(downloadItem.startTime);
    if (!Number.isNaN(started) && Date.now() - started > MAX_NEW_DOWNLOAD_AGE_MS) return;
  }

  if (!isNormalContext(downloadItem)) return;
  await ensureSettings();
  const url = downloadItem.url || "";
  // Firefox-only takeover. Preview image/media requests never enter onCreated.
  if (/Firefox\//.test(navigator.userAgent)) {
    const kind = gofileDownloadKind(downloadItem);
    if (kind === "page") return;
    if (isGofileFamily(url) && kind !== "delivery") return;
  } else if (gofileStoreDelivery(url)) return;
  if (!settings.enabled) return;
  if (url.startsWith("blob:") || url.startsWith("data:")) return;
  if (isDomainExcluded(url)) return;
  if (gofilePending.has(url)) return;
  if (wasRecentlyIntercepted(url)) return;
  const buzzheavier = buzzheavierDelivery(url);
  if (buzzheavier && buzzheavierPending.has(url)) return;
  if (buzzheavier && buzzheavierNonFileMime(downloadItem.mime)) return;

  // Size filter: only when the size is known. Small files are left to the
  // browser per the user's minimum-size setting.
  const size = downloadItem.totalBytes;
  const browserFetch = typeof CoveFuckingfast !== "undefined" && CoveFuckingfast.owns(downloadItem);
  if (!browserFetch && typeof size === "number" && size > 0 && size < settings.minSizeBytes) return;

  // Extension allowlist: only grab configured file types. An empty list
  // means "intercept everything".
  const exts = settings.interceptExtensions || [];
  if (!browserFetch && !buzzheavier && exts.length && !exts.includes(downloadExtension(downloadItem))) return;

  interceptDownload(downloadItem);
}

// Persisted ids are bookkeeping only. A restart loses proof of ownership,
// so earlier-session history entries may remain with the browser by design.
let interceptedIds = new Set();
const ownedDownloads = new Map();
const cleanupInFlight = new Map();
const pendingHandoffs = new Set();
const endedHandoffs = new Map();

function eraseOwnedIfNormal(id, prefetched) {
  if (cleanupInFlight.has(id)) return cleanupInFlight.get(id);
  const owned = ownedDownloads.get(id);
  const hasPrefetched = arguments.length > 1;
  const task = Promise.resolve().then(async () => {
    if (!owned || ownedDownloads.get(id) !== owned) return "not_owned";
    let record;
    try {
      const items = hasPrefetched ? null : await browser.downloads.search({ id });
      record = hasPrefetched ? prefetched : items && items[0];
    } catch {
      return ownedDownloads.get(id) === owned ? "lookup_failed" : "not_owned";
    }
    if (ownedDownloads.get(id) !== owned) return "not_owned";
    if (!record) return "no_record";
    try {
      if (typeof owned.url !== "string" || !owned.url ||
          typeof owned.startTime !== "string" || !owned.startTime ||
          record.id !== id || record.url !== owned.url || record.startTime !== owned.startTime) return "mismatch";
    } catch {
      return "mismatch";
    }
    if (!isNormalContext(record)) return "not_normal";
    if (ownedDownloads.get(id) !== owned) return "not_owned";
    // The API has no atomic compare-and-erase: the browser record can still
    // change between this lookup and erase. Ownership checks cannot close that window.
    try {
      await browser.downloads.erase({ id });
    } catch {
      return ownedDownloads.get(id) === owned ? "erase_failed" : "not_owned";
    }
    return ownedDownloads.get(id) === owned ? "erased" : "not_owned";
  }).finally(() => cleanupInFlight.delete(id));
  cleanupInFlight.set(id, task);
  return task;
}

async function loadInterceptedIds() {
  try {
    const store = browser.storage.session || browser.storage.local;
    const data = await store.get("_interceptedIds");
    if (Array.isArray(data._interceptedIds)) {
      for (const id of data._interceptedIds) interceptedIds.add(id);
    }
  } catch {}
  await pruneInterceptedIds();
}

// Hydrated ids never acquire ownership. An acknowledgement racing hydration
// can establish it, but cleanup still requires the same entry after each await.
async function pruneInterceptedIds() {
  if (interceptedIds.size === 0) return;
  for (const id of [...interceptedIds]) {
    const owned = ownedDownloads.get(id);
    if (!owned) {
      interceptedIds.delete(id);
      continue;
    }
    let item;
    try {
      const items = await browser.downloads.search({ id });
      item = items && items[0];
    } catch {
      continue;  // Cannot tell; leave it alone rather than guess.
    }
    if (ownedDownloads.get(id) !== owned) continue;
    if (item && item.state === "in_progress") continue;
    const outcome = await eraseOwnedIfNormal(id, item);
    if (ownedDownloads.get(id) !== owned) continue;
    if (outcome !== "lookup_failed" && outcome !== "erase_failed") {
      interceptedIds.delete(id);
      ownedDownloads.delete(id);
    }
  }
  persistInterceptedIds();
}

// Writes are chained rather than fired off independently: two overlapping
// store.set() calls can complete out of order, which would let an older
// snapshot overwrite a newer one and resurrect ids that had just been cleared.
// The snapshot is taken synchronously at call time, so the last caller's state
// is what the last write in the chain carries.
let persistChain = Promise.resolve();

function persistInterceptedIds() {
  const snapshot = [...interceptedIds];
  persistChain = persistChain.then(async () => {
    try {
      const store = browser.storage.session || browser.storage.local;
      await store.set({ _interceptedIds: snapshot });
    } catch {}
  });
  return persistChain;
}

// The pruning that runs *during* hydration must not wait on itself, so only
// the event-driven mutators below await readiness.
async function saveInterceptedIds() {
  await interceptedIdsReady;
  return persistInterceptedIds();
}

async function forgetIntercepted(id) {
  // Without this, an erase arriving while the stored set is still hydrating
  // operates on an empty Set and is lost - and the id comes back on the next
  // startup as though it were never cleaned up.
  await interceptedIdsReady;
  ownedDownloads.delete(id);
  if (!interceptedIds.delete(id)) return;
  return persistInterceptedIds();
}

const interceptedIdsReady = loadInterceptedIds();

browser.downloads.onChanged.addListener(async (delta) => {
  const state = delta.state && delta.state.current;
  if (pendingHandoffs.has(delta.id) && !endedHandoffs.has(delta.id) &&
      (state === "interrupted" || state === "complete")) endedHandoffs.set(delta.id, state);
  await interceptedIdsReady;
  if (!interceptedIds.has(delta.id)) return;
  if (state === "interrupted" || state === "complete") {
    const outcome = await eraseOwnedIfNormal(delta.id);
    if (outcome !== "lookup_failed") await forgetIntercepted(delta.id);
  }
});

// Terminal in every ordering, including ones onChanged never reports: the item
// is gone from the browser's list, so there is nothing left to erase.
browser.downloads.onErased.addListener(async (id) => {
  if (pendingHandoffs.has(id)) endedHandoffs.set(id, "erased");
  // Erased means ownership is stale; revoke before hydration so a pending prune lookup cannot act on it.
  ownedDownloads.delete(id);
  await forgetIntercepted(id);
});

async function resumeBrowserDownload(dlId) {
  try {
    await browser.downloads.resume(dlId);
  } catch {
    // Keep URLs, credentials and exception details out of this failure log.
    console.error("Cove: could not resume the browser download");
  }
}

async function interceptDownload(downloadItem) {
  if (!isNormalContext(downloadItem)) return;
  const buzzheavier = buzzheavierDelivery(downloadItem.url);
  const browserFetch = typeof CoveFuckingfast !== "undefined" && CoveFuckingfast.owns(downloadItem)
    ? CoveFuckingfast.armed : null;
  const ownedIdentity = { url: downloadItem.url, startTime: downloadItem.startTime };
  const gofileDelivery = /Firefox\//.test(navigator.userAgent) && gofileStoreDelivery(downloadItem.url);
  if (!gofileDelivery && refuseGofileTarget(downloadItem.url)) return;
  if (gofileDelivery && gofilePending.has(downloadItem.url)) return;
  if (gofileDelivery) gofilePending.add(downloadItem.url);
  if (buzzheavier) {
    if (buzzheavierPending.has(downloadItem.url)) return;
    buzzheavierPending.add(downloadItem.url);
  }
  const dlId = downloadItem.id;
  pendingHandoffs.add(dlId);
  let paused = false;
  let keepBrowserCopy = true;
  let resumeAttempted = false;
  const resumeOnce = async () => {
    if (!paused || !keepBrowserCopy || resumeAttempted || endedHandoffs.has(dlId)) return;
    resumeAttempted = true;
    await resumeBrowserDownload(dlId);
  };
  let gofileSession = null;
  let gofileCorrelation = null; // Token-free proof survives the native await.
  const confirmGofileCorrelation = () => {
    if (gofileCorrelation && gofileCorrelationCurrent(gofileCorrelation.key, gofileCorrelation.record)) return true;
    recentIntercepted.delete(downloadItem.url);
    const current = gofileCorrelation && gofileCorrelations.get(gofileCorrelation.key);
    if (current && current.conflicted) notifyGofileRefusal({reason:"gofile_tabs_conflicted", message:
      "Gofile download left to Firefox because two tabs requested it. Firefox is keeping the download."});
    return false;
  };
  try {
    // Mark synchronously to block concurrent same-URL events before any await.
    markIntercepted(downloadItem.url);

    // Verified in Firefox 159: a Gofile download paused at handoff start
    // cannot be resumed. Leave that copy running while capture and Cove wait.
    if (!gofileDelivery) {
      try {
        await browser.downloads.pause(dlId);
        paused = true;
      } catch {}
    }

    let buzzheavierProof = null;
    if (buzzheavier) {
      buzzheavierProof = await proveBuzzheavierDelivery(downloadItem.url, downloadItem.totalBytes);
      if (!buzzheavierProof) {
        await resumeOnce();
        recentIntercepted.delete(downloadItem.url);
        return;
      }
    }

    if (gofileDelivery) {
      gofileSession = await takeGofileSession(downloadItem);
      if (!gofileSession) {
        recentIntercepted.delete(downloadItem.url);
        diagRecord("extension.background", "gofile_session_unavailable", "INFO");
        return;
      }
      gofileCorrelation = {key:gofileSession.key, record:gofileSession.correlation};
    }

    // Extract filename from the download item.
    let filename = null;
    if (downloadItem.filename) {
      const parts = downloadItem.filename.replace(/\\/g, "/").split("/");
      filename = parts[parts.length - 1] || null;
    }

    if (browserFetch && !filename) filename = browserFetch.hint || null;
    if (buzzheavierProof && !downloadItem.filename) filename = buzzheavierProof.filename;
    if (!browserFetch && !gofileDelivery) console.log("Cove: sending download to native host", buzzheavier ? "Buzzheavier download" : downloadItem.url);

    // Ask Cove before cancelling. Gofile keeps downloading during capture
    // and the native call; unsuccessful handoffs leave its copy untouched.
    let result = null;
    if (gofileDelivery) {
      if (!confirmGofileCorrelation()) return;
      let deadlineTimer;
      const expired = {};
      try {
        result = await Promise.race([
          sendNativeMessage({action:"download_gofile_relay", url:downloadItem.url,
            gofileToken:gofileSession.token, filename}),
          new Promise(resolve => {
            deadlineTimer = setTimeout(() => resolve(expired), GOFILE_RELAY_DEADLINE_MS);
          }),
        ]);
      } finally {
        clearTimeout(deadlineTimer);
        gofileSession.token = null;
        gofileSession = null;
      }
      if (result === expired) {
        recentIntercepted.delete(downloadItem.url);
        diagRecord("extension.background", "gofile_relay_deadline", "INFO");
      }
      if (!confirmGofileCorrelation()) return;
      if (result === expired) return;
    } else {
      try {
        const userAgent = await userAgentField();
        if (buzzheavier && endedHandoffs.has(dlId)) {
          recentIntercepted.delete(downloadItem.url);
          return;
        }
        const request = sendNativeMessage({
          action: "download",
          url: downloadItem.url,
          filename: filename,
          referrer: downloadItem.referrer || "",
          // Unknown is 0 on this protocol. Firefox reports -1 for a length it
          // does not know yet; the primary refuses a negative size outright.
          fileSize: knownByteSize(downloadItem.totalBytes) ?? (buzzheavierProof ? buzzheavierProof.total : 0),
          ...(browserFetch && browserFetch.directory ? {directory: browserFetch.directory} : {}),
          ...userAgent,
        });
        if (buzzheavier) {
          let deadlineTimer;
          try {
            result = await Promise.race([
              request,
              new Promise(resolve => {
                deadlineTimer = setTimeout(() => resolve(null), BUZZHEAVIER_NATIVE_DEADLINE_MS);
              }),
            ]);
          } finally {
            clearTimeout(deadlineTimer);
          }
        } else result = await request;
      } catch {}
    }

    if (!browserFetch && !gofileDelivery) console.log("Cove: native host response", buzzheavier ? "Buzzheavier download" : JSON.stringify(result));

    // A terminal browser event during the native wait must not grant stale
    // ownership or restart an item the user has already ended.
    if (result && result.status === "ok" && endedHandoffs.has(dlId)) {
      recentIntercepted.delete(downloadItem.url);
      if (browserFetch) CoveFuckingfast.onRefused(browserFetch);
      return;
    }

    if (gofileDelivery && result && result.status === "ok" && result.proof === "gofile-relay-v1") {
      // Cove may already have accepted the transfer when a second tab makes
      // correlation ambiguous. Firefox keeps its copy: a duplicate is the
      // safe failure, rather than cancelling a download we cannot identify.
      // Wait for persistence before granting ownership, so a conflict during
      // that await cannot expose a tentative owner to completion listeners.
      await saveInterceptedIds();
      if (!confirmGofileCorrelation()) return;
      if (endedHandoffs.has(dlId)) {
        recentIntercepted.delete(downloadItem.url);
        return;
      }
      try {
        await browser.downloads.cancel(dlId);
      } catch { /* Firefox may already have completed its copy. */ }
      // A cancel request already issued cannot be withdrawn, but a conflict
      // during that API await must still prevent ownership and erasure.
      if (!confirmGofileCorrelation()) return;
      if (endedHandoffs.get(dlId) === "erased") return;
      interceptedIds.add(dlId);
      ownedDownloads.set(dlId, ownedIdentity);
      markIntercepted(downloadItem.url);
      persistInterceptedIds();
      browser.downloads.erase({id:dlId}).catch(() => {});
      showNotification("Download sent to Cove", "Gofile download");
      return;
    }

    if (result && result.status === "ok" && (!gofileDelivery || result.proof === "gofile-relay-v1")) {
      keepBrowserCopy = false;
      if (gofileDelivery) markIntercepted(downloadItem.url);
      if (browserFetch) CoveFuckingfast.onIntercepted(browserFetch);
      // Confirmed: native host accepted this download. Now cancel the browser copy.
      interceptedIds.add(dlId);
      ownedDownloads.set(dlId, ownedIdentity);
      await saveInterceptedIds();
      try {
        await browser.downloads.cancel(dlId);
      } catch {
        // The browser download completed before pause() could hold it, so both
        // the browser and Cove will have the file. Cancel-first can lose it
        // silently when Cove is unavailable.
      }
      browser.downloads.erase({ id: dlId }).catch(() => {});
      showNotification("Download sent to Cove", gofileDelivery ? "Gofile download" : buzzheavier ? "Buzzheavier download" : filename || (browserFetch ? "Browser download" : downloadItem.url));
    } else {
      // Match the released ordinary/Fuckingfast flow: hold dedup and the
      // claim until resume settles. Gofile remains protected by gofilePending.
      if (!gofileDelivery) await resumeOnce();
      // Native host failed or is unavailable. Clear the dedup mark so the
      // browser's original download proceeds unimpeded and future intercepts
      // of the same URL are not blocked.
      recentIntercepted.delete(downloadItem.url);
      // `result` may be null/undefined if the host replied with malformed JSON,
      // so don't dereference it: an exception here would abort the handler.
      if (browserFetch) CoveFuckingfast.onRefused(browserFetch);
      else if (gofileDelivery) {
        if (result && result.transport !== "error" && result.status === "error") {
          if (typeof result.reason === "string" && result.reason.startsWith("gofile_")) {
            const reason = Object.hasOwn(GOFILE_RELAY_REFUSALS, result.reason) ? result.reason : "gofile_unavailable";
            notifyGofileRefusal({reason, message:GOFILE_RELAY_REFUSALS[reason]});
          }
          else notifyGofileRefusal({reason:"update_cove", message:
            "Update Cove to hand this Gofile download over. Firefox is keeping the download."});
        }
      }
      else if (buzzheavier) console.error("Cove: Buzzheavier download left to browser");
      else if (result && typeof result.reason === "string" && result.reason.startsWith("gofile_") &&
               typeof result.message === "string") notifyGofileRefusal(result);
      else console.error(
        "Cove: native host failed, browser download continues",
        (result && result.message) || "no response"
      );
    }
  } catch (err) {
    if (!gofileDelivery) throw err;
    recentIntercepted.delete(downloadItem.url);
    console.error("Cove: Gofile handoff failed, Firefox download continues");
  } finally {
    if (gofileSession) gofileSession.token = null;
    gofileSession = null;
    gofileCorrelation = null;
    await resumeOnce();
    pendingHandoffs.delete(dlId);
    endedHandoffs.delete(dlId);
    if (gofileDelivery) gofilePending.delete(downloadItem.url);
    if (buzzheavier) buzzheavierPending.delete(downloadItem.url);
  }
}

// ---- Context menu ----

// Registered unconditionally at top level rather than inside onInstalled:
// onInstalled only fires on an actual install/update, not on a normal
// browser restart, and Firefox's persistent background page does not
// persist previously-created menu items across a restart -- so an
// onInstalled-only registration disappears the first time Firefox restarts
// after install. Running this at top level re-registers the menu every
// time the background page loads (every Firefox startup; every Chrome MV3
// service-worker wake), which is exactly what's needed on Firefox and a
// harmless duplicate-id no-op on Chrome.
// Message types media.js owns. Listed here rather than in media.js so the
// Chrome build, which has no media.js, still recognises and answers them.
const MEDIA_MESSAGE_TYPES = new Set([
  "getDetectedStreams",
  "getMediaPageUrl",
  "downloadMedia",
  // The popup's original message for a detected stream. The detector that
  // finds one is Firefox-only, so the send that answers it belongs to that
  // bundle's adapter and not here; a build without the adapter answers that it
  // has no such route rather than handing an arbitrary address to Cove.
  "downloadStream",
]);

function registerContextMenu() {
  const create = () => browser.contextMenus.create(
    {
      id: "download-with-cove",
      title: "Download with Cove",
      // The media runtime adds the media targets when it loaded. A build
      // without it - or one whose import failed - offers links and images.
      contexts: ["link", "image"].concat(
        typeof CoveMedia !== "undefined" ? CoveMedia.contexts : []
      ),
    },
    () => {
      if (browser.runtime.lastError) {
        const message = browser.runtime.lastError.message || "";
        if (!/duplicate id/i.test(message)) {
          console.error("Cove: context menu create error:", browser.runtime.lastError);
        }
      } else {
        console.log("Cove: context menu registered");
      }
    }
  );

  // Chrome keeps menu items across service worker restarts and across an
  // extension update, and answers a second create() for the same id with a
  // duplicate-id error while leaving the installed item exactly as it was -
  // contexts included. Swallowing that error is therefore not the same as
  // registering: an install upgrading from the links-and-images build would
  // keep those two contexts for good and never acquire video and audio.
  // Clearing first is what makes the registration describe this build rather
  // than whichever one happened to install the item.
  //
  // Creation has to wait for the removal to finish, or the outstanding
  // removal takes the new item with it and the extension is left with no menu
  // at all. Which completion signal is available depends on the browser:
  // Chrome answers with a callback and only gained promise support for this
  // call in 123, which this manifest does not require; Firefox is
  // promise-only and validates its arguments. Take whichever arrives, and
  // create exactly once either way.
  let created = false;
  const createOnce = () => {
    if (created) return;
    created = true;
    create();
  };

  let pending;
  try {
    pending = browser.contextMenus.removeAll(createOnce);
  } catch (e) {
    // The callback was rejected, so nothing was removed and nothing was
    // scheduled. Ask again the way this browser wants to be asked.
    try {
      pending = browser.contextMenus.removeAll();
    } catch (e2) {
      // No usable removeAll at all: create as before. An existing item then
      // stays as it is, which the duplicate-id branch above already reports.
      createOnce();
      return;
    }
  }
  if (pending && typeof pending.then === "function") {
    pending.then(createOnce, createOnce);
  }
}

registerContextMenu();

const DOWNLOAD_CONTEXT_DECLINE = "Cove did not take this download: its window could not be confirmed as a normal window.";

browser.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== "download-with-cove") return;
  if (!isNormalContext(tab)) {
    showNotification("Download left to browser", DOWNLOAD_CONTEXT_DECLINE);
    return;
  }
  console.log("Cove: context menu clicked", info.menuItemId, info.linkUrl || info.srcUrl);

  // The video and audio targets are new here, and a browser that publishes a
  // media-target policy opts into both halves of it. Firefox publishes none
  // and keeps exactly the behaviour it shipped with.
  const mediaAction = info.mediaType === "video" || info.mediaType === "audio";
  const mediaPolicy = (typeof CoveMediaCapability !== "undefined" &&
    CoveMediaCapability.rejectMediaTarget) || null;

  // First half: for a media action the element's own source is what was
  // selected. A link target otherwise wins - which is right for the link and
  // image targets this menu shipped with, and wrong for media, because a
  // player wrapped in a hyperlink would hand over the link's destination, a
  // page, in place of the media the user pointed at. An element with no
  // source of its own still follows its link.
  const target = (mediaPolicy && mediaAction)
    ? (info.srcUrl || info.linkUrl || "")
    : (info.linkUrl || info.srcUrl || "");

  // Second half: a media element's src is allowed to name a playlist
  // describing a stream rather than a file, and this build ships no stream
  // handling. Refusing here, before the address below is chosen, is what
  // stops a link on the same element, the page address, or a page fallback
  // from standing in for a media source that was just refused. Ordinary link
  // and image targets never reach this, and neither does a download the
  // browser itself started.
  if (mediaAction && mediaPolicy &&
      (mediaPolicy(info.srcUrl || "") || mediaPolicy(target))) {
    // Same silent outcome as any other target the menu cannot hand over, and
    // recorded so a support report can tell a refusal from nothing happening.
    diagRecord("extension.background", "request_failed", "WARNING",
               { reason: "unsupported", trigger: "context_menu" });
    return;
  }

  // A media srcUrl the browser cannot hand over directly - an MSE player's
  // blob: URL - is where the capability may name an alternative. Only
  // Firefox's does; on Chrome, and on any build with no media runtime, there
  // is no fallback and a non-http target is simply ignored rather than being
  // replaced by the page it sits on.

  const fallbackUrl = typeof CoveMedia !== "undefined"
    ? CoveMedia.pageFallbackUrl(tab, info)
    : "";
  const url = /^https?:\/\//i.test(target) ? target : fallbackUrl;
  if (!url) return;
  if (refuseGofileTarget(url)) return;

  let filename = (fallbackUrl && url === fallbackUrl)
    ? CoveMedia.mediaFilename(tab, url)
    : null;
  if (!filename) {
    try {
      const pathname = new URL(url).pathname;
      const parts = pathname.split("/");
      const last = parts[parts.length - 1];
      if (last && last.includes(".")) filename = decodeURIComponent(last);
    } catch {}
  }

  const result = await sendNativeMessage({
    action: "download",
    url: url,
    filename: filename,
    referrer: info.pageUrl || "",
    ...(await userAgentField()),
  });

  if (result && result.status === "ok") {
    showNotification("Download sent to Cove", filename || url);
  } else {
    // Same as above: a malformed reply can be null, and throwing here would
    // skip the browser fallback entirely - the one thing that must not fail.
    const reason = (result && result.message) || "no response";
    if (url === fallbackUrl) {
      // The browser would save the watch page's HTML, not the video.
      showNotification("Cove error", reason);
      return;
    }
    console.error("Cove: context menu send failed, falling back to browser", reason);
    try {
      markIntercepted(url);
      await browser.downloads.download({ url, filename: filename || undefined, saveAs: false });
      showNotification("Cove unavailable", "Downloading in browser instead");
    } catch (fallbackErr) {
      showNotification("Cove error", reason);
    }
  }
});

// ---- Keyboard shortcut ----

browser.commands.onCommand.addListener(async (command) => {
  if (command === "toggle-intercept") {
    await ensureSettings();  // toggle from the real value, not defaults
    // Only the field the shortcut owns. Sending the rest of the in-memory copy
    // along would make every keystroke a full overwrite of settings this
    // context may not have been told about.
    const result = await updateSettings({ enabled: !settings.enabled });
    if (!result.ok) return;
    updateBadge();
    showNotification(
      "Cove Interception",
      settings.enabled ? "Download interception enabled" : "Download interception disabled"
    );
  }
});

// ---- Badge ----

// MV3 renamed browserAction -> action; fall back for MV2 Firefox.
const browserAction = browser.action || browser.browserAction;

// The single place the badge is painted. Everything that wants to change it
// goes through here, so precedence is decided once: a disabled extension says
// OFF no matter what else is happening. media.js used to write the badge
// itself, which erased that.
let badgeMediaCount = 0;

function renderBadge({ mediaCount } = {}) {
  if (mediaCount !== undefined) badgeMediaCount = mediaCount;
  if (!settings.enabled) {
    browserAction.setBadgeText({ text: "OFF" });
    browserAction.setBadgeBackgroundColor({ color: "#6b6b80" });
    return;
  }
  if (badgeMediaCount > 0) {
    browserAction.setBadgeText({ text: String(badgeMediaCount) });
    browserAction.setBadgeBackgroundColor({ color: "#50e6cf" });
    return;
  }
  browserAction.setBadgeText({ text: "" });
}

function updateBadge() {
  renderBadge();
}

// ---- Notifications ----

function showNotification(title, message) {
  browser.notifications.create({
    type: "basic",
    iconUrl: "icons/icon-96.png",
    title: title,
    message: message,
  });
}

// ---- Message handler for popup/options ----

browser.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "getSettings") {
    // The pill asks a different question: not "what are the settings" but
    // "may I show here". The popup and the options page keep the original
    // answer - the whole settings object - unchanged.
    if (msg.forPill === true) {
      resolvePillPermission(sender).then(sendResponse);
      return true;
    }
    ensureSettings().then(() => sendResponse(settings));
    return true; // async: wait for settings to load before responding
  }
  // The options page sends the fields the user actually edited, so a page that
  // has been open long enough for its snapshot to go stale cannot carry that
  // snapshot over anything else.
  if (msg.type === "updateSettings") {
    if (!fromExtensionPage(sender, "options/options.html")) {
      sendResponse({ ok: false, reason: "unsupported" });
      return;
    }
    updateSettings(msg.changes).then((result) => {
      updateBadge();
      sendResponse(result);
    });
    return true; // async
  }
  if (msg.type === "saveSettings") {
    // The popup's one settings gesture is the on/off toggle, and it sends the
    // whole object back to make it. Narrowing it to the field it actually
    // changes is what keeps the copy it read moments ago from overwriting a
    // write that landed in between - the popup does not have to know that, and
    // a context authorised for one field is not a general settings writer.
    if (!fromExtensionPage(sender, "popup/popup.html")) {
      sendResponse({ ok: false, reason: "unsupported" });
      return;
    }
    const enabled = msg.settings ? msg.settings.enabled : undefined;
    updateSettings(enabled === undefined ? {} : { enabled }).then((result) => {
      updateBadge();
      sendResponse(result);
    });
    return true; // async
  }
  // Which site the pill's options menu is offering to exclude. Answered from
  // the sender record alone, so the label the user reads names the page the
  // exclusion would actually be recorded for.
  if (msg.type === "getPillSiteHost") {
    const host = excludableHost(sender);
    sendResponse(host ? { ok: true, host } : { ok: false, reason: "unsupported" });
    return;
  }
  if (msg.type === "requestExcludeConfirmation") {
    requestExcludeConfirmation(sender, msg.expectHost).then(sendResponse);
    return true; // async
  }
  // The old direct content-script authority is deliberately closed. A real
  // click redressed by a hostile page may open a confirmation tab, but it may
  // never mutate settings by itself.
  if (msg.type === "excludeCurrentSite") {
    sendResponse({ ok: false, reason: "unsupported" });
    return;
  }
  if (msg.type === "getExcludeConfirmation" ||
      msg.type === "confirmExcludeSite" ||
      msg.type === "cancelExcludeConfirmation") {
    if (!fromExtensionPage(sender, "confirm-exclude.html")) {
      sendResponse({ ok: false, reason: "unsupported" });
      return;
    }
    const action = msg.type === "getExcludeConfirmation"
      ? getExcludeConfirmation(msg.token)
      : msg.type === "confirmExcludeSite"
        ? confirmExcludeSite(msg.token)
        : cancelExcludeConfirmation(msg.token);
    action.then(sendResponse);
    return true; // async
  }
  if (msg.type === "getStatus") {
    sendNativeMessage({ action: "status" }).then(sendResponse);
    return true; // async
  }
  if (msg.type === "ping") {
    sendNativeMessage({ action: "ping" }).then(sendResponse);
    return true;
  }
  // Media messages belong to the media runtime. Without it the popup's stream
  // list gets an empty answer and the pill does not exist to ask. Chrome loads
  // the runtime but no stream detector, so it answers that list empty too.
  if (MEDIA_MESSAGE_TYPES.has(msg.type)) {
    if (typeof CoveMedia === "undefined") {
      if (msg.type === "getDetectedStreams") sendResponse([]);
      else if (msg.type === "getMediaPageUrl") sendResponse({ url: "" });
      else sendResponse({
        ok: false,
        reason: "unsupported",
        error: "Video downloads are not available in this build",
      });
      return;
    }
    if (msg.type === "downloadMedia") {
      // The pill that sent this may already have been invalidated: a click and
      // an exclusion can cross. Checked here, before delegation, so a refused
      // request leaves no dedup mark, no native request and no
      // notification behind it. "unsupported" is the reason a refused media
      // target already answers with, and the pill already renders it, so this
      // needs no new vocabulary on either side.
      resolvePillPermission(sender).then((permission) => {
        if (!pillPermitted(permission)) {
          sendResponse({
            ok: false,
            reason: "unsupported",
            error: "Downloads are turned off for this site",
          });
          return;
        }
        const handled = CoveMedia.handleMessage(msg, sender, sendResponse);
        if (handled === false) {
          sendResponse({
            ok: false,
            reason: "unsupported",
            error: "Stream downloads are not available in this build",
          });
        }
      });
      return true;
    }
    const handled = CoveMedia.handleMessage(msg, sender, sendResponse);
    // false is "nothing in this build owns it" - a legacy message whose
    // capability this bundle does not ship. Answering it is what keeps the
    // caller from waiting on a channel that simply closes, and it is
    // deliberately an answer rather than a send: there is no route behind it.
    if (handled !== false) return handled;
    sendResponse({
      ok: false,
      reason: "unsupported",
      error: "Stream downloads are not available in this build",
    });
    return;
  }
  // Content scripts and the popup cannot load diagnostics.js themselves (the
  // manifest lists one script per context), so they report through here.
  if (msg.type === "coveDiag") {
    diagRecord(msg.component, msg.event, msg.level, msg.fields, msg.requestId);
    sendResponse({ ok: true });
    return;
  }
  if (msg.type === "coveDiagReport") {
    // Wait for hydration: a report is only useful if it has the whole ring.
    diagReady.then(() => {
      sendResponse({ ok: true, text: coveDiag ? coveDiag.report() : "" });
    });
    return true;
  }
  if (msg.type === "coveDiagClear") {
    // Also gated, so a clear cannot be undone by a hydration still in flight.
    diagReady.then(() => {
      if (!coveDiag) {
        sendResponse({ ok: false });
        return;
      }
      Promise.resolve(coveDiag.clear()).then((ok) => sendResponse({ ok: !!ok }));
    });
    return true;
  }
});


// ---- Init ----

settingsReady.then(updateBadge);

// Startup connectivity test. The reply body is never logged raw: it is a
// native-message payload, and those are exactly what must not be retained.
sendNativeMessage({ action: "ping" }).then((r) => {
  diagRecord("extension.background", "native_ping_result", "INFO", {
    status: (r && r.status) || "none",
    appVersion: (r && r.version) || "unknown",
  });
  // Carry the version into the report header too: an event buried in a
  // 300-line ring is not what a supporter reads first.
  if (r && r.status === "ok" && r.version) diagSetAppVersion(r.version);
}).catch(() => {
  diagRecord("extension.background", "native_ping_result", "WARNING", {
    status: "transport_error",
  });
});
