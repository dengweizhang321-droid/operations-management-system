import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import type { Page } from "playwright-core";
import { ensureAlimamaLogin, resetDedicatedAlimamaSession, trustedAlimamaLoginUrl, waitForAlimamaLoginSettled, TmallAlimamaLoginInspectionError } from "../tools/tmall-alimama-login";
import { tmallSafeOriginPath } from "../tools/tmall-saved-login";
import type { TmallSliderOptions } from "../tools/tmall-slider-assist";

const store = { storeKey: "tmall-yijiu", loginMode: "windows_dpapi_credentials" as const };
const clean = { challengePresent: false, credentialRejected: false, temporarilyLocked: false, findings: [] };

test("Both promotion paths use the guard; direct capture starts before navigation and returns only after authentication", async () => {
  const ui = await readFile(new URL("../tools/tmall-promotion-export.ts", import.meta.url), "utf8");
  assert.match(ui, /await ensureAlimamaLogin\(page, store/);
  const direct = await readFile(new URL("../tools/tmall-direct-promotion-export.ts", import.meta.url), "utf8");
  const discovery = direct.slice(direct.indexOf("export async function discoverTmallAlimamaIdentifiers"), direct.indexOf("async function apiCreateTask"));
  assert.ok(discovery.indexOf('page.on("request", captureIdentifiers)') < discovery.indexOf("await page.goto"));
  assert.ok(discovery.indexOf("await waitForIdentity") < discovery.indexOf("return identifiers"));
  assert.doesNotMatch(discovery, /apiCreateTask|\.post\(/);
  assert.match(discovery, /catch\(\(\) => null\)/);
});
function fixture(url = "https://one.alimama.com/index.html") {
  const context = {};
  const state = { url, authenticated: false, attempts: 0 };
  const page = {
    url: () => state.url,
    context: () => context,
    frames: () => [{ url: () => "https://login.taobao.com/member/login.jhtml" }, { url: () => "https://evil.example" }],
  } as unknown as Page;
  const identity = async () => { if (!state.authenticated) throw new Error("waiting_login"); };
  return { state, page, identity };
}

test("Alimama trusted origins reject lookalikes, HTTP and credential URLs", () => {
  assert.equal(trustedAlimamaLoginUrl("https://login.taobao.com/member/login.jhtml", true), true);
  for (const url of ["http://login.taobao.com", "https://login.taobao.com.evil.test", "https://evil.test/?next=login.taobao.com", "https://u:p@login.taobao.com", "https://login.taobao.com:444", "about:blank"]) {
    assert.equal(trustedAlimamaLoginUrl(url), false);
  }
  assert.equal(trustedAlimamaLoginUrl("https://one.alimama.com", true), false);
});

test("Existing Alimama session does not read credentials or submit", async () => {
  const f = fixture(); f.state.authenticated = true;
  await ensureAlimamaLogin(f.page, store, f.identity, {
    inspect: async () => clean,
    login: async () => { throw new Error("must not login"); },
  });
});

test("Expired session submits once through trusted frames then checks identity", async () => {
  const f = fixture("https://login.taobao.com/member/login.jhtml");
  await ensureAlimamaLogin(f.page, store, f.identity, {
    inspect: async () => clean,
    wait: async () => {},
    login: async (page, key) => {
      assert.equal(key, store.storeKey);
      assert.equal(page.frames().length, 1);
      f.state.attempts++;
      f.state.url = "https://one.alimama.com/index.html";
      f.state.authenticated = true;
      return { attempted: true, submitted: true, reason: "submitted" };
    },
  });
  assert.equal(f.state.attempts, 1);
});

test("Challenge, rejection and lock fail before credentials", async () => {
  for (const flag of ["challengePresent", "credentialRejected", "temporarilyLocked"]) {
    const f = fixture();
    await assert.rejects(ensureAlimamaLogin(f.page, store, f.identity, {
      inspect: async () => ({ ...clean, [flag]: true }),
      challengeSettleMs: 0,
      login: async () => { assert.fail("must not read credentials"); },
    }), /人工验证/);
  }
});

test("Uncertain login is sanitized and fenced across tabs/store keys", async () => {
  const f = fixture();
  await assert.rejects(ensureAlimamaLogin(f.page, store, f.identity, {
    inspect: async () => clean,
    login: async () => { throw new Error("secret-filled-argument"); },
  }), (error: Error) => !error.message.includes("secret") && /禁止自动重试/.test(error.message));
  await assert.rejects(ensureAlimamaLogin(f.page, { ...store, storeKey: "tmall-lili" }, f.identity, {
    inspect: async () => clean,
    login: async () => { assert.fail("second attempt"); },
  }), /本轮已尝试/);
});

test("Login origin cannot pass as authenticated", async () => {
  const f = fixture("https://login.taobao.com/member/login.jhtml");
  await assert.rejects(ensureAlimamaLogin(f.page, store, async () => {}, {
    timeoutMs: 0, inspect: async () => clean,
    login: async () => ({ attempted: true, submitted: true, reason: "submitted" }),
  }), /店铺身份未确认/);
});

test("Wrong dedicated-profile identity is cleared once before DPAPI login", async () => {
  const g = fixture();
  let resets = 0;
  await ensureAlimamaLogin(g.page, store, async () => {
    if (!g.state.authenticated) throw new Error("shop_identity_mismatch");
  }, {
    timeoutMs: 1_000,
    inspect: async () => clean,
    wait: async () => {},
    mismatchSettleMs: 0,
    resetWrongSession: async () => {
      resets++;
      g.state.url = "https://login.taobao.com/member/login.jhtml";
    },
    login: async () => {
      g.state.attempts++;
      g.state.url = "https://one.alimama.com/index.html";
      g.state.authenticated = true;
      return { attempted: true, submitted: true, reason: "submitted" };
    },
  });
  assert.equal(resets, 1);
  assert.equal(g.state.attempts, 1);
});

test("Wrong identity may remain briefly after reset while the trusted login frame settles", async () => {
  const g = fixture();
  let resets = 0;
  let waits = 0;
  (g.page as unknown as { frames: () => Array<{ url: () => string }> }).frames = () => waits >= 2
    ? [{ url: () => "https://login.taobao.com/member/login.jhtml" }]
    : [];
  await ensureAlimamaLogin(g.page, store, async () => {
    if (!g.state.authenticated) throw new Error("shop_identity_mismatch");
  }, {
    timeoutMs: 1_000,
    inspect: async () => clean,
    wait: async () => {
      waits++;
      if (waits === 2) g.state.url = "https://login.taobao.com/member/login.jhtml";
    },
    mismatchSettleMs: 0,
    resetWrongSession: async () => { resets++; },
    login: async () => {
      g.state.attempts++;
      g.state.url = "https://one.alimama.com/index.html";
      g.state.authenticated = true;
      return { attempted: true, submitted: true, reason: "submitted" };
    },
  });
  assert.equal(resets, 1);
  assert.equal(g.state.attempts, 1);
});

test("DPAPI submission waits for delayed exact identity without a second login attempt", async () => {
  const g = fixture("https://login.taobao.com/member/login.jhtml");
  let identityChecks = 0;
  await ensureAlimamaLogin(g.page, store, async () => {
    identityChecks++;
    if (identityChecks < 3) throw new Error("shop_identity_mismatch");
  }, {
    timeoutMs: 1_000,
    inspect: async () => clean,
    wait: async () => {},
    resetWrongSession: async () => { assert.fail("submitted login must not reset the session"); },
    login: async () => {
      g.state.attempts++;
      g.state.url = "https://one.alimama.com/index.html";
      return { attempted: true, submitted: true, reason: "submitted" };
    },
  });
  assert.equal(g.state.attempts, 1);
  assert.equal(identityChecks, 3);
});

test("Dedicated-session reset accepts a navigation abort only on a trusted login surface", async () => {
  for (const [redirectUrl, allowed] of [
    ["https://login.taobao.com/member/login.jhtml", true],
    ["https://evil.example/phishing", false],
  ] as const) {
    const state = { url: "https://one.alimama.com/index.html", storageCleared: false, cookiesCleared: false };
    const page = {
      url: () => state.url,
      evaluate: async () => { state.storageCleared = true; },
      context: () => ({ clearCookies: async () => { state.cookiesCleared = true; } }),
      goto: async () => {
        state.url = redirectUrl;
        throw new Error("net::ERR_ABORTED");
      },
    } as unknown as Page;
    if (allowed) await resetDedicatedAlimamaSession(page);
    else await assert.rejects(resetDedicatedAlimamaSession(page), /ERR_ABORTED/);
    assert.equal(state.storageCleared, true);
    assert.equal(state.cookiesCleared, true);
  }
});

test("Wrong identity without DPAPI remains fail closed", async () => {
  const g = fixture();
  await assert.rejects(ensureAlimamaLogin(g.page, { ...store, loginMode: "manual" }, async () => {
    throw new Error("shop_identity_mismatch");
  }, {
    inspect: async () => clean,
    mismatchSettleMs: 0,
    resetWrongSession: async () => { assert.fail("manual store must not clear session"); },
  }), /无法安全切换/);
});

test("Unknown origin and missing credentials fail closed", async () => {
  const f = fixture("https://evil.example");
  await assert.rejects(ensureAlimamaLogin(f.page, store, f.identity), /来源未经许可/);
  const g = fixture();
  await assert.rejects(ensureAlimamaLogin(g.page, store, g.identity, {
    inspect: async () => clean,
    login: async () => ({ attempted: false, submitted: false, reason: "saved_credentials_missing" }),
  }), /禁止自动重试/);
});

test("停止自动登录时附带可区分命中项的脱敏取证，且不泄漏文本或 query", async () => {
  const f = fixture();
  // A real challenge and a business-page wording match must not look alike.
  const error = await ensureAlimamaLogin(f.page, store, f.identity, {
    challengeSettleMs: 0,
    inspect: async () => ({
      challengePresent: true, credentialRejected: false, temporarilyLocked: false,
      findings: [{ index: 2, safeOriginPath: "https://one.alimama.com/index.html", rules: ["challenge.body"] }],
    }),
    login: async () => { throw new Error("must not login"); },
  }).then(() => null, (reason: unknown) => reason);

  // Message text is unchanged so existing matchers keep working.
  assert.match(String((error as Error).message), /需要人工验证或凭据被拒绝/);
  assert.ok(error instanceof TmallAlimamaLoginInspectionError);
  const inspection = (error as TmallAlimamaLoginInspectionError).inspection;
  assert.equal(inspection.schema, "alimama-login-inspection-v1");
  assert.deepEqual(inspection.flags, { challengePresent: true, credentialRejected: false, temporarilyLocked: false });
  assert.deepEqual(inspection.frames, [
    { index: 2, safeOriginPath: "https://one.alimama.com/index.html", rules: ["challenge.body"] },
  ]);

  // Nothing beyond ids, indexes and origin+pathname may be carried.
  const serialized = JSON.stringify(inspection);
  for (const forbidden of ["innerText", "cookie", "csrfId", "loginPointId", "password", "value"]) {
    assert.equal(serialized.includes(forbidden), false, forbidden);
  }
});

test("安全 URL 摘要丢弃 query 与 fragment，异常输入不抛出", () => {
  // csrfId / loginPointId live in the query string; they must never survive.
  assert.equal(
    tmallSafeOriginPath("https://one.alimama.com/index.html?csrfId=abc123&loginPointId=9#!/report/download-list"),
    "https://one.alimama.com/index.html",
  );
  // A long SPA or attacker-influenced pathname must not inflate failure records.
  const long = tmallSafeOriginPath("https://one.alimama.com/" + "A".repeat(200000));
  assert.equal(long.length, 300);
  assert.equal(long.startsWith("https://one.alimama.com/AAA"), true);
  // userinfo never survives, and a query nested in the fragment is dropped too.
  assert.equal(
    tmallSafeOriginPath("https://u:p@one.alimama.com/index.html#!/report?csrfId=abc"),
    "https://one.alimama.com/index.html",
  );
  assert.equal(tmallSafeOriginPath("file:///D:/secret.json"), "(unsupported-scheme)");
  assert.equal(tmallSafeOriginPath("not-a-url"), "(unparsable)");
  assert.equal(tmallSafeOriginPath("javascript:alert(1)"), "(unsupported-scheme)");
});

test("macOS workflow vault targets the active Alimama tab in submit-only mode and confirms identity", async () => {
  const f = fixture("https://one.alimama.com/index.html");
  const calls: Array<{ key: string; targetUrl?: string; submitOnly?: boolean }> = [];
  await ensureAlimamaLogin(f.page, { storeKey: "tmall-yijiu", loginMode: "macos_workflow_vault" }, f.identity, {
    inspect: async () => clean,
    wait: async () => {},
    waitForLoginSettled: async () => "settled",
    macVaultLogin: async (key, opts) => {
      calls.push({ key, targetUrl: opts?.targetUrl, submitOnly: opts?.submitOnly });
      f.state.authenticated = true;
      return {
        ok: true,
        accountKey: key,
        label: "天猫-志高亿玖专卖店",
        status: "submitted",
        authentication: "macos_keychain_vault",
        verificationMode: "caller_verified",
        chromePort: 9402,
        chromePid: 12345,
        safeOriginPath: "https://one.alimama.com/index.html",
      };
    },
  });
  assert.deepEqual(calls, [{ key: "tmall-yijiu", targetUrl: "one.alimama.com", submitOnly: true }]);
});

const macStore = { storeKey: "tmall-yijiu", loginMode: "macos_workflow_vault" as const };

test("A store name that renders late never clears the session or logs in", async () => {
  for (const candidate of [macStore, store, { ...store, loginMode: "manual" as const }]) {
    const f = fixture();
    let checks = 0;
    await ensureAlimamaLogin(f.page, candidate, async () => {
      checks++;
      if (checks < 5) throw new Error("shop_identity_mismatch：页面未显示受控店铺");
    }, {
      inspect: async () => clean,
      wait: async () => {},
      resetWrongSession: async () => { assert.fail("must not clear a valid session"); },
      login: async () => { assert.fail("must not read credentials"); },
      macVaultLogin: async () => { assert.fail("must not read credentials"); },
    });
    assert.equal(checks, 5);
  }
});

test("A login prompt restarts the mismatch window; only a lasting mismatch clears the session", async () => {
  const f = fixture();
  (f.page as unknown as { frames: () => unknown[] }).frames = () => [];
  const started = Date.now();
  let checks = 0;
  let mismatchFrom = 0;
  let resetAt = 0;
  await ensureAlimamaLogin(f.page, macStore, async () => {
    checks++;
    if (resetAt) return;
    if (Date.now() - started >= 80 && !mismatchFrom) {
      mismatchFrom = Date.now();
      throw new Error("waiting_login");
    }
    throw new Error("shop_identity_mismatch");
  }, {
    timeoutMs: 5_000,
    mismatchSettleMs: 100,
    inspect: async () => clean,
    wait: () => new Promise((resolve) => setTimeout(resolve, 5)),
    resetWrongSession: async () => { resetAt = Date.now(); },
  });
  assert.ok(mismatchFrom && resetAt - mismatchFrom >= 100);
  assert.ok(checks > 3);
});

test("Mac login waits for a settled page and skips credentials when sign-in finished by itself", async () => {
  const f = fixture();
  let settles = 0;
  await ensureAlimamaLogin(f.page, macStore, f.identity, {
    inspect: async () => clean,
    wait: async () => {},
    waitForLoginSettled: async () => { settles++; f.state.authenticated = true; return "left_login"; },
    macVaultLogin: async () => { assert.fail("must not read credentials"); },
  });
  assert.equal(settles, 1);
});

test("A failed vault login keeps only the vault's own code", async () => {
  for (const [message, expected] of [
    ["waiting_login：未检测到表单。（needs_human:login_form_missing）", "waiting_login：阿里妈妈加密凭据登录未确认成功（needs_human:login_form_missing），禁止自动重试"],
    ["waiting_login：CDP 超时（cdp_error）", "waiting_login：阿里妈妈加密凭据登录未确认成功（cdp_error），禁止自动重试"],
    ["fill secret-value（hunter2）", "waiting_login：阿里妈妈加密凭据登录未确认成功，禁止自动重试"],
    ["waiting_login：x（Secret 123）", "waiting_login：阿里妈妈加密凭据登录未确认成功，禁止自动重试"],
  ] as const) {
    const f = fixture();
    await assert.rejects(ensureAlimamaLogin(f.page, macStore, f.identity, {
      inspect: async () => clean,
      wait: async () => {},
      waitForLoginSettled: async () => "settled",
      macVaultLogin: async () => { throw new Error(message); },
    }), (error: Error) => error.message === expected);
  }
});

test("Login page counts as settled only after its last reload", async () => {
  const started = Date.now();
  const reloadAt = 120;
  const origin = () => Date.now() - started < reloadAt ? "1" : "2";
  const main = { url: () => "https://one.alimama.com/index.html", evaluate: async () => origin() };
  const login = { url: () => "https://login.taobao.com/member/login.jhtml", evaluate: async () => origin() };
  const page = (frames: unknown[]) => ({ mainFrame: () => main, frames: () => frames }) as unknown as Page;
  assert.equal(await waitForAlimamaLoginSettled(page([main, login]), { stableMs: 150, pollMs: 10, timeoutMs: 2_000 }), "settled");
  assert.ok(Date.now() - started >= reloadAt + 150);
  assert.equal(await waitForAlimamaLoginSettled(page([main]), { stableMs: 20, pollMs: 5, timeoutMs: 60 }), "timeout");
});

test("A challenge that passes by itself neither stops the login nor lets credentials through meanwhile", async () => {
  const f = fixture();
  const challenged = { ...clean, challengePresent: true };
  let inspections = 0;
  await ensureAlimamaLogin(f.page, store, f.identity, {
    inspect: async () => ++inspections <= 3 ? challenged : clean,
    wait: async () => {},
    login: async () => {
      assert.equal(inspections, 4);
      f.state.attempts++;
      f.state.authenticated = true;
      return { attempted: true, submitted: true, reason: "submitted" };
    },
  });
  assert.equal(f.state.attempts, 1);
});

test("A lasting challenge stops without credentials or a session reset", async () => {
  const f = fixture();
  await assert.rejects(ensureAlimamaLogin(f.page, store, async () => { throw new Error("shop_identity_mismatch"); }, {
    inspect: async () => ({ ...clean, challengePresent: true }),
    challengeSettleMs: 60,
    mismatchSettleMs: 0,
    wait: () => new Promise((resolve) => setTimeout(resolve, 10)),
    login: async () => { assert.fail("must not read credentials"); },
    resetWrongSession: async () => { assert.fail("must not clear the session"); },
  }), TmallAlimamaLoginInspectionError);
});

test("Challenge-like wording on a page that proves the store identity does not stop the run", async () => {
  const f = fixture(); f.state.authenticated = true;
  await ensureAlimamaLogin(f.page, store, f.identity, {
    inspect: async () => ({ ...clean, challengePresent: true }),
    login: async () => { assert.fail("must not login"); },
  });
});

const vaultSubmitted = (key: string) => ({
  ok: true as const, accountKey: key, label: "天猫-志高亿玖专卖店", status: "submitted" as const,
  authentication: "macos_keychain_vault" as const, verificationMode: "caller_verified",
  chromePort: 9402, chromePid: 12345, safeOriginPath: "https://one.alimama.com/index.html",
});

test("Mac vault: a slider after submission is solved once and identity is confirmed without a second vault call", async () => {
  const f = fixture("https://login.taobao.com/member/login.jhtml");
  let challenge = false, vaultCalls = 0;
  const sliderCalls: Array<TmallSliderOptions | undefined> = [];
  await ensureAlimamaLogin(f.page, macStore, f.identity, {
    inspect: async () => ({ ...clean, challengePresent: challenge }),
    wait: async () => {},
    challengeSettleMs: 0,
    waitForLoginSettled: async () => "settled",
    macVaultLogin: async (key) => { vaultCalls += 1; challenge = true; return vaultSubmitted(key); },
    solveSlider: async (_page, options) => {
      sliderCalls.push(options);
      challenge = false;
      f.state.url = "https://one.alimama.com/index.html";
      f.state.authenticated = true;
      return { status: "solved", attempts: 1, detail: "ok" };
    },
  });
  assert.equal(vaultCalls, 1);
  assert.deepEqual(sliderCalls, [{ waitS: 1, maxAttempts: 2 }]);
});

test("Mac vault: a failed slider stops for a person and never submits credentials again", async () => {
  const f = fixture("https://login.taobao.com/member/login.jhtml");
  let challenge = false, vaultCalls = 0, sliderCalls = 0;
  await assert.rejects(ensureAlimamaLogin(f.page, macStore, f.identity, {
    inspect: async () => ({ ...clean, challengePresent: challenge }),
    wait: async () => {},
    challengeSettleMs: 0,
    waitForLoginSettled: async () => "settled",
    macVaultLogin: async (key) => { vaultCalls += 1; challenge = true; return vaultSubmitted(key); },
    solveSlider: async () => { sliderCalls += 1; return { status: "failed", attempts: 2, detail: "no" }; },
  }), /滑块验证且未通过/);
  assert.deepEqual([vaultCalls, sliderCalls], [1, 1]);
});

test("Mac vault: a slider already showing is solved before the single credential submission", async () => {
  const f = fixture("https://login.taobao.com/member/login.jhtml");
  let challenge = true, vaultCalls = 0, sliderCalls = 0;
  await ensureAlimamaLogin(f.page, macStore, f.identity, {
    inspect: async () => ({ ...clean, challengePresent: challenge }),
    wait: async () => {},
    challengeSettleMs: 0,
    waitForLoginSettled: async () => "settled",
    macVaultLogin: async (key) => {
      vaultCalls += 1;
      challenge = false;
      f.state.url = "https://one.alimama.com/index.html";
      f.state.authenticated = true;
      return vaultSubmitted(key);
    },
    solveSlider: async () => { sliderCalls += 1; challenge = false; return { status: "solved", attempts: 1, detail: "ok" }; },
  });
  assert.deepEqual([vaultCalls, sliderCalls], [1, 1]);
});

test("Mac vault: a second slider after submission is handled once, with at most two episodes", async () => {
  const f = fixture("https://login.taobao.com/member/login.jhtml");
  let challenge = true, vaultCalls = 0, sliderCalls = 0;
  await ensureAlimamaLogin(f.page, macStore, f.identity, {
    inspect: async () => ({ ...clean, challengePresent: challenge }),
    wait: async () => {},
    challengeSettleMs: 0,
    waitForLoginSettled: async () => "settled",
    macVaultLogin: async (key) => {
      vaultCalls += 1;
      challenge = true; // a second slider appears after submission
      return vaultSubmitted(key);
    },
    solveSlider: async () => {
      sliderCalls += 1;
      challenge = false;
      if (sliderCalls === 2) {
        f.state.url = "https://one.alimama.com/index.html";
        f.state.authenticated = true;
      }
      return { status: "solved", attempts: 1, detail: "ok" };
    },
  });
  assert.deepEqual([vaultCalls, sliderCalls], [1, 2]);
});

test("Mac vault: a slider that reports success but leaves the challenge visible is not dragged again", async () => {
  const f = fixture("https://login.taobao.com/member/login.jhtml");
  let sliderCalls = 0, vaultCalls = 0;
  await assert.rejects(ensureAlimamaLogin(f.page, macStore, f.identity, {
    inspect: async () => ({ ...clean, challengePresent: true }),
    wait: async () => {},
    challengeSettleMs: 0,
    waitForLoginSettled: async () => "settled",
    macVaultLogin: async () => { vaultCalls += 1; assert.fail("must not submit while challenge remains"); },
    solveSlider: async () => { sliderCalls += 1; return { status: "solved", attempts: 1, detail: "ok" }; },
  }), TmallAlimamaLoginInspectionError);
  assert.deepEqual([vaultCalls, sliderCalls], [0, 1]);
});

