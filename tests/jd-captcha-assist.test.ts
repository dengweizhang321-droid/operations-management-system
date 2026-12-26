import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import type { Frame, Page } from "playwright-core";

import { hasJdCaptcha, solveJdLoginCaptcha } from "../tools/jd-captcha-assist";
import type { JdCaptchaRng, JdVisionRequest, JdVisionResult } from "../tools/jd-captcha-vision";
import { findJdIcon, trySolveJdIcon } from "../tools/jd-icon-assist";
import { ensureJdStoreAuthenticatedSession, JdLoginGateError } from "../tools/jd-saved-login";
import { buildJdSliderTrack, findJdSlider, jdSliderCssDelta, trySolveJdSlider } from "../tools/jd-slider-assist";

type Box = { x: number; y: number; w: number; h: number };
type SliderState = {
  mainSrc: string; slotSrc: string;
  mainBox: Box; slotBox: Box; handleBox: Box;
  mainNw: number; mainNh: number; slotNw: number; slotNh: number;
};
type IconState = {
  imgSrc: string; tipSrc: string;
  imgBox: Box; overlayBox: Box; tipBox: Box;
  imgNw: number; imgNh: number; tipNw: number; tipNh: number;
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
  url: string;
  bodyText: string;
  challenge: boolean;
  password: boolean;
  slider: SliderState | null;
  icon: IconState | null;
  iframeBox: Box | null;
  mouse: FakeMouse;
  frames: Frame[];
  page: Page;
  lastMove: { x: number; y: number } | null;
  onUp?: (world: World) => void;
  onClick?: (world: World) => void;
  onRefresh?: (world: World) => void;
};

function defaultSlider(): SliderState {
  return {
    mainSrc: `data:image/jpeg;base64,${Buffer.from("main-image").toString("base64")}`,
    slotSrc: `data:image/png;base64,${Buffer.from("slot-image").toString("base64")}`,
    mainBox: { x: 0, y: 0, w: 290, h: 170 }, slotBox: { x: 0, y: 0, w: 65, h: 170 }, handleBox: { x: 0, y: 0, w: 48, h: 48 },
    mainNw: 275, mainNh: 170, slotNw: 65, slotNh: 170,
  };
}

function defaultIcon(): IconState {
  return {
    imgSrc: `data:image/jpeg;base64,${Buffer.from("main-image").toString("base64")}`,
    tipSrc: `data:image/png;base64,${Buffer.from("tip-image").toString("base64")}`,
    imgBox: { x: 10, y: 20, w: 290, h: 170 }, overlayBox: { x: 10, y: 20, w: 290, h: 170 }, tipBox: { x: 10, y: 200, w: 108, h: 36 },
    imgNw: 275, imgNh: 170, tipNw: 108, tipNh: 36,
  };
}

function makeWorld(options: {
  slider?: SliderState | null;
  icon?: IconState | null;
  challenge?: boolean;
  bodyText?: string;
  url?: string;
  iframeBox?: Box | null;
  onUp?: (world: World) => void;
  onClick?: (world: World) => void;
  onRefresh?: (world: World) => void;
} = {}): World {
  const world = {
    url: options.url ?? "https://passport.jd.com/new/login.aspx",
    bodyText: options.bodyText ?? "账号 密码 登录",
    challenge: options.challenge ?? false,
    password: true,
    slider: options.slider === undefined ? null : options.slider,
    icon: options.icon === undefined ? null : options.icon,
    iframeBox: options.iframeBox ?? null,
    lastMove: null,
    onUp: options.onUp,
    onClick: options.onClick,
    onRefresh: options.onRefresh,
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
    evaluate: async (source: unknown) => {
      if (typeof source === "function") {
        return { challengePresent: world.challenge, credentialRejected: false, temporarilyLocked: false };
      }
      if (typeof source === "string") {
        if (source.includes("#main_img")) {
          if (!world.slider) return null;
          const s = world.slider;
          return {
            main: { src: s.mainSrc, nw: s.mainNw, nh: s.mainNh, box: s.mainBox },
            slot: { src: s.slotSrc, nw: s.slotNw, nh: s.slotNh, box: s.slotBox },
            handle: { box: s.handleBox },
          };
        }
        if (source.includes("#cpc_img")) {
          if (!world.icon) return null;
          const i = world.icon;
          return {
            img: { src: i.imgSrc, nw: i.imgNw, nh: i.imgNh, box: i.imgBox },
            overlay: { box: i.overlayBox },
            tip: { src: i.tipSrc, nw: i.tipNw, nh: i.tipNh, box: i.tipBox },
          };
        }
        if (source.includes("innerText")) return world.bodyText;
        if (source.includes("jcap_refresh")) { world.onRefresh?.(world); return undefined; }
      }
      return null;
    },
    parentFrame: () => world.iframeBox ? ({} as Frame) : null,
    frameElement: async () => ({ boundingBox: async () => world.iframeBox }),
    url: () => world.url,
    locator: (selector: string) => {
      if (selector === "body") return { innerText: async () => world.bodyText };
      if (selector.includes("password")) return { count: async () => world.password ? 1 : 0 };
      return { innerText: async () => "", count: async () => 0 };
    },
  } as unknown as Frame;
  world.frames = [frame];
  world.page = {
    frames: () => world.frames,
    mouse,
    url: () => world.url,
    request: { get: async () => { throw new Error("unexpected_http_image"); } },
    waitForTimeout: async () => undefined,
  } as unknown as Page;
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

function seededRng(seed = 1): JdCaptchaRng {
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

test("京东拼图轨迹单调到精确终点，距离无效时为空", () => {
  assert.deepEqual(buildJdSliderTrack(0), []);
  assert.deepEqual(buildJdSliderTrack(-1), []);
  const track = buildJdSliderTrack(158.18, seededRng(7));
  assert.ok(track.length >= 45 && track.length <= 90);
  let previous = 0;
  for (const [dx, , delay] of track) {
    assert.ok(dx >= previous);
    previous = dx;
    assert.ok(delay > 0);
  }
  assert.equal(track.at(-1)![0], 158.18);
});

test("京东拼图按背景图缩放和当前 slot 位置换算位移", async () => {
  const world = makeWorld({ slider: defaultSlider() });
  const found = await findJdSlider(world.page);
  assert.ok(found);
  assert.ok(Math.abs(jdSliderCssDelta(found.state, 150) - 150 * (290 / 275)) < 1e-9);
  found.state.slot.box.x = 40;
  assert.ok(Math.abs(jdSliderCssDelta(found.state, 150) - (150 * (290 / 275) - 40)) < 1e-9);
});

test("京东拼图一次拖动通过，识别只收到图片字节", async () => {
  const world = makeWorld({ slider: defaultSlider(), onUp: (target) => { target.bodyText = "验证成功"; } });
  const clock = fakeClock();
  const requests: JdVisionRequest[] = [];
  const result = await trySolveJdSlider(world.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(3), now: clock.now, sleep: clock.sleep,
    vision: async (request) => { requests.push(request); return { x0: 150, y0: 0 }; },
  });
  assert.equal(result.status, "solved");
  assert.equal(result.attempts, 1);
  assert.equal(world.mouse.downCount, 1);
  assert.equal(world.mouse.upCount, 1);
  assert.equal(world.mouse.isDown, false);
  assert.equal(requests.length, 1);
  assert.equal(requests[0]!.action, "slide_match");
  if (requests[0]!.action === "slide_match") {
    assert.equal(requests[0]!.slot_png_base64, Buffer.from("slot-image").toString("base64"));
    assert.equal(requests[0]!.bg_png_base64, Buffer.from("main-image").toString("base64"));
    assert.equal(requests[0]!.slot_width, 65);
    assert.equal(requests[0]!.slot_height, 170);
  }
  const final = world.mouse.moves.at(-1)!;
  assert.ok(final.x > 170 && final.x < 190);
});

test("京东拼图识别不可信或 y 对不上时不拖动", async () => {
  const noConfidence = makeWorld({ slider: defaultSlider() });
  const clock = fakeClock();
  const failed = await trySolveJdSlider(noConfidence.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(4), now: clock.now, sleep: clock.sleep, vision: async () => null,
  });
  assert.equal(failed.status, "failed");
  assert.match(failed.detail, /缺口识别不可信/);
  assert.equal(noConfidence.mouse.downCount, 0);

  const wrongY = makeWorld({ slider: defaultSlider() });
  const failedY = await trySolveJdSlider(wrongY.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(5), now: clock.now, sleep: clock.sleep, vision: async () => ({ x0: 150, y0: 5 }),
  });
  assert.equal(failedY.status, "failed");
  assert.match(failedY.detail, /y 对不上/);
  assert.equal(wrongY.mouse.downCount, 0);
});

test("京东拼图失败后等刷新再拖第二次，两次都失败则转人工", async () => {
  const retryWorld = makeWorld({
    slider: defaultSlider(),
    onUp: (world) => {
      world.bodyText = world.mouse.upCount === 1 ? "没有对齐，请再来一次" : "验证成功";
    },
    onRefresh: (world) => {
      world.bodyText = "";
      if (world.slider) world.slider.mainSrc = "data:image/jpeg;base64,REFRESHED";
    },
  });
  const clock = fakeClock();
  const retried = await trySolveJdSlider(retryWorld.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(6), now: clock.now, sleep: clock.sleep, vision: async () => ({ x0: 150, y0: 0 }),
  });
  assert.equal(retried.status, "solved");
  assert.equal(retried.attempts, 2);
  assert.equal(retryWorld.mouse.downCount, 2);
  assert.equal(retryWorld.mouse.upCount, 2);

  let refreshes = 0;
  const failedWorld = makeWorld({
    slider: defaultSlider(),
    onUp: (world) => { world.bodyText = "没有对齐，请再来一次"; },
    onRefresh: (world) => {
      refreshes += 1;
      world.bodyText = "";
      if (world.slider) world.slider.mainSrc = `data:image/jpeg;base64,REFRESHED${refreshes}`;
    },
  });
  const failedClock = fakeClock();
  const failed = await trySolveJdSlider(failedWorld.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(8), now: failedClock.now, sleep: failedClock.sleep, vision: async () => ({ x0: 150, y0: 0 }),
  });
  assert.equal(failed.status, "failed");
  assert.equal(failed.attempts, 2);
  assert.equal(failedWorld.mouse.isDown, false);
});

test("京东拼图没有该组件时返回 not_found", async () => {
  const world = makeWorld();
  const clock = fakeClock();
  assert.equal(await findJdSlider(world.page), null);
  assert.deepEqual(await trySolveJdSlider(world.page, { waitS: 0, maxAttempts: 2, rng: seededRng(9), now: clock.now, sleep: clock.sleep, vision: async () => ({ x0: 1, y0: 0 }) }), {
    status: "not_found", attempts: 0, detail: "",
  });
});

test("京东图标点选按原图坐标缩放后点击一次", async () => {
  const world = makeWorld({
    icon: defaultIcon(),
    bodyText: "请点击上图中的：",
    onClick: (target) => { target.bodyText = "验证成功"; target.icon = null; },
  });
  const clock = fakeClock();
  const requests: JdVisionRequest[] = [];
  const result = await trySolveJdIcon(world.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(10), now: clock.now, sleep: clock.sleep,
    vision: async (request) => {
      requests.push(request);
      return { x: 192.5, y: 12, score: 0.9769, rank_score: 0.8834, hist: 0.7872, scale: 1.4 };
    },
  });
  assert.equal(result.status, "solved");
  assert.equal(result.attempts, 1);
  assert.equal(world.mouse.clicks.length, 1);
  assert.equal(requests.length, 1);
  assert.equal(requests[0]!.action, "icon_locate");
  if (requests[0]!.action === "icon_locate") {
    assert.equal(requests[0]!.main_png_base64, Buffer.from("main-image").toString("base64"));
    assert.equal(requests[0]!.tip_png_base64, Buffer.from("tip-image").toString("base64"));
  }
  const click = world.mouse.clicks[0]!;
  assert.ok(Math.abs(click.x - (10 + 192.5 * (290 / 275))) < 1e-6);
  assert.ok(Math.abs(click.y - (20 + 12 * (290 / 275))) < 1e-6);
});

test("京东图标定位失败时不点击，没有该组件时返回 not_found", async () => {
  const world = makeWorld({ icon: defaultIcon(), bodyText: "请点击上图中的：" });
  const clock = fakeClock();
  const failed = await trySolveJdIcon(world.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(11), now: clock.now, sleep: clock.sleep, vision: async () => null,
  });
  assert.equal(failed.status, "failed");
  assert.match(failed.detail, /定位失败，未点击/);
  assert.equal(world.mouse.clicks.length, 0);

  const empty = makeWorld();
  assert.equal(await findJdIcon(empty.page), null);
  assert.equal((await trySolveJdIcon(empty.page, { waitS: 0, maxAttempts: 2, rng: seededRng(12), now: clock.now, sleep: clock.sleep, vision: async () => null })).status, "not_found");
});

test("京东图标失败后刷新再点第二次，两次都失败则转人工", async () => {
  const retryWorld = makeWorld({
    icon: defaultIcon(),
    bodyText: "请点击上图中的：",
    onClick: (world) => {
      if (world.mouse.clicks.length === 1) world.bodyText = "验证失败";
      else { world.bodyText = "验证成功"; world.icon = null; }
    },
    onRefresh: (world) => {
      world.bodyText = "请点击上图中的：";
      if (world.icon) world.icon.imgSrc = "data:image/jpeg;base64,REFRESHED";
    },
  });
  const clock = fakeClock();
  const retried = await trySolveJdIcon(retryWorld.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(13), now: clock.now, sleep: clock.sleep,
    vision: async () => ({ x: 192.5, y: 12, score: 0.97, rank_score: 0.88, hist: 0.78, scale: 1.4 }),
  });
  assert.equal(retried.status, "solved");
  assert.equal(retried.attempts, 2);
  assert.equal(retryWorld.mouse.clicks.length, 2);

  let refreshes = 0;
  const failedWorld = makeWorld({
    icon: defaultIcon(),
    bodyText: "请点击上图中的：",
    onClick: (world) => { world.bodyText = "验证失败"; },
    onRefresh: (world) => {
      refreshes += 1;
      world.bodyText = "请点击上图中的：";
      if (world.icon) world.icon.imgSrc = `data:image/jpeg;base64,REFRESHED${refreshes}`;
    },
  });
  const failedClock = fakeClock();
  const failed = await trySolveJdIcon(failedWorld.page, {
    waitS: 0, maxAttempts: 2, rng: seededRng(14), now: failedClock.now, sleep: failedClock.sleep,
    vision: async () => ({ x: 192.5, y: 12, score: 0.97, rank_score: 0.88, hist: 0.78, scale: 1.4 }),
  });
  assert.equal(failed.status, "failed");
  assert.equal(failed.attempts, 2);
  assert.equal(failedWorld.mouse.clicks.length, 2);
});

test("京东登录先拼图后图标，拼图通过后接着处理图标题", async () => {
  const world = makeWorld({
    slider: defaultSlider(),
    bodyText: "拖动箭头填充拼图",
    onUp: (target) => {
      target.bodyText = "验证成功";
      target.slider = null;
      target.icon = defaultIcon();
      target.bodyText = "请点击上图中的：";
    },
    onClick: (target) => { target.bodyText = "验证成功"; target.icon = null; },
  });
  const clock = fakeClock();
  const actions: string[] = [];
  const result = await solveJdLoginCaptcha(world.page, {
    now: clock.now, sleep: clock.sleep, rng: seededRng(15), waitS: 0, iconWaitS: 0,
    vision: async (request): Promise<JdVisionResult> => {
      actions.push(request.action);
      return request.action === "slide_match"
        ? { x0: 150, y0: 0 }
        : { x: 192.5, y: 12, score: 0.97, rank_score: 0.88, hist: 0.78, scale: 1.4 };
    },
  });
  assert.equal(result.status, "solved");
  assert.equal(result.slider.status, "solved");
  assert.equal(result.icon.status, "solved");
  assert.deepEqual(actions, ["slide_match", "icon_locate"]);
});

test("只有京东 jcap 拼图或图标 DOM 存在时才视为可处理验证", async () => {
  assert.equal(await hasJdCaptcha(makeWorld().page), false);
  assert.equal(await hasJdCaptcha(makeWorld({ slider: defaultSlider() }).page), true);
  assert.equal(await hasJdCaptcha(makeWorld({ icon: defaultIcon(), bodyText: "请点击上图中的：" }).page), true);
});

test("京东登录门禁：保管工具报 challenge 后滑块通过并确认业务页，不二次调用保管工具", async () => {
  const world = makeWorld({ slider: defaultSlider() });
  let vaultCalls = 0, solverCalls = 0;
  const result = await ensureJdStoreAuthenticatedSession(world.page, {
    storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", loginMode: "macos_workflow_vault",
  }, 1_000, {
    loginPageReady: async () => ({ ready: true } as never),
    vaultLogin: async () => {
      vaultCalls += 1;
      world.challenge = true;
      throw new Error("waiting_login：检测到验证码、滑块或安全验证（needs_human:challenge_present）");
    },
    solveCaptcha: async () => {
      solverCalls += 1;
      world.challenge = false;
      world.slider = null;
      world.password = false;
      world.url = "https://jdsz.jd.com/product";
      world.bodyText = "商品明细";
      return { status: "solved", slider: { status: "solved", attempts: 1, detail: "ok" }, icon: { status: "not_found", attempts: 0, detail: "" }, detail: "solved:ok" };
    },
  });
  assert.equal(result.status, "authenticated");
  assert.equal(result.authentication, "macos_workflow_vault");
  assert.deepEqual([vaultCalls, solverCalls], [1, 1]);
});

test("京东登录门禁：滑块失败或不是 jcap 时仍转人工", async () => {
  const failedWorld = makeWorld({ slider: defaultSlider() });
  let solverCalls = 0;
  await assert.rejects(ensureJdStoreAuthenticatedSession(failedWorld.page, {
    storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", loginMode: "macos_workflow_vault",
  }, 1_000, {
    loginPageReady: async () => ({ ready: true } as never),
    vaultLogin: async () => { failedWorld.challenge = true; throw new Error("waiting_login：x（needs_human:challenge_present）"); },
    solveCaptcha: async () => {
      solverCalls += 1;
      return { status: "failed", slider: { status: "failed", attempts: 2, detail: "no" }, icon: { status: "not_found", attempts: 0, detail: "" }, detail: "failed:no" };
    },
  }), (error: unknown) => error instanceof JdLoginGateError && error.reason === "challenge_present" && /滑块/.test(error.message));
  assert.equal(solverCalls, 1);

  const otherWorld = makeWorld();
  let otherSolverCalls = 0;
  await assert.rejects(ensureJdStoreAuthenticatedSession(otherWorld.page, {
    storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", loginMode: "macos_workflow_vault",
  }, 1_000, {
    loginPageReady: async () => ({ ready: true } as never),
    vaultLogin: async () => { otherWorld.challenge = true; throw new Error("waiting_login：x（needs_human:challenge_present）"); },
    solveCaptcha: async () => { otherSolverCalls += 1; throw new Error("must not solve non-jcap challenge"); },
  }), (error: unknown) => error instanceof JdLoginGateError && error.reason === "challenge_present" && /出现验证码或安全验证/.test(error.message));
  assert.equal(otherSolverCalls, 0);
});

test("京东登录门禁：提交后未确认但出现 jcap 时尝试一次并继续核验", async () => {
  const world = makeWorld({ slider: defaultSlider() });
  let solverCalls = 0;
  const result = await ensureJdStoreAuthenticatedSession(world.page, {
    storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", loginMode: "macos_workflow_vault",
  }, 1_000, {
    loginPageReady: async () => ({ ready: true } as never),
    vaultLogin: async () => { world.challenge = true; throw new Error("waiting_login：x（needs_human:post_submit_unconfirmed）"); },
    solveCaptcha: async () => {
      solverCalls += 1;
      world.challenge = false;
      world.slider = null;
      world.password = false;
      world.url = "https://jdsz.jd.com/product";
      world.bodyText = "商品明细";
      return { status: "solved", slider: { status: "solved", attempts: 1, detail: "ok" }, icon: { status: "not_found", attempts: 0, detail: "" }, detail: "solved:ok" };
    },
  });
  assert.equal(result.status, "authenticated");
  assert.equal(solverCalls, 1);
});

test("京东视觉 worker 在隔离 Python 可用时能识别随包样例图", { skip: !process.env.TERUISI_SLIDER_PYTHON }, async () => {
  const { runJdVision } = await import("../tools/jd-captcha-vision");
  const dir = new URL("../tools/slider_vision/jd_icon_assets/", import.meta.url);
  const main = await readFile(new URL("sample_main.jpg", dir));
  const tip = await readFile(new URL("sample_tip.jpg", dir));
  const point = await runJdVision({
    action: "icon_locate",
    main_png_base64: main.toString("base64"),
    tip_png_base64: tip.toString("base64"),
  });
  assert.ok(point && "x" in point && Math.abs(point.x - 192.5) < 0.01 && Math.abs(point.y - 12) < 0.01);
});
