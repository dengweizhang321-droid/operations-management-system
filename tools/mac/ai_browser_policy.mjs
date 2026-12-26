/**
 * Pure rules of the AI browser service (contract docs/ai-browser-control-20261223 §2).
 * No I/O. Functions that are also serialised into the page (isInternalHost,
 * isSensitiveElement, probeElement) must stay self-contained: no references to anything outside themselves.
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

/**
 * Only for a headless test run on a throwaway profile: the real profile holds saved logins,
 * which Chrome cannot read with a mock keychain.
 */
export const testKeychainArguments = (env, headless) =>
  headless && env.TERUISI_AI_BROWSER_TEST_MOCK_KEYCHAIN === "1" ? ["--use-mock-keychain"] : [];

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

// ---------------------------------------------------------------- operations (contract docs/ai-browser-act-20261224 §2)

const ACTIONS = new Set(["click", "press", "fill", "select", "check"]);

/** 1–20 well-formed steps; click and press only at the end. */
export function parseSteps(steps) {
  const bad = (message = "操作步骤不正确。") => { throw new ServiceError("invalid_request", 400, message); };
  if (!Array.isArray(steps) || !steps.length || steps.length > 20) bad("每次须为 1–20 个操作步骤。");
  return steps.map((step, index) => {
    if (!step || typeof step !== "object" || Array.isArray(step)) bad();
    const { action, ref, value } = step;
    if (Object.keys(step).some((key) => !["action", "ref", "value"].includes(key)) || !ACTIONS.has(action)) bad();
    if (typeof ref !== "string" || !/^(f\d+)?e\d+$/.test(ref)) bad("ref 不正确。");
    if ((action === "click" || action === "press") && index !== steps.length - 1) bad("点击和按键只能是最后一步。");
    if (action === "click") {
      if (value !== undefined) bad();
      return { action, ref };
    }
    if (typeof value !== "string" || [...value].length > 2000) bad("value 须为不超过 2000 字符的文字。");
    if (action === "press" && value !== "Enter" && value !== "Escape") bad("只能按 Enter 或 Escape。");
    if (action === "check" && value !== "on" && value !== "off") bad("check 的值只能是 on 或 off。");
    if (action === "fill" && /[\u0000-\u0009\u000B-\u001F\u007F-\u009F]/.test(value)) bad("value 不能包含控制字符。");
    return { action, ref, value };
  });
}

/**
 * Runs in the page on one element. Self-contained. mode "target" returns the nearest
 * interactive ancestor (or the element itself); otherwise the facts classifyStep reads.
 * Methods are taken from the prototypes so that form field names cannot shadow them;
 * a page that rewrites the prototypes themselves is not defended against.
 */
export function probeElement(el, isSensitive, mode) {
  const roles = ["button", "link", "tab", "checkbox", "radio", "menuitem", "menuitemcheckbox", "menuitemradio", "option",
    "switch", "combobox", "textbox", "searchbox", "slider", "spinbutton", "treeitem"];
  const INTERACTIVE = "a[href],area[href],button,input,select,textarea,summary,label,audio[controls],video[controls],[onclick],"
    + "[tabindex]:not([tabindex='-1']),[contenteditable]:not([contenteditable='false'])," + roles.map((r) => `[role~='${r}']`).join(",");
  const matches = (node, selector) => Element.prototype.matches.call(node, selector);
  const attr = (node, name) => Element.prototype.getAttribute.call(node, name) || "";
  const has = (node, name) => Element.prototype.hasAttribute.call(node, name);
  const chain = (node) => {
    const list = [];
    for (let at = node; at && list.length < 200; at = at.assignedSlot || at.parentElement || at.getRootNode().host) list.push(at);
    return list.filter((item) => item.localName !== "body" && item.localName !== "html");
  };
  const target = chain(el).find((node) => matches(node, INTERACTIVE)) || el;
  if (mode === "target") return target;
  if (!el.isConnected) return { connected: false };

  const all = (root) => [...(root instanceof Element ? Element.prototype.querySelectorAll : DocumentFragment.prototype.querySelectorAll).call(root, "*")];
  const within = (root) => all(root).flatMap((node) => (node.shadowRoot ? [node, ...within(node.shadowRoot)] : [node]));
  const squash = (text) => String(text || "").replace(/\s+/g, " ").trim();
  const shown = (node) => squash([node.innerText ?? node.textContent, node.shadowRoot?.textContent].filter(Boolean).join(" "));
  const tag = el.localName;
  const type = tag === "input" || tag === "button" ? el.type : "";
  const buttonInput = tag === "input" && ["button", "submit", "reset", "image"].includes(type);
  const isField = (node) => (node.localName === "input" && !["button", "submit", "reset", "image"].includes(node.type))
    || node.localName === "textarea" || node.localName === "select" || node.isContentEditable === true;
  const field = isField(el);
  const control = tag === "label" ? el.control : null;
  const subjects = control ? [el, control] : [el];
  const inside = [...within(el), ...(el.shadowRoot ? within(el.shadowRoot) : [])];
  const byIds = (node) => squash(attr(node, "aria-labelledby").split(/\s+/)
    .map((id) => (id && node.getRootNode().getElementById?.(id)?.textContent) || "").join(" "));
  const labelText = (node) => squash([...(node.labels || [])]
    .map((label) => (node.localName === "select" ? (label.innerText || "").replace(node.innerText || "", "") : label.innerText)).join(" "));
  const described = (node) => [attr(node, "aria-label"), byIds(node), attr(node, "title"), attr(node, "alt"),
    node.localName === "input" && ["button", "submit", "reset", "image"].includes(node.type) ? node.value : "",
    node.localName === "button" ? attr(node, "value") : ""];
  const names = [];
  for (const node of subjects) {
    names.push(...described(node), attr(node, "placeholder"), labelText(node));
    if (!isField(node)) names.push(shown(node));
  }
  if (el.localName !== "select" && !el.isContentEditable) {
    for (const node of inside) {
      names.push(...described(node));
      if (node.localName === "title" || node.shadowRoot) names.push(squash(node.shadowRoot?.textContent ?? node.textContent));
    }
  }
  const primary = field ? [attr(el, "aria-label"), byIds(el), labelText(el), attr(el, "placeholder"), attr(el, "title")]
    : buttonInput ? [el.value, attr(el, "aria-label"), attr(el, "title"), attr(el, "alt")]
      : [shown(el), attr(el, "aria-label"), byIds(el), attr(el, "title"), ...inside.flatMap(described), attr(el, "value")];

  const cardish = (node) => /^(input|textarea|select)$/.test(node.localName) && /银行卡|卡号|cvv|cvc|card[-_ ]?(num|no)/i
    .test([attr(node, "name"), attr(node, "id"), attr(node, "aria-label"), attr(node, "placeholder"), labelText(node)].join(" "));
  const secret = (node) => isSensitive(node) || cardish(node);
  const subject = control || el;
  const form = subject.form instanceof HTMLFormElement ? subject.form : Element.prototype.closest.call(el, "form");
  const fields = form ? [...new Set([...Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, "elements").get.call(form), ...within(form)])] : [];
  const submits = (node) => (node.localName === "button" && node.type === "submit")
    || (node.localName === "input" && (node.type === "submit" || node.type === "image"));
  const submit = Boolean(form) && submits(subject);
  const submitter = submit ? subject : fields.find(submits);
  let formAction = "";
  if (form) {
    const written = (submitter && attr(submitter, "formaction")) || attr(form, "action");
    try { formAction = written ? new URL(written, el.baseURI).href : el.ownerDocument.URL; } catch { formAction = ""; }
  }
  const methods = form ? [attr(form, "method"), submitter ? attr(submitter, "formmethod") : ""].map((m) => m.toLowerCase()) : [];

  const textType = (node) => node.localName === "textarea" || node.isContentEditable === true || /\b(textbox|searchbox)\b/.test(attr(node, "role"))
    || (node.localName === "input" && ["text", "search", "email", "tel", "number", "url", "date", "datetime-local", "month", "week", "time"].includes(node.type));
  // Enter in a chat or comment box sends it, whatever else the box calls itself.
  const searchish = (node) => {
    if (!textType(node) || ["email", "tel", "number", "url"].includes(node.type)) return false;
    const said = ["name", "id", "placeholder", "aria-label"].map((n) => attr(node, n)).join(" ").replace(/([a-z])([A-Z])/g, "$1 $2");
    if (/消息|留言|评论|回复|发送|提问|问我|message|comment|reply|chat|prompt|(?<![a-z])ask(?![a-z])/i.test(said)) return false;
    if (node.type === "search" || attr(node, "role") === "searchbox" || /^(q|wd|kw)$/i.test(attr(node, "name"))) return true;
    return node.localName !== "textarea" && node.isContentEditable !== true && /搜索|查找|关键词|搜一搜|search|query|keyword/i.test(said);
  };
  const visible = (node) => node.getClientRects().length > 0 && getComputedStyle(node).visibility !== "hidden";
  const marks = (node) => ["class", "id", "aria-label"].map((n) => attr(node, n)).join(" ");
  const up = chain(el);

  const href = (tag === "a" || tag === "area") && (has(el, "href") || has(el, "xlink:href"))
    ? (() => { try { return new URL(attr(el, "href") || attr(el, "xlink:href"), el.baseURI).href; } catch { return ""; } })() : null;
  const role = attr(el, "role").toLowerCase().split(/\s+/)[0];
  const implicit = href !== null ? "link" : tag === "button" || buttonInput || tag === "summary" ? "button"
    : tag === "select" ? "combobox" : type === "checkbox" || type === "radio" ? type : textType(el) ? "textbox" : "generic";

  const rows = "tr,[role='row'],li,[role='listitem']";
  const around = up.slice(1).find((node) => matches(node, `${rows},[role='dialog'],[role='alertdialog'],dialog,fieldset,form`));
  const row = up.find((node) => matches(node, rows));
  const dialog = up.find((node) => matches(node, "[role='dialog'],[role='alertdialog'],dialog"));
  const heading = dialog && (attr(dialog, "aria-label") || byIds(dialog) || all(dialog).find((n) => /^h[1-6]$/.test(n.localName))?.textContent);

  return {
    connected: true, nearest: target === el, tag, type: tag === "input" || tag === "button" ? type : "", role: role || implicit,
    explicitRole: role, label: squash(primary.find((item) => squash(item))), names: [...new Set(names.map(squash).filter(Boolean))],
    text: buttonInput ? squash(el.value) : field ? "" : shown(el),
    field, labelProxy: tag === "label",
    sensitive: [...subjects, ...inside].some(secret),
    file: [...subjects, ...inside].some((node) => node.localName === "input" && node.type === "file"),
    formSensitive: fields.some((node) => node.nodeType === 1 && secret(node)),
    widget: up.some((node) => /captcha|geetest|yidun|slide[-_]?(verify|code|captcha)|(verify|drag)[-_]?(slider|captcha)|slider[-_](verify|captcha)|nc[-_](container|wrapper|\d)|滑块|安全验证|拖动.{0,8}验证/i.test(marks(node)))
      || /滑块|拖动.{0,8}验证/.test(names.join(" ")),
    // A click on a frame lands in a document that was not judged.
    nested: inside.some((node) => matches(node, `${INTERACTIVE},iframe,frame,object,embed`)),
    href, download: has(el, "download"),
    target: attr(el, "target") || el.ownerDocument.querySelector("base[target]")?.getAttribute("target") || "",
    expanded: has(el, "aria-expanded"),
    pager: up.some((node) => matches(node, "nav,[role='navigation']") || /pagination|pager|分页/i.test(`${attr(node, "class")} ${attr(node, "aria-label")}`)),
    search: searchish(el),
    hasForm: Boolean(form), submit, formAction,
    // What Enter in this element would press.
    enterNames: submitter && submitter !== subject ? [...described(submitter), shown(submitter)].map(squash).filter(Boolean) : [],
    formPost: methods.includes("post"),
    formOtherText: fields.some((node) => node !== el && node.nodeType === 1 && textType(node) && visible(node) && !searchish(node)),
    editable: !el.disabled && !el.readOnly && (textType(el) || el.type === "password"),
    multiline: tag === "textarea" || el.isContentEditable === true,
    options: tag === "select" ? [...el.options].map((o) => ({ label: squash(o.label || o.text), disabled: o.disabled || o.parentElement.disabled === true })) : [],
    context: around ? squash(around.innerText).slice(0, 400) : "",
    identity: [row ? squash(row.innerText) : "", squash(heading)].join("|"),
  };
}

const FORBIDDEN_CJK = {
  money: /付款|支付|充值|提现|转账|汇款|打款|还款/,
  ads: /投放|出价|预算|开启推广/,
  account: /(修改|重置|设置|找回).{0,4}密码|注销(账号|账户|帐号|帐户)|解绑|绑定(手机|银行卡)|实名认证/,
  login: /登录|登陆|(获取|发送).{0,4}验证码/,
};
const FORBIDDEN_LATIN = {
  money: /\b(pay|pays|paying|paid|payment|payments|paynow|checkout|check out|top up|topup|recharge|withdraw|withdrawal|transfer|remit|remittance|repay|repayment)\b/,
  ads: /\b(bid|bids|bidding|budget|budgets|(start|launch|enable) (a |the )?(ad|ads|campaign|promotion))\b/,
  account: /\b((change|reset|set|recover) (your |my |the )?password|(delete|close|deactivate) (your |my |the )?account|unbind|unlink|(bind|link) (your |my )?(phone|card|bank)|verify (your )?identity)\b/,
  login: /\b(sign in|signin|log in|login|(get|send) (a |the )?(verification |sms )?code)\b/,
};
const CONFIRM_CJK = /提交|保存|确认|确定|发送|发布|删除|移除|清空|取消订单|下单|购买|加入|退款|退货|收货|评价|关注|订阅|退出|注销|同意|授权|申请|上传|下载|导入|导出|上架|下架|修改|编辑|添加|新建|点赞|收藏|投票|签到|领取|拉黑|举报|加好友|接受|拒绝|开通|启用|停用|禁用|生成|创建|回复|评论|预约|报名|绑定|兑换|抢购|结算/;
const CONFIRM_LATIN = /\b(submit|save|confirm|ok|okay|send|publish|post|delete|remove|clear|cancel (the )?order|place (the )?order|order now|buy|purchase|add to (cart|bag|basket)|refund|return|receive|review|rate|follow|subscribe|unsubscribe|log ?out|sign ?out|exit|quit|deregister|agree|accept|authori[sz]e|allow|apply|upload|download|import|export|list item|delist|unpublish|edit|modify|update|add|create|new|like|favorite|favourite|vote|claim|block|report|reject|decline|enable|disable|generate|reply|comment|book|join|register|redeem)\b/;
const PAGER_WORDS = new Set(["上一页", "下一页", "上页", "下页", "首页", "末页", "尾页", "更多", "查看更多", "加载更多", "展开", "展开全部", "收起",
  "next", "previous", "prev", "showmore", "loadmore", "showless"]);
const SEARCH_WORDS = new Set(["搜索", "查询", "搜一搜", "百度一下", "search"]);

const tight = (text) => String(text ?? "").normalize("NFKC").replace(/[\s\p{Cf}]/gu, "").toLowerCase();
/** Words for whole-word matching; "S i g n  in", "PayNow" and full-width letters included. */
const latin = (text) => String(text ?? "").normalize("NFKC").replace(/\p{Cf}/gu, "")
  .replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase()
  .replace(/(?<![a-z])[a-z](?:[ ._·-][a-z](?![a-z]))+/g, (spaced) => spaced.replace(/[^a-z]/g, ""))
  .split(/[^a-z0-9]+/).filter(Boolean).join(" ");

function wordHits(names) {
  const cjk = names.map(tight);
  const words = names.flatMap((name) => [latin(name), latin(String(name).toLowerCase())]);
  const forbidden = Object.keys(FORBIDDEN_CJK).filter((kind) => cjk.some((t) => FORBIDDEN_CJK[kind].test(t))
    || words.some((t) => FORBIDDEN_LATIN[kind].test(t)));
  return { forbidden, confirm: cjk.some((t) => CONFIRM_CJK.test(t)) || words.some((t) => CONFIRM_LATIN.test(t)) };
}

const stripHash = (raw) => String(raw).split("#")[0];

/** A news or policy title rather than the name of an action. */
function isHeadline(label) {
  const text = String(label ?? "").normalize("NFKC");
  const han = (text.match(/\p{Script=Han}/gu) || []).length;
  return han >= 10 || (han === 0 && text.split(/\s+/).filter(Boolean).length >= 6);
}

/** An address that says it ends or removes something: a whole path segment, query name or value. */
function destructiveAddress(url) {
  const segments = url.pathname.split("/").map((part) => part.replace(/\.[a-z0-9]+$/i, ""));
  return [...segments, ...[...url.searchParams].flat()]
    .some((part) => /^(logout|signout|delete|del|remove|cancel|unsubscribe|exit|quit)$/i.test(part.replace(/[-_]/g, "")));
}
const FORBIDDEN_REASONS = {
  field: "这里涉及密码、验证码、银行卡或文件上传，请你自己在 AI 浏览器里操作。",
  login: "这是登录页面，请你自己在 AI 浏览器里登录。",
  widget: "这是滑块或验证码，请你自己在 AI 浏览器里完成。",
  words: "这一步涉及付款、投放、账号安全或登录，请你自己在 AI 浏览器里操作。",
};

/**
 * { tier: "direct" | "confirm" | "forbid", goto, reason }. `direct` is an allowlist: anything
 * missing or unknown in `facts` ends at confirm. `goto` = a plain or same-page hash link,
 * which is navigated and never clicked, so no page script runs.
 */
export function classifyStep(facts, step) {
  const unsure = { tier: "confirm", goto: false };
  const forbid = (kind) => ({ tier: "forbid", goto: false, reason: FORBIDDEN_REASONS[kind] });
  if (!facts || !Array.isArray(facts.names) || typeof facts.pageUrl !== "string") return unsure;
  if (facts.sensitive || facts.file || facts.formSensitive) return forbid("field");
  if (isLoginAddress(facts.pageUrl) || (facts.topUrl && isLoginAddress(facts.topUrl))) return forbid("login");
  if (facts.widget) return forbid("widget");
  const click = step.action === "click";
  const url = facts.href ? parseWebUrl(facts.href) : null;
  const anchor = click && Boolean(url) && (facts.tag === "a" || facts.tag === "area") && ["", "link"].includes(facts.explicitRole ?? "")
    && facts.download === false;
  const samePage = anchor && stripHash(url.href) === stripHash(facts.pageUrl);
  const link = anchor && !samePage;
  const goto = link || (samePage && facts.tag === "a" && url.hash.length > 1);
  const enter = step.action === "press" && step.value === "Enter";
  const hits = wordHits([...facts.names, facts.label ?? "", facts.text ?? "", ...((enter && facts.enterNames) || [])]);
  const headline = link && isHeadline(facts.label);
  // A sign-in link is an ordinary link; a headline may mention anything.
  if (!headline && hits.forbidden.some((kind) => !link || kind !== "login")) return forbid("words");
  const confirm = { tier: "confirm", goto };
  if (facts.nested !== false || facts.sensitive !== false || facts.file !== false || facts.formSensitive !== false
    || facts.widget !== false) return confirm;
  const direct = { tier: "direct", goto };
  if (link) return destructiveAddress(url) || (!headline && hits.confirm) ? confirm : direct;
  // A tab such as 商品评价 only switches the view.
  const tab = click && facts.explicitRole === "tab" && facts.submit === false;
  if (hits.confirm && !tab) return confirm;
  if (goto) return direct;
  const plainForm = facts.formPost === false && facts.formOtherText === false;
  const named = Boolean(facts.label) || facts.names.length > 0;
  if (step.action === "press" && step.value === "Escape") return direct;
  if (facts.search === true && plainForm && ((step.action === "fill" && [...step.value].length <= 200 && !/[\r\n]/.test(step.value))
    || enter)) return direct;
  if (!click || facts.labelProxy !== false) return confirm;
  const button = facts.tag === "button" || (facts.tag === "input" && ["button", "submit", "image"].includes(facts.type)) || facts.role === "button";
  const word = tight(facts.text);
  if ((button || facts.tag === "a") && SEARCH_WORDS.has(word) && plainForm) return direct;
  if (facts.submit !== false || facts.field !== false) return confirm;
  if (named && (facts.role === "tab" || facts.tag === "summary" || (facts.expanded === true && button))) return direct;
  if (PAGER_WORDS.has(word) || (facts.pager === true && /^\d{1,4}$/.test(word))) return direct;
  return confirm;
}
