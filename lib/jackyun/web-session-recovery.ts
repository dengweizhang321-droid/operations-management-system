// Explicit operator exception for the observed MiniUI deferred onclick binding.
// No automatic retry rule is inferred from an absent download or task.
export const auditedWebConfirmation849 = {
  executionId: "849", startedAt: "2026-09-06T16:45:50.975Z", stoppedAt: "2026-09-06T16:47:02.303Z",
  executionDataSha256: "e8f9c46acbae31c6b781f53c33abdbd732d6b4257c60c0948b810f8dd981f0cc",
  exportIntentAt: "2026-09-06T16:46:46.706Z",
} as const;
export function assert849ReprepareWindow(rows:number|undefined,originalIntentAt:string,tasks:readonly {createdAt:number}[]){
  if(rows!==1942||originalIntentAt!==auditedWebConfirmation849.exportIntentAt||!tasks.length
    ||tasks.some(task=>!Number.isFinite(task.createdAt)||task.createdAt>=Math.floor(Date.parse(originalIntentAt)/1000)*1000))throw Error("849 原确认窗口出现导出任务或组合装范围变化；禁止重新准备导出。");
}
