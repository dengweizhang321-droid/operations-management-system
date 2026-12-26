import assert from "node:assert/strict";
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  assistTmallSliderAfterVaultChallenge,
  isTmallVaultChallengeError,
  runTmallVaultLoginWithSlider,
  trySolve,
  type TmallSliderOptions,
  type TmallSliderResult,
  type TmallSliderSolver,
} from "../tools/tmall-slider-assist";

async function withFakePython(body: string, run: (python: string) => Promise<void>) {
  const directory = await mkdtemp(path.join(os.tmpdir(), "tmall-slider-python-"));
  try {
    const script = path.join(directory, "fake-python.sh");
    await writeFile(script, `#!/bin/sh\n${body}\n`, "utf8");
    await chmod(script, 0o755);
    await run(script);
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
}

test("天猫滑块适配器没有调试端口时返回 not_found，不启动 Python", async () => {
  assert.deepEqual(await trySolve({ url: () => "https://loginmyseller.taobao.com/" }), {
    status: "not_found", attempts: 0, detail: "",
  });
});

test("天猫滑块适配器只解析最新 Python runner 的短 JSON，异常时失败关闭", async () => {
  await withFakePython(`printf '%s' '{"ok":true,"result":{"status":"solved","attempts":1,"detail":"ok"}}'`, async (python) => {
    assert.deepEqual(await trySolve({ url: () => "https://loginmyseller.taobao.com/" }, { debugPort: 9402, python }), {
      status: "solved", attempts: 1, detail: "ok",
    });
  });
  await withFakePython(`printf '%s' '{"ok":false,"error":"ImportError"}'`, async (python) => {
    const result = await trySolve({ url: () => "https://loginmyseller.taobao.com/" }, { debugPort: 9402, python });
    assert.equal(result.status, "failed");
    assert.match(result.detail, /处理异常/);
  });
  await withFakePython("printf '%s' 'not-json'", async (python) => {
    const result = await trySolve({ url: () => "https://loginmyseller.taobao.com/" }, { debugPort: 9402, python });
    assert.equal(result.status, "failed");
    assert.match(result.detail, /处理异常/);
  });
});

test("只有保管工具明确报 challenge_present 才尝试滑块，其他错误原样保留", async () => {
  assert.equal(isTmallVaultChallengeError(new Error("waiting_login：x（needs_human:challenge_present）")), true);
  assert.equal(isTmallVaultChallengeError(new Error("waiting_login：x（needs_human:credential_rejected）")), false);
  assert.equal(isTmallVaultChallengeError("challenge_present"), false);

  const calls: Array<TmallSliderOptions | undefined> = [];
  const solver: TmallSliderSolver = async (_page, options) => {
    calls.push(options);
    return { status: "solved", attempts: 1, detail: "ok" };
  };
  const page = { url: () => "https://loginmyseller.taobao.com/" };
  assert.deepEqual(await assistTmallSliderAfterVaultChallenge(page, new Error("waiting_login：x（needs_human:credential_rejected）"), { solve: solver, debugPort: 9402 }), { status: "not_applicable" });
  assert.equal(calls.length, 0);
  assert.deepEqual(await assistTmallSliderAfterVaultChallenge(page, new Error("waiting_login：x（needs_human:challenge_present）"), { solve: solver, debugPort: 9402 }), {
    status: "solved", slider: { status: "solved", attempts: 1, detail: "ok" },
  });
  assert.deepEqual(calls, [{ waitS: 2, maxAttempts: 2, debugPort: 9402 }]);
});

test("保管工具登录：提交后滑块通过不再调用保管工具，避免二次提交密码", async () => {
  const page = { url: () => "https://loginmyseller.taobao.com/" };
  const vaultOk = {
    ok: true as const, accountKey: "tmall-yijiu", label: "天猫-志高亿玖专卖店", status: "authenticated" as const,
    authentication: "macos_keychain_vault" as const, verificationMode: "explicit_selector_or_url", chromePort: 9402, chromePid: 1,
    safeOriginPath: "https://myseller.taobao.com/home.htm",
  };
  const challenge = new Error("waiting_login：检测到验证码、滑块或安全验证（needs_human:challenge_present）");
  const sequence = (results: TmallSliderResult[]) => {
    const calls: Array<TmallSliderOptions | undefined> = [];
    const solve: TmallSliderSolver = async (_page, options) => {
      calls.push(options);
      return results.shift() ?? { status: "not_found", attempts: 0, detail: "" };
    };
    return { calls, solve };
  };

  let signs = 0;
  const ok = sequence([{ status: "solved", attempts: 1, detail: "must not be called" }]);
  const okAttempt = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false }, signIn: async () => { signs += 1; return vaultOk; }, solveSlider: ok.solve, debugPort: 9402,
  });
  assert.equal(okAttempt.status, "vault_ok");
  assert.equal(signs, 1);
  assert.deepEqual(ok.calls, []);

  signs = 0;
  const postSolved = sequence([{ status: "solved", attempts: 1, detail: "ok" }]);
  const solvedAttempt = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false }, signIn: async () => { signs += 1; throw challenge; }, solveSlider: postSolved.solve, debugPort: 9402,
  });
  assert.equal(solvedAttempt.status, "slider_solved");
  assert.equal(signs, 1);
  assert.deepEqual(postSolved.calls, [{ waitS: 2, maxAttempts: 2, debugPort: 9402 }]);

  signs = 0;
  const postFailed = sequence([{ status: "failed", attempts: 2, detail: "no" }]);
  const failedAttempt = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false }, signIn: async () => { signs += 1; throw challenge; }, solveSlider: postFailed.solve, debugPort: 9402,
  });
  assert.equal(failedAttempt.status, "slider_failed");
  assert.equal(signs, 1);

  signs = 0;
  const otherChallenge = sequence([{ status: "not_found", attempts: 0, detail: "" }]);
  const other = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false }, signIn: async () => { signs += 1; throw challenge; }, solveSlider: otherChallenge.solve, debugPort: 9402,
  });
  assert.equal(other.status, "vault_failed");
  assert.equal(signs, 1);
  if (other.status === "vault_failed") assert.equal(other.error, challenge);

  signs = 0;
  const nonChallenge = sequence([{ status: "solved", attempts: 1, detail: "must not be called" }]);
  const rejected = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false },
    signIn: async () => { signs += 1; throw new Error("waiting_login：x（needs_human:credential_rejected）"); },
    solveSlider: nonChallenge.solve,
    debugPort: 9402,
  });
  assert.equal(rejected.status, "vault_failed");
  assert.equal(signs, 1);
  assert.deepEqual(nonChallenge.calls, []);
});
