import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  approvalStatusBadge,
  isApprovalSettingsDirty,
  nextApprovalSwitchDraft,
} from "../app/dingtalk-replenishment-approval-settings";

const source = (path: string) => readFile(new URL(path, import.meta.url), "utf8");

test("approvalStatusBadge returns expected label and tone for all three states", () => {
  assert.deepEqual(approvalStatusBadge(false, false), { label: "未开启", tone: "gray" });
  assert.deepEqual(approvalStatusBadge(false, true), { label: "未开启", tone: "gray" });
  assert.deepEqual(approvalStatusBadge(true, false), { label: "已开启 · 人工点发起", tone: "success" });
  assert.deepEqual(approvalStatusBadge(true, true), { label: "已开启 · 系统代发起", tone: "success" });
});

test("nextApprovalSwitchDraft cascades master switch off and guards systemLaunch when disabled", () => {
  assert.deepEqual(
    nextApprovalSwitchDraft({ enabled: true, systemLaunch: true }, "enabled", false),
    { enabled: false, systemLaunch: false },
  );
  assert.deepEqual(
    nextApprovalSwitchDraft({ enabled: false, systemLaunch: false }, "systemLaunch", true),
    { enabled: false, systemLaunch: false },
  );
  assert.deepEqual(
    nextApprovalSwitchDraft({ enabled: false, systemLaunch: true }, "systemLaunch", true),
    { enabled: false, systemLaunch: false },
  );
  assert.deepEqual(
    nextApprovalSwitchDraft({ enabled: false, systemLaunch: false }, "enabled", true),
    { enabled: true, systemLaunch: false },
  );
  assert.deepEqual(
    nextApprovalSwitchDraft({ enabled: false, systemLaunch: true }, "enabled", true),
    { enabled: true, systemLaunch: false },
  );
  assert.deepEqual(
    nextApprovalSwitchDraft({ enabled: true, systemLaunch: false }, "systemLaunch", true),
    { enabled: true, systemLaunch: true },
  );
  assert.deepEqual(
    nextApprovalSwitchDraft({ enabled: true, systemLaunch: true }, "systemLaunch", false),
    { enabled: true, systemLaunch: false },
  );
  assert.deepEqual(
    nextApprovalSwitchDraft({ enabled: true, systemLaunch: true }, "enabled", true),
    { enabled: true, systemLaunch: true },
  );
});

test("isApprovalSettingsDirty detects changes and handles missing snapshots", () => {
  assert.equal(isApprovalSettingsDirty(null, null), false);
  assert.equal(isApprovalSettingsDirty(null, { enabled: true, systemLaunch: false }), false);
  assert.equal(isApprovalSettingsDirty({ enabled: true, systemLaunch: false }, null), false);
  assert.equal(
    isApprovalSettingsDirty(
      { enabled: false, systemLaunch: false },
      { enabled: false, systemLaunch: false },
    ),
    false,
  );
  assert.equal(
    isApprovalSettingsDirty(
      { enabled: true, systemLaunch: false },
      { enabled: true, systemLaunch: false },
    ),
    false,
  );
  assert.equal(
    isApprovalSettingsDirty(
      { enabled: false, systemLaunch: false },
      { enabled: true, systemLaunch: false },
    ),
    true,
  );
  assert.equal(
    isApprovalSettingsDirty(
      { enabled: true, systemLaunch: false },
      { enabled: true, systemLaunch: true },
    ),
    true,
  );
  assert.equal(
    isApprovalSettingsDirty(
      { enabled: true, systemLaunch: true },
      { enabled: false, systemLaunch: false },
    ),
    true,
  );
});

test("approval settings component obeys API contract, switch semantics, and non-admin guard", async () => {
  const component = await source("../app/dingtalk-replenishment-approval-settings.tsx");
  assert.match(component, /\/api\/inventory\/replenishment\/approval-settings/);
  assert.match(component, /method:\s*"PATCH"/);
  assert.match(component, /expectedVersion:\s*saved\.version/);
  assert.match(component, /AbortController/);
  assert.match(component, /generationRef/);
  assert.match(component, /if \(!canManage\) return;/);
  assert.match(component, /if \(!canManage\) \{[\s\S]*?仅无数据范围限制的管理员可查看和修改钉钉备货自动提交审批开关/);
  assert.match(component, /role="switch"/);
  assert.match(component, /aria-checked=\{draft\.enabled\}/);
  assert.match(component, /aria-checked=\{draft\.systemLaunch\}/);
  assert.match(component, /disabled=\{busy \|\| !canEdit \|\| !draft\.enabled\}/);
  assert.match(component, /当前沿用默认配置（尚未在网页修改）/);
  assert.match(component, /永久强制本人输入 4 位确认码/);
  assert.match(component, /保存审批开关/);
  assert.match(component, /重新加载/);
  assert.match(component, /if \(saveControllerRef\.current\) return;/);
  assert.doesNotMatch(component, /saveControllerRef\.current\?\.abort\(\);[\s\S]{0,120}saveControllerRef\.current = controller/);
  assert.match(component, /panel launch-followup-robot dingtalk-settings-form/);
  assert.doesNotMatch(component, /launch-followup-config/);
  assert.match(component, /launch-followup-robot-notice/);
  assert.match(component, /launch-followup-robot-actions/);
});

test("robot settings and settings view wire approval settings with unrestricted admin check", async () => {
  const [robot, settings] = await Promise.all([
    source("../app/dingtalk-robot-settings.tsx"),
    source("../app/settings-view.tsx"),
  ]);
  assert.match(
    robot,
    /import DingTalkReplenishmentApprovalSettings from "\.\/dingtalk-replenishment-approval-settings";/,
  );
  assert.match(robot, /canManageApproval\s*=\s*false/);
  const fallbackBranch = robot.slice(robot.indexOf("if (!draft)"), robot.indexOf("return <div className=\"dingtalk-settings-workspace data-refresh-region\""));
  assert.match(fallbackBranch, /<DingTalkAiSettings \/>[\s\S]*?<DingTalkReplenishmentApprovalSettings canManage=\{canManageApproval\} \/>/);
  const mainBranch = robot.slice(robot.indexOf("return <div className=\"dingtalk-settings-workspace data-refresh-region\""));
  assert.match(mainBranch, /<DingTalkAiSettings \/>[\s\S]*?<DingTalkReplenishmentApprovalSettings canManage=\{canManageApproval\} \/>/);

  assert.match(
    settings,
    /createReloadableLazy<\{ canWrite: boolean; canManageApproval: boolean \}>\("settings", \(\) => import\("\.\/dingtalk-robot-settings"\)\)/,
  );
  assert.match(
    settings,
    /<LazyDingTalkRobotSettings[\s\S]*?canWrite=\{canEditDingTalk\}[\s\S]*?canManageApproval=\{currentUser\?\.role === "admin" && !currentUser\.scopeRestricted\}/,
  );
});
