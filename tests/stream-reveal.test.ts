import test from "node:test";
import assert from "node:assert/strict";
import { adjustCodePointBoundary, nextStreamRevealLength } from "../lib/ai/stream-reveal";

test("small incremental deltas reveal immediately with zero added lag", () => {
  assert.equal(nextStreamRevealLength(0, 12), 12);
  assert.equal(nextStreamRevealLength(12, 36), 36);
  assert.equal(nextStreamRevealLength(40, 41), 41);
});

test("large bursts reveal opening words immediately then progress smoothly", () => {
  const first = nextStreamRevealLength(0, 180);
  assert.equal(first, 16);
  const steps = [first];
  let shown = first;
  while (shown < 180) {
    shown = nextStreamRevealLength(shown, 180);
    steps.push(shown);
  }
  assert.equal(steps.at(-1), 180);
  assert.ok(steps.length >= 4 && steps.length <= 20, `unexpected step count: ${steps.length}`);
  for (let i = 1; i < steps.length; i += 1) {
    assert.ok(steps[i]! > steps[i - 1]!);
  }
});

test("shrink or reset snaps cleanly to target length", () => {
  assert.equal(nextStreamRevealLength(50, 0), 0);
  assert.equal(nextStreamRevealLength(50, 20), 20);
  assert.equal(nextStreamRevealLength(20, 20), 20);
});

test("surrogate pair boundary never splits emoji characters", () => {
  const sample = "中😀文测试";
  // "中" is index 0, "😀" is indices 1..2 (high surrogate at 1, low surrogate at 2)
  assert.equal(adjustCodePointBoundary(sample, 2), 3);
  assert.equal(sample.slice(0, adjustCodePointBoundary(sample, 2)), "中😀");
  assert.equal(adjustCodePointBoundary(sample, 1), 1);
  assert.equal(adjustCodePointBoundary(sample, sample.length), sample.length);
});
