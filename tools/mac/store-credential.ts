import { readFile } from "node:fs/promises";
import { setupMacVaultCredential } from "../../lib/jackyun/mac-vault";

async function main() {
  const [platform, flag, key, ...extra] = process.argv.slice(2);
  if (process.platform !== "darwin" || !["jd", "tmall"].includes(platform)
      || !["--key", "-StoreKey"].includes(flag) || !key || extra.length) {
    throw new Error("请在 Mac 使用 --key 指定一个店铺键");
  }
  const { stores } = JSON.parse(await readFile(new URL("../../config/" + platform + "-store-accounts.json", import.meta.url), "utf8"));
  const store = stores.find((s: {storeKey: string}) => s.storeKey === key);
  if (store?.loginMode !== "macos_workflow_vault" || (store.vaultAccountKey && store.vaultAccountKey !== key) || !key.startsWith(platform + "-")) throw new Error("店铺键不属于此平台");
  await setupMacVaultCredential(store.vaultAccountKey ?? key);
  console.log("凭据已保存，保留原定时开关。");
}
main().catch(() => {
  console.error("录入未完成，请在 Mac 核对平台、--key 店铺键与钥匙串授权。");
  process.exitCode = 1;
});
