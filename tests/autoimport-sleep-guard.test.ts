import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import test from "node:test";

import { createSchedulerTick } from "../tools/autoimport/scheduler";
import { createKeepAwake, createWakeGuard } from "../tools/autoimport/sleep-guard";

function clock() {
  let at = 1_000_000;
  return { now: () => at, advance: (seconds: number) => { at += seconds * 1000; } };
}

test("睡眠保护：启动和正常轮询不等待，空档后连续运行满 2 分钟才领取", () => {
  const time = clock();
  const logs: string[] = [];
  const guard = createWakeGuard({ now: time.now, log: message => logs.push(message) });
  assert.equal(guard.mayClaim(), true);
  time.advance(10); assert.equal(guard.mayClaim(), true);
  time.advance(900); assert.equal(guard.mayClaim(), false); // Woke after 15 minutes.
  for (let tick = 0; tick < 11; tick += 1) { time.advance(10); assert.equal(guard.mayClaim(), false); }
  time.advance(10); assert.equal(guard.mayClaim(), true);
  assert.equal(logs.length, 1);
});

test("睡眠保护：短暂唤醒二十几秒又睡，重新计时，期间始终不领取", () => {
  const time = clock();
  const guard = createWakeGuard({ now: time.now });
  guard.mayClaim();
  for (let wake = 0; wake < 3; wake += 1) {
    time.advance(900); assert.equal(guard.mayClaim(), false);
    time.advance(10); assert.equal(guard.mayClaim(), false);
    time.advance(10); assert.equal(guard.mayClaim(), false);
  }
});

function fakeSpawn() {
  const children: Array<EventEmitter & { killed: boolean; kill: () => boolean; unref: () => void }> = [];
  const commands: string[][] = [];
  const spawn = (command: string, args: readonly string[]) => {
    const child = Object.assign(new EventEmitter(), { killed: false, unref: () => undefined, kill() { child.killed = true; return true; } });
    commands.push([command, ...args]); children.push(child);
    return child as never;
  };
  return { spawn, children, commands };
}

test("阻止空闲睡眠：有任务时只起一个 caffeinate，任务结束即释放，意外退出后补起", () => {
  const fake = fakeSpawn();
  const keepAwake = createKeepAwake({ platform: "darwin", spawn: fake.spawn });
  keepAwake.set(false); assert.equal(fake.children.length, 0);
  keepAwake.set(true); keepAwake.set(true);
  assert.deepEqual(fake.commands, [["/usr/bin/caffeinate", "-i", "-w", String(process.pid)]]);
  fake.children[0]!.emit("exit", 1);
  keepAwake.set(true); assert.equal(fake.children.length, 2);
  keepAwake.set(false); assert.equal(fake.children[1]!.killed, true);
  fake.children[1]!.emit("exit", null); // A late exit of the released child changes nothing.
  keepAwake.set(true); assert.equal(fake.children.length, 3);
});

test("阻止空闲睡眠：非 macOS 不启动，启动失败只记日志", () => {
  const fake = fakeSpawn();
  createKeepAwake({ platform: "win32", spawn: fake.spawn }).set(true);
  assert.equal(fake.children.length, 0);
  const logs: string[] = [];
  createKeepAwake({ platform: "darwin", spawn: fake.spawn, log: message => logs.push(message) }).set(true);
  fake.children[0]!.emit("error", new Error("ENOENT"));
  assert.equal(logs.length, 1);
});

test("调度 tick：等待期不轮询；领取循环未结束的 tick 仍计入连续运行；在途任务决定是否阻止睡眠", async () => {
  const time = clock();
  const inFlight = new Set<string>();
  const awake: boolean[] = [];
  let polls = 0;
  let release = () => undefined as void;
  let block = false;
  const tick = createSchedulerTick({
    inFlight, wakeGuard: createWakeGuard({ now: time.now }), keepAwake: { set: active => { awake.push(active); } },
    poll: async () => { polls += 1; if (block) await new Promise<void>(resolve => { release = resolve; }); inFlight.add("attempt"); },
  });
  await tick(); assert.equal(polls, 1); assert.equal(awake.at(-1), true);
  block = true;
  time.advance(10); const slow = tick();
  for (let i = 0; i < 6; i += 1) { time.advance(10); await tick(); }
  assert.equal(polls, 2); release(); await slow; block = false;
  time.advance(10); await tick(); assert.equal(polls, 3); // 60 s inside one claim loop is not a sleep.
  inFlight.clear();
  time.advance(600); await tick(); assert.equal(polls, 3); assert.equal(awake.at(-1), false);
});
