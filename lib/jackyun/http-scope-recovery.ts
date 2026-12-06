// One audited capture rejection, not a general retry policy for uncertain POSTs.
export const auditedHttp890 = { executionId: "890", startedAt: "2026-09-08T00:52:42.590Z", stoppedAt: "2026-09-08T00:53:39.238Z",
  executionDataSha256: "54932d277a348a9a59c242ff2ef3407ba75849dafd459194baf0cf69bec94f22", exportIntentAt: "2026-09-08T00:53:38.284Z" } as const;
export function assert890ReprepareWindow(intent:string,tasks:readonly {createdAt:number}[]){
  if(intent!==auditedHttp890.exportIntentAt||!tasks.length||tasks.length>100||tasks.some(t=>!Number.isFinite(t.createdAt)||t.createdAt>=Math.floor(Date.parse(intent)/1000)*1000))throw Error("890 原销售窗口出现任务或证据不足，禁止重新导出");
}
