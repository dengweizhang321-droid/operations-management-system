/**
 * Pure rules of the AI browser service (contract docs/ai-browser-control-20261223 §2).
 * No I/O. Functions that are also serialised into the page (isInternalHost,
 * isSensitiveElement) must stay self-contained: no references to anything outside themselves.
 */

/** hostname as `new URL()` returns it (IPv6 may be bracketed). Self-contained. */
export function isInternalHost(hostname, options) {
  let host = String(hostname || "").toLowerCase();
  if (host.startsWith("[")) host = host.slice(1, -1);
  host = host.replace(/\.+$/, "");
  if (!host) return true;
  const v4Internal = (parts) => {
    const [a, b, c] = parts;
    if (a === 0 || a === 10 || a === 127 || a >= 224) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && (b === 168 || (b === 0 && (c === 0 || c === 2)) || (b === 88 && c === 99))) return true;
    if (a === 198 && (b === 18 || b === 19)) return !(options && options.allowFakeDns);
    if (a === 198 && b === 51 && c === 100) return true;
    return a === 203 && b === 0 && c === 113;
  };
  const v4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (v4) return v4Internal(v4.slice(1).map(Number));
  if (host.includes(":")) {
    let text = host.split("%")[0];
    const tail = /(\d+)\.(\d+)\.(\d+)\.(\d+)$/.exec(text);
    if (tail) {
      const n = tail.slice(1).map(Number);
      text = text.slice(0, tail.index) + ((n[0] << 8) | n[1]).toString(16) + ":" + ((n[2] << 8) | n[3]).toString(16);
    }
    const halves = text.split("::");
    if (halves.length > 2) return true;
    const head = halves[0] ? halves[0].split(":") : [];
    const rest = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
    const fill = halves.length === 2 ? 8 - head.length - rest.length : 0;
    const g = [...head, ...Array(Math.max(fill, 0)).fill("0"), ...rest].map((x) => parseInt(x, 16));
    if (g.length !== 8 || g.some((x) => !(x >= 0 && x <= 0xffff))) return true;
    const embedded = (hi, lo) => v4Internal([hi >> 8, hi & 255, lo >> 8, lo & 255]);
    const zeros = (from, to) => g.slice(from, to).every((x) => x === 0);
    if (zeros(0, 5) && g[5] === 0xffff) return embedded(g[6], g[7]); // IPv4-mapped
    if (zeros(0, 4) && g[4] === 0xffff && g[5] === 0) return embedded(g[6], g[7]); // IPv4-translated (::ffff:0:a.b.c.d)
    if (g[0] === 0x64 && g[1] === 0xff9b && zeros(2, 6)) return embedded(g[6], g[7]); // NAT64
    if ((g[0] & 0xe000) !== 0x2000) return true; // only global unicast is public
    if (g[0] === 0x2001 && g[1] === 0x0db8) return true;
    if (g[0] === 0x2002) return embedded(g[1], g[2]); // 6to4
    return false;
  }
  if (!host.includes(".")) return true;
  return /(^|\.)(localhost|local|lan|internal|home\.arpa|test)$/.test(host);
}

/** Parsed URL when it is plain http(s) without credentials, otherwise null. */
export function parseWebUrl(raw) {
  if (typeof raw !== "string" || !raw || raw.length > 8192) return null;
  let url;
  try { url = new URL(raw); } catch { return null; }
  if ((url.protocol !== "http:" && url.protocol !== "https:") || url.username || url.password) return null;
  return url;
}

/** A plain public DNS name (no port, path, credentials, IP literal or internal name), lower-cased; otherwise null. */
export function parsePublicHost(raw) {
  if (typeof raw !== "string" || !raw || raw.length > 253 || !/^[a-z0-9_.-]+$/i.test(raw)) return null;
  const host = raw.toLowerCase();
  const labels = host.split(".");
  if (labels.length < 2 || !labels.every((label) => /^[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?$/.test(label))) return null;
  if (!/^[a-z]/.test(labels[labels.length - 1]) || isInternalHost(host)) return null;
  const url = parseWebUrl(`https://${host}/`);
  return url?.hostname === host ? host : null;
}

export function isBlockedDocumentHost(hostname, suffixes) {
  const host = String(hostname || "").toLowerCase().replace(/\.+$/, "");
  return suffixes.some((suffix) => host === suffix || host.endsWith("." + suffix));
}

/** Addresses returned by DNS for a public name; 198.18/15 is the local proxy's virtual range. */
export function hasInternalAddress(addresses) {
  return addresses.some((item) => isInternalHost(item.address ?? item, { allowFakeDns: true }));
}

/** Second layer inside Chrome itself. IPv6 patterns are unbracketed (Chrome ignores "[::1]"). */
export function hostResolverRules(excludeHost) {
  const patterns = [
    "localhost", "*.localhost", "*.local", "*.lan", "*.internal", "*.home.arpa", "*.test",
    "localhost.", "*.localhost.", "*.local.", "*.lan.", "*.internal.", "*.home.arpa.", "*.test.",
    "0.*", "10.*", "127.*", "169.254.*", "192.168.*", "198.18.*", "198.19.*",
  ];
  for (let i = 16; i <= 31; i += 1) patterns.push(`172.${i}.*`);
  for (let i = 64; i <= 127; i += 1) patterns.push(`100.${i}.*`);
  // Two colons so that "name:port" (which Chrome also matches) never hits an IPv6 pattern.
  patterns.push("::", "::1", "[::1]", "::*", "fc*:*:*", "fd*:*:*", "fe*:*:*");
  const rules = patterns.map((pattern) => `MAP ${pattern} ~NOTFOUND`);
  if (excludeHost) rules.push(`EXCLUDE ${excludeHost}`);
  return rules.join(", ");
}

// Secret parameter names: a whole word of the name (apiKey -> api, key) or an unambiguous
// part of it. A plain substring rule would also blank keyword= and authorId=.
const SECRET_WORDS = new Set(["token", "ticket", "code", "secret", "key", "sid", "session", "auth", "oauth",
  "authorization", "sign", "signature", "password", "passwd", "pwd", "otp", "captcha"]);
const SECRET_PART = /token|ticket|secret|session|sessid|signature|passw|authorization|authkey|apikey|appkey|accesskey|privatekey|signkey|code$/;

export function isSecretName(raw) {
  let name = String(raw);
  try { name = decodeURIComponent(name); } catch { /* judged as written */ }
  name = name.replace(/key[_-]?word/gi, "kw"); // keyWord is a search term, not a key
  const words = name.replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  return words.some((word) => SECRET_WORDS.has(word)) || SECRET_PART.test(words.join(""));
}

/** Replaces the value after every `prefix` match whose captured name is secret. */
function maskValues(text, prefix, value) {
  let out = "";
  let last = 0;
  prefix.lastIndex = 0;
  for (let match = prefix.exec(text); match; match = prefix.exec(text)) {
    if (match.index < last || !isSecretName(match[1])) continue;
    value.lastIndex = prefix.lastIndex;
    if (!value.exec(text)) continue;
    out += text.slice(last, prefix.lastIndex) + "***";
    last = value.lastIndex;
  }
  return out + text.slice(last);
}

export function redactQuery(text) {
  const plain = maskValues(String(text ?? ""), /[?&#;]([^=&#?;/\s"'<>]+)=/g, /[^&#\s"'<>]+/y);
  return maskValues(plain, /(?:%3F|%26|%23)((?:(?!%3D|%26|%23|%3F)[^=&#\s"'<>])+)%3D/gi, /(?:(?!%26|%23)[^&#\s"'<>])+/y);
}

/** A sign-in page by its address; only a hint for needsLogin. */
export function isLoginAddress(raw) {
  try {
    const url = new URL(raw);
    return /(^|\.)(login|passport|plogin|havanalogin)\./.test(url.hostname) || /\/(login|signin)\b/i.test(url.pathname);
  } catch {
    return false;
  }
}

/**
 * DNS verdict per host, shared by concurrent requests and cached briefly. A failed or slow
 * lookup is not a refusal; a slow one still counts once it arrives.
 */
export function createResolver({ lookup, waitMs = 1500, ttlMs = 30_000, failureTtlMs = 5000, now = Date.now }) {
  const cache = new Map();
  return async function resolvesInternal(hostname) {
    const host = String(hostname).toLowerCase().replace(/\.+$/, "");
    if (host.startsWith("[") || /^[\d.]+$/.test(host)) return false; // literals are judged by isInternalHost
    let entry = cache.get(host);
    if (!entry || now() >= entry.until) {
      const fresh = { until: Infinity, slow: false };
      fresh.verdict = Promise.resolve().then(() => lookup(host)).then(
        (addresses) => { fresh.until = now() + ttlMs; fresh.slow = false; return hasInternalAddress(addresses); },
        () => { fresh.until = now() + failureTtlMs; fresh.slow = false; return false; },
      );
      if (cache.size > 1000) cache.clear();
      cache.set(host, entry = fresh);
    }
    if (entry.slow) return false;
    let timer;
    const limit = new Promise((resolve) => { timer = setTimeout(() => { entry.slow = entry.until === Infinity; resolve(false); }, waitMs); });
    try { return await Promise.race([entry.verdict, limit]); } finally { clearTimeout(timer); }
  };
}

/** May this URL be requested? `aiDocument` adds the blocked-site list. */
export function createUrlGate({ blockedHosts, testOrigin = null, resolvesInternal }) {
  return async function allowedUrl(raw, { aiDocument = false } = {}) {
    let url;
    try { url = new URL(raw); } catch { return false; }
    if (["data:", "blob:", "about:"].includes(url.protocol)) return true;
    if (!["http:", "https:", "ws:", "wss:"].includes(url.protocol)) return false;
    if (aiDocument && isBlockedDocumentHost(url.hostname, blockedHosts)) return false;
    if (testOrigin && url.origin === testOrigin) return true;
    if (isInternalHost(url.hostname)) return false;
    return !await resolvesInternal(url.hostname);
  };
}

/** Runs in the page. Self-contained. */
export function isSensitiveElement(el) {
  const attr = (node, name) => (node.getAttribute(name) || "").toLowerCase();
  if (!el || !el.getAttribute) return false;
  if (el.type === "password" || attr(el, "type") === "password") return true;
  const complete = attr(el, "autocomplete").split(/\s+/);
  if (complete.some((t) => t === "current-password" || t === "new-password" || t === "one-time-code" || t.startsWith("cc-"))) return true;
  const field = /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable;
  let words = ["name", "id", "aria-label", "placeholder"].map((name) => attr(el, name)).join(" ");
  if (field) {
    for (const label of el.labels || []) words += " " + (label.innerText || "").toLowerCase();
    const root = el.getRootNode();
    for (const id of attr(el, "aria-labelledby") ? el.getAttribute("aria-labelledby").split(/\s+/) : []) {
      words += " " + ((root.getElementById && root.getElementById(id)?.textContent) || "").toLowerCase();
    }
    const style = el.ownerDocument.defaultView.getComputedStyle(el);
    if (style.webkitTextSecurity && style.webkitTextSecurity !== "none") return true;
  }
  return field && /password|passwd|pwd|otp|captcha|验证码|密码|校验码/.test(words);
}

export const HIDDEN = "[已隐藏]";
const INPUT_ROLES = new Set(["textbox", "searchbox", "combobox", "spinbutton", "listbox", "slider"]);

function parseLine(line) {
  const match = /^(\s*)- '?([a-zA-Z]+)/.exec(line);
  if (!match) return null;
  const indent = match[1].length;
  const role = match[2];
  const ref = /\[ref=((?:f\d+)?e\d+)\]/.exec(line)?.[1] ?? null;
  // "bare" = role, optional quoted name and attributes, nothing that could be a value.
  const bare = /^\s*- '?[a-zA-Z]+( "(?:[^"\\]|\\.)*")?( \[[^\]]*\])*'?$/.test(line);
  return { indent, role, ref, bare, hasInlineValue: !bare && !line.endsWith(":") };
}

/** Refs whose element has to be checked before the snapshot may be returned. */
export function refsToInspect(snapshot) {
  const refs = [];
  for (const line of snapshot.split("\n")) {
    const info = parseLine(line);
    if (info?.ref && (INPUT_ROLES.has(info.role) || info.hasInlineValue)) refs.push(info.ref);
  }
  return refs;
}

/**
 * Removes values of sensitive fields. `hiddenRefs` = checked and sensitive or undeterminable;
 * an input without a ref cannot be checked and loses its value; `secrets` are the sensitive
 * values themselves, removed wherever else the page repeats them.
 */
export function maskSnapshot(snapshot, { hiddenRefs = new Set(), secrets = [], hideAllInputs = false } = {}) {
  const out = [];
  let skipDeeperThan = -1;
  for (const line of snapshot.split("\n")) {
    if (skipDeeperThan >= 0) {
      if (line.length - line.trimStart().length > skipDeeperThan) continue;
      skipDeeperThan = -1;
    }
    const info = parseLine(line);
    const input = info && INPUT_ROLES.has(info.role);
    if (info && ((info.ref && hiddenRefs.has(info.ref)) || (input && !info.bare && (hideAllInputs || !info.ref)))) {
      out.push(`${" ".repeat(info.indent)}- ${info.role} ${HIDDEN}${info.ref ? ` [ref=${info.ref}]` : ""}`);
      skipDeeperThan = info.indent;
      continue;
    }
    out.push(line);
  }
  return scrubSecrets(out.join("\n"), secrets);
}

export function scrubSecrets(text, secrets) {
  let result = String(text ?? "");
  const variants = new Set();
  for (const value of secrets) {
    const collapsed = String(value).replace(/\s+/g, " ").trim();
    for (const item of [String(value), collapsed]) {
      // Shorter values are removed structurally only; replacing them would shred the page text.
      if (item.trim().length < 3) continue;
      variants.add(item);
      variants.add(JSON.stringify(item).slice(1, -1));
      variants.add(item.replaceAll("'", "''"));
    }
  }
  for (const item of [...variants].sort((a, b) => b.length - a.length)) result = result.split(item).join(HIDDEN);
  return result;
}

export function sliceText(text, offset, size = 24_000) {
  const splits = (at) => at > 0 && at < text.length && /[\uD800-\uDBFF]/.test(text[at - 1]);
  let end = Math.min(text.length, offset + size);
  if (splits(end)) end -= 1;
  return { text: text.slice(offset, end), offset, nextOffset: end < text.length ? end : null, totalCharacters: text.length };
}

/** True when `command` is the main Chrome process of exactly this data dir and CDP port. */
export function isOwnBrowserCommand(command, dataDir, cdpPort) {
  const line = String(command).normalize("NFC");
  const escape = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return /^\/(?:(?! [-\/]).)*\/Google Chrome(?= --|$)/.test(line)
    && !/ --type=/.test(line)
    && new RegExp(` --user-data-dir=${escape(dataDir.normalize("NFC"))}(?= --|$)`).test(line)
    && new RegExp(` --remote-debugging-port=${Number(cdpPort)}(?= |$)`).test(line);
}

export class ServiceError extends Error {
  constructor(code, status, message, extra) {
    super(message);
    this.code = code;
    this.status = status;
    this.extra = extra;
  }
}

/** One conversation at a time, plus the per-operation step budget. */
export class Occupancy {
  constructor({ now = Date.now, idleMs = 600_000, stepLimit = 60 } = {}) {
    Object.assign(this, { now, idleMs, stepLimit, holder: null, operationId: null, lastAt: 0, steps: new Map() });
  }

  get busy() { return this.holder !== null && this.now() - this.lastAt < this.idleMs; }

  /** Holder whose occupancy just ran out, or null. */
  expire() {
    if (this.holder === null || this.now() - this.lastAt < this.idleMs) return null;
    const holder = this.holder;
    this.holder = this.operationId = null;
    return holder;
  }

  acquire(holder, operationId) {
    if (this.holder !== null && this.holder !== holder) {
      throw new ServiceError("browser_busy", 409, "浏览器正在被另一个对话使用。",
        { holder: this.holder, operationId: this.operationId });
    }
    Object.assign(this, { holder, operationId, lastAt: this.now() });
  }

  countStep(operationId) {
    const used = this.steps.get(operationId) ?? 0;
    if (used >= this.stepLimit) throw new ServiceError("browser_step_limit", 409, `本次任务的浏览器操作已达 ${this.stepLimit} 步上限。`);
    this.steps.delete(operationId);
    this.steps.set(operationId, used + 1);
    if (this.steps.size > 2000) this.steps.delete(this.steps.keys().next().value);
  }

  touch() { this.lastAt = this.now(); }

  release(holder) {
    if (this.holder !== holder) return false;
    this.holder = this.operationId = null;
    return true;
  }

  clear() { this.holder = this.operationId = null; }
}
