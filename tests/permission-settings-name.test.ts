import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

// "权限设置" is one entry: the menu, the tab and the settings home must all call it that.
const read = (file: string) => readFileSync(new URL(`../${file}`, import.meta.url), "utf8");

test("the permissions entry has one name in all three places and keeps its address", () => {
  const settings = read("app/settings-view.tsx");
  const navigation = read("app/shell/navigation-catalog.ts");
  assert.match(settings, /permissions: "权限设置",/);
  assert.match(settings, /\["permissions", "权限设置", "账号、店铺、页面和成本", "权"\]/);
  assert.match(navigation, /\{ view: "permissions", label: "权限设置" \}/);
  assert.doesNotMatch(settings + navigation, /权限管理/);
  assert.match(navigation, /settings: \{ defaultView: "parameters", views: \[[^\]]*"permissions"\]/);
});
