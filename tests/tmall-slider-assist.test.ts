import assert from "node:assert/strict";
import test from "node:test";

import type { Frame } from "playwright-core";

import {
  assistTmallSliderAfterVaultChallenge,
  buildTrack,
  isTmallVaultChallengeError,
  runTmallVaultLoginWithSlider,
  tmallSliderErrorCode,
  tmallSliderOutcomeText,
  trySolve,
  type TmallSliderOptions,
  type TmallSliderPage,
  type TmallSliderResult,
  type TmallSliderRng,
  type TmallSliderSolver,
} from "../tools/tmall-slider-assist";

type Widget = {
  x: number; y: number; w: number; h: number; track_w: number;
  wx: number; wy: number; ww: number; wh: number;
  visible: boolean; text: string; cls: string;
};

type FakeMouse = {
  moves: Array<{ x: number; y: number }>;
  clicks: Array<{ x: number; y: number }>;
  downCount: number;
  upCount: number;
  isDown: boolean;
  move(x: number, y: number): Promise<void>;
  down(): Promise<void>;
  up(): Promise<void>;
  click(x: number, y: number): Promise<void>;
};

type World = {
  widget: Widget | null;
  bodyText: string;
  url: string;
  frames: Frame[];
  mouse: FakeMouse;
  page: TmallSliderPage;
  lastMove: { x: number; y: number } | null;
  onUp?: (world: World) => void;
  onClick?: (world: World) => void;
};

function defaultWidget(): Widget {
  return {
    x: 10, y: 20, w: 40, h: 30, track_w: 300,
    wx: 5, wy: 6, ww: 300, wh: 40,
    visible: true, text: "请按住滑块，拖动到最右边", cls: "",
  };
}

function makeWorld(options: {
  widget?: Widget | null;
  iframe?: boolean;
  box?: { x: number; y: number; width: number; height: number } | null;
  onUp?: (world: World) => void;
  onClick?: (world: World) => void;
} = {}): World {
  const world = {
    widget: options.widget === undefined ? defaultWidget() : options.widget,
    bodyText: "请按住滑块，拖动到最右边",
    url: "https://loginmyseller.taobao.com/",
    frames: [],
    lastMove: null,
    onUp: options.onUp,
    onClick: options.onClick,
  } as unknown as World;
  const mouse: FakeMouse = {
    moves: [], clicks: [], downCount: 0, upCount: 0, isDown: false,
    async move(x, y) { this.moves.push({ x, y }); world.lastMove = { x, y }; },
    async down() { this.isDown = true; this.downCount += 1; },
    async up() { this.isDown = false; this.upCount += 1; world.onUp?.(world); },
    async click(x, y) { this.clicks.push({ x, y }); world.onClick?.(world); },
  };
  world.mouse = mouse;
  const frame = {
    evaluate: async (source: string) => {
      if (typeof source === "string" && source.includes("querySelector('#nc_1_n1z')")) {
        return world.widget ? { ...world.widget } : null;
      }
      if (typeof source === "string" && source.includes("innerText")) return world.bodyText;
      return null;
    },
    parentFrame: () => options.iframe ? ({} as Frame) : null,
    frameElement: async () => ({ boundingBox: async () => options.box ?? null }),
    isDetached: () => false,
    url: () => world.url,
  } as unknown as Frame;
  world.frames = [frame];
  world.page = { frames: () => world.frames, mouse, url: () => world.url } as unknown as TmallSliderPage;
  return world;
}

function fakeClock() {
  let time = 0;
  return {
    now: () => time,
    sleep: async (milliseconds: number) => { time += milliseconds; },
    advance: (milliseconds: number) => { time += milliseconds; },
  };
}

function seededRng(seed = 1): TmallSliderRng {
  let state = seed >>> 0;
  const next = () => {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return state / 0x1_0000_0000;
  };
  return {
    random: next,
    uniform: (min, max) => min + (max - min) * next(),
    randint: (min, max) => Math.floor(next() * (max - min + 1)) + min,
  };
}

function solveOnRelease(world: World) {
  world.bodyText = "验证通过";
  if (world.widget) world.widget.cls = "nc_iconfont btn_ok";
}

test("滑块轨迹是平滑、有界、带停顿的正向拖动，距离无效时为空", () => {
  assert.deepEqual(buildTrack(0), []);
  assert.deepEqual(buildTrack(-10), []);
  const fixed: TmallSliderRng = {
    random: () => 0.9,
    uniform: (min, max) => (min + max) / 2,
    randint: (min, max) => Math.floor((min + max) / 2),
  };
  const track = buildTrack(260, fixed);
  assert.ok(track.length >= 6);
  let previous = 0;
  for (const [dx, , delay] of track) {
    assert.ok(dx >= previous);
    previous = dx;
    assert.ok(delay > 0);
  }
  assert.equal(track.at(-1)![0], 260);
  const seeded = buildTrack(260, seededRng(42));
  const last = seeded.at(-1)!;
  assert.ok(last[0] >= 260 && last[0] <= 260 * 1.12 + 1e-9);
  assert.ok(seeded.every(([, dy]) => Number.isFinite(dy)));
});

test("滑块结果只按成功/失败文案和类名判定，失败优先", () => {
  assert.equal(tmallSliderOutcomeText("验证通过"), "solved");
  assert.equal(tmallSliderOutcomeText("验证成功"), "solved");
  assert.equal(tmallSliderOutcomeText("", "nc_iconfont btn_ok"), "solved");
  assert.equal(tmallSliderOutcomeText("验证失败，点击框体重试"), "failed");
  assert.equal(tmallSliderOutcomeText("Something's Wrong"), "failed");
  assert.equal(tmallSliderOutcomeText("验证失败", "btn_ok"), "failed");
  assert.equal(tmallSliderOutcomeText("加载中..."), "pending");
});

test("滑块失败码只提取短标签并去重追加到 detail", async () => {
  assert.equal(tmallSliderErrorCode("验证失败，点击框体重试(error:abc_123)"), "abc_123");
  assert.equal(tmallSliderErrorCode("验证失败（error：X-1）"), "X-1");
  assert.equal(tmallSliderErrorCode("验证失败"), "");
  const world = makeWorld({
    onUp: (target) => {
      target.bodyText = "验证失败，点击框体重试(error:rate_limited)";
      if (target.widget) target.widget.cls = "";
    },
    onClick: (target) => {
      target.bodyText = "";
      if (target.widget) target.widget.cls = "";
    },
  });
  const clock = fakeClock();
  const result = await trySolve(world.page, { waitS: 0, maxAttempts: 2, rng: seededRng(23), now: clock.now, sleep: clock.sleep });
  assert.equal(result.status, "failed");
  assert.equal(result.detail, "天猫向右滑动验证未通过 (error:rate_limited)");
});

test("没有滑块时返回 not_found，等待窗口内出现则继续处理", async () => {
  const none = makeWorld({ widget: null });
  const clock = fakeClock();
  assert.deepEqual(await trySolve(none.page, { waitS: 0, maxAttempts: 2, rng: seededRng(1), now: clock.now, sleep: clock.sleep }), {
    status: "not_found", attempts: 0, detail: "",
  });
  assert.equal(none.mouse.downCount, 0);

  const late = makeWorld({ widget: null, onUp: solveOnRelease });
  let sleeps = 0;
  const lateClock = fakeClock();
  const result = await trySolve(late.page, {
    waitS: 1, maxAttempts: 2, rng: seededRng(2), now: lateClock.now,
    sleep: async (milliseconds) => {
      lateClock.advance(milliseconds);
      sleeps += 1;
      if (sleeps === 1) late.widget = defaultWidget();
    },
  });
  assert.equal(result.status, "solved");
  assert.equal(result.attempts, 1);
});

test("一次拖动通过：使用真实鼠标按下/移动/松开，并等到成功文案", async () => {
  const world = makeWorld({ onUp: solveOnRelease });
  const clock = fakeClock();
  const result = await trySolve(world.page, { waitS: 0, maxAttempts: 2, rng: seededRng(7), now: clock.now, sleep: clock.sleep });
  assert.deepEqual(result, { status: "solved", attempts: 1, detail: "天猫向右滑动验证已通过" });
  assert.equal(world.mouse.downCount, 1);
  assert.equal(world.mouse.upCount, 1);
  assert.equal(world.mouse.isDown, false);
  assert.ok(world.mouse.moves.length > 10);
  const final = world.mouse.moves.at(-1)!;
  assert.ok(final.x >= 30 + 260 - 1e-6);
  assert.ok(final.x <= 30 + 260 * 1.12 + 1e-6);
  assert.equal(JSON.stringify(result).includes("验证通过"), false);
});

test("iframe 里的滑块会把 frame 坐标换算成主页面鼠标坐标", async () => {
  const world = makeWorld({
    iframe: true,
    box: { x: 100, y: 50, width: 300, height: 40 },
    onUp: solveOnRelease,
  });
  const clock = fakeClock();
  const result = await trySolve(world.page, { waitS: 0, maxAttempts: 2, rng: seededRng(11), now: clock.now, sleep: clock.sleep });
  assert.equal(result.status, "solved");
  assert.ok(world.mouse.moves.some((move) => Math.abs(move.x - 130) < 1e-6 && Math.abs(move.y - 85) < 1e-6));
  const final = world.mouse.moves.at(-1)!;
  assert.ok(final.x >= 130 + 260 - 1e-6);
});

test("失败后点击框体重试，最多两次；两次都失败则转人工", async () => {
  const retryWorld = makeWorld({
    onUp: (world) => {
      if (world.mouse.upCount === 1) {
        world.bodyText = "验证失败，点击框体重试";
        if (world.widget) world.widget.cls = "";
      } else solveOnRelease(world);
    },
    onClick: (world) => {
      world.bodyText = "";
      if (world.widget) world.widget.cls = "";
    },
  });
  const clock = fakeClock();
  const retried = await trySolve(retryWorld.page, { waitS: 0, maxAttempts: 2, rng: seededRng(13), now: clock.now, sleep: clock.sleep });
  assert.equal(retried.status, "solved");
  assert.equal(retried.attempts, 2);
  assert.deepEqual(retryWorld.mouse.clicks, [{ x: 155, y: 26 }]);
  assert.equal(retryWorld.mouse.downCount, 2);
  assert.equal(retryWorld.mouse.upCount, 2);

  const failedWorld = makeWorld({
    onUp: (world) => {
      world.bodyText = "验证失败，点击框体重试";
      if (world.widget) world.widget.cls = "";
    },
    onClick: (world) => {
      world.bodyText = "";
      if (world.widget) world.widget.cls = "";
    },
  });
  const failedClock = fakeClock();
  const failed = await trySolve(failedWorld.page, { waitS: 0, maxAttempts: 2, rng: seededRng(17), now: failedClock.now, sleep: failedClock.sleep });
  assert.equal(failed.status, "failed");
  assert.equal(failed.attempts, 2);
  assert.equal(failedWorld.mouse.clicks.length, 1);
  assert.equal(failedWorld.mouse.isDown, false);
});

test("松手后一直等不到判定时按超时失败处理，不把控件消失当成功", async () => {
  const world = makeWorld({ onUp: (target) => { target.bodyText = "加载中..."; } });
  const clock = fakeClock();
  const result = await trySolve(world.page, { waitS: 0, maxAttempts: 2, rng: seededRng(19), now: clock.now, sleep: clock.sleep });
  assert.equal(result.status, "failed");
  assert.equal(result.attempts, 1);
  assert.equal(world.mouse.isDown, false);
  assert.ok(clock.now() >= 9_000);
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
  const page = {} as TmallSliderPage;
  assert.deepEqual(await assistTmallSliderAfterVaultChallenge(page, new Error("waiting_login：x（needs_human:credential_rejected）"), { solve: solver }), { status: "not_applicable" });
  assert.equal(calls.length, 0);
  assert.deepEqual(await assistTmallSliderAfterVaultChallenge(page, new Error("waiting_login：x（needs_human:challenge_present）"), { solve: solver }), {
    status: "solved", slider: { status: "solved", attempts: 1, detail: "ok" },
  });
  assert.deepEqual(calls, [{ waitS: 2, maxAttempts: 2 }]);
});

test("保管工具登录：提交后滑块通过不再调用保管工具，避免二次提交密码", async () => {
  const page = {} as TmallSliderPage;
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
  // Even a solver that would report success must not be called before the vault reports a challenge.
  const ok = sequence([{ status: "solved", attempts: 1, detail: "must not be called" }]);
  const okAttempt = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false }, signIn: async () => { signs += 1; return vaultOk; }, solveSlider: ok.solve,
  });
  assert.equal(okAttempt.status, "vault_ok");
  assert.equal(signs, 1);
  assert.deepEqual(ok.calls, []);

  signs = 0;
  const postSolved = sequence([{ status: "solved", attempts: 1, detail: "ok" }]);
  const solvedAttempt = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false }, signIn: async () => { signs += 1; throw challenge; }, solveSlider: postSolved.solve,
  });
  assert.equal(solvedAttempt.status, "slider_solved");
  assert.equal(signs, 1);
  assert.deepEqual(postSolved.calls, [{ waitS: 2, maxAttempts: 2 }]);

  signs = 0;
  const postFailed = sequence([{ status: "failed", attempts: 2, detail: "no" }]);
  const failedAttempt = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false }, signIn: async () => { signs += 1; throw challenge; }, solveSlider: postFailed.solve,
  });
  assert.equal(failedAttempt.status, "slider_failed");
  assert.equal(signs, 1);
  assert.deepEqual(postFailed.calls, [{ waitS: 2, maxAttempts: 2 }]);

  signs = 0;
  const otherChallenge = sequence([{ status: "not_found", attempts: 0, detail: "" }]);
  const other = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false }, signIn: async () => { signs += 1; throw challenge; }, solveSlider: otherChallenge.solve,
  });
  assert.equal(other.status, "vault_failed");
  assert.equal(signs, 1);
  if (other.status === "vault_failed") assert.equal(other.error, challenge);
  assert.deepEqual(otherChallenge.calls, [{ waitS: 2, maxAttempts: 2 }]);

  signs = 0;
  const nonChallenge = sequence([{ status: "solved", attempts: 1, detail: "must not be called" }]);
  const rejected = await runTmallVaultLoginWithSlider(page, "tmall-yijiu", {
    vaultOptions: { launchIfNeeded: false },
    signIn: async () => { signs += 1; throw new Error("waiting_login：x（needs_human:credential_rejected）"); },
    solveSlider: nonChallenge.solve,
  });
  assert.equal(rejected.status, "vault_failed");
  assert.equal(signs, 1);
  assert.deepEqual(nonChallenge.calls, []);
});
