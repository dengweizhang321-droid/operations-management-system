import { readFile } from "node:fs/promises";
import path from "node:path";

const projectRoot = path.resolve(process.cwd());

export type JdSelfOperatedGranularity = "配送中心" | "RDC";
export type JdSelfOperatedTimeMode = "realtime" | "day";

export type JdSelfOperatedAccount = {
  accountKey: string;
  accountLabel: string;
  platform: "京东";
  accountName: string;
  supplierCode: string;
  supplierName: string;
  granularity: JdSelfOperatedGranularity;
  timeMode: JdSelfOperatedTimeMode;
  enabled: boolean;
  loginMode?: "manual" | "macos_workflow_vault";
  browser: {
    executablePath: string;
    userDataDir: string;
    profileName: string;
    profileDir: string;
    debugPort: number;
    downloadDir: string;
  };
};

function assertNoSecrets(value: unknown, location: string): void {
  if (!value || typeof value !== "object") return;
  for (const [key, child] of Object.entries(value as Record<string, unknown>)) {
    const nextLocation = `${location}.${key}`;
    if (/password|secret|token|cookie/i.test(key)) {
      throw new Error(`京东自营账号注册表不得保存敏感字段: ${nextLocation}`);
    }
    assertNoSecrets(child, nextLocation);
  }
}

export function validateJdSelfOperatedRegistry(
  parsed: unknown,
  rootDirectory = projectRoot,
): JdSelfOperatedAccount[] {
  if (!parsed || typeof parsed !== "object") throw new Error("京东自营账号注册表格式无效");
  const registry = parsed as { version?: unknown; accounts?: unknown };
  if (registry.version !== 1 || !Array.isArray(registry.accounts)) {
    throw new Error("京东自营账号注册表格式无效");
  }
  const seenKeys = new Set<string>();
  const supplierCodes = new Set<string>();
  const ports = new Set<number>();
  const profiles = new Set<string>();
  const downloads = new Set<string>();

  return registry.accounts.map((raw, index) => {
    if (!raw || typeof raw !== "object") {
      throw new Error(`京东自营账号注册表第 ${index + 1} 项无效`);
    }
    const account = raw as JdSelfOperatedAccount;
    assertNoSecrets(account, `accounts.${account.accountKey ?? index}`);
    if (
      !account.accountKey?.trim()
      || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(account.accountKey)
      || !account.accountLabel?.trim()
      || account.platform !== "京东"
      || !account.accountName?.trim()
      || !account.supplierCode?.trim()
      || !/^[A-Za-z0-9_-]{1,60}$/.test(account.supplierCode)
      || !account.supplierName?.trim()
      || !["配送中心", "RDC"].includes(account.granularity)
      || !["realtime", "day"].includes(account.timeMode)
      || typeof account.enabled !== "boolean"
      || (account.loginMode !== undefined && !["manual", "macos_workflow_vault"].includes(account.loginMode))
      || !account.browser
      || typeof account.browser.executablePath !== "string" || !account.browser.executablePath.trim()
      || typeof account.browser.userDataDir !== "string" || !account.browser.userDataDir.trim()
      || typeof account.browser.profileName !== "string" || !/^(?:Default|Profile [1-9]\d*)$/.test(account.browser.profileName)
      || typeof account.browser.profileDir !== "string" || !account.browser.profileDir.trim()
      || typeof account.browser.downloadDir !== "string" || !account.browser.downloadDir.trim()
      || !Number.isInteger(account.browser.debugPort) || account.browser.debugPort < 1 || account.browser.debugPort > 65_535
    ) {
      throw new Error(`京东自营账号注册表字段无效: accounts[${index}]`);
    }
    const executablePath = path.resolve(rootDirectory, account.browser.executablePath);
    const userDataDir = path.resolve(rootDirectory, account.browser.userDataDir);
    const profileDir = path.resolve(rootDirectory, account.browser.profileDir);
    const downloadDir = path.resolve(rootDirectory, account.browser.downloadDir);
    const expectedProfileDir = path.join(userDataDir, account.browser.profileName);
    if (profileDir.toLowerCase() !== expectedProfileDir.toLowerCase()) {
      throw new Error(`京东自营账号注册表 profileDir 必须精确等于 userDataDir/profileName：${account.accountKey}`);
    }
    const key = account.accountKey.toLowerCase();
    const supplier = account.supplierCode.toLowerCase();
    if (
      seenKeys.has(key)
      || supplierCodes.has(supplier)
      || ports.has(account.browser.debugPort)
      || profiles.has(profileDir.toLowerCase())
      || downloads.has(downloadDir.toLowerCase())
    ) {
      throw new Error(`京东自营账号注册表存在重复键、供应商简码、端口、profileDir 或 downloadDir: ${account.accountKey}`);
    }
    seenKeys.add(key);
    supplierCodes.add(supplier);
    ports.add(account.browser.debugPort);
    profiles.add(profileDir.toLowerCase());
    downloads.add(downloadDir.toLowerCase());
    return {
      ...account,
      browser: { ...account.browser, executablePath, userDataDir, profileDir, downloadDir },
    };
  });
}

export async function loadJdSelfOperatedAccounts(rootDirectory = projectRoot): Promise<JdSelfOperatedAccount[]> {
  const file = path.join(rootDirectory, "config", "jd-self-operated-accounts.json");
  return validateJdSelfOperatedRegistry(JSON.parse(await readFile(file, "utf8")), rootDirectory);
}

export async function getJdSelfOperatedAccount(accountKey: string, rootDirectory = projectRoot): Promise<JdSelfOperatedAccount> {
  const account = (await loadJdSelfOperatedAccounts(rootDirectory)).find((item) => item.accountKey === accountKey);
  if (!account) throw new Error(`未找到京东自营账号注册项: ${accountKey}`);
  return account;
}
