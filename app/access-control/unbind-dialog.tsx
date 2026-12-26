"use client";

import { useState } from "react";
import Dialog from "@/app/ui/dialog";

/** Two questions before a store binding ends. Cancelling at either one sends nothing. */
export default function UnbindDialog({ name, storeNames, busy, onCancel, onConfirm }: {
  name: string;
  storeNames: string;
  busy: boolean;
  onCancel: () => void;
  onConfirm: (reason: string) => void;
}) {
  const [step, setStep] = useState<1 | 2>(1);
  const [reason, setReason] = useState("");

  return <Dialog open onClose={() => { if (!busy) onCancel(); }} dialogId="access-unbind-dialog" ariaLabel="解除店铺绑定" className="perm-dialog">
    {step === 1 ? <>
      <h2>解除店铺绑定：{name}</h2>
      会同时发生这几件事：
      <ul>
        <li>账号立刻停用，这个人什么都打不开</li>
        <li>去掉绑定的店：{storeNames}</li>
        <li>清掉已选的岗位、页面和成本权限</li>
      </ul>
      账号和历史记录会保留。以后要再用，重新分配店铺再启用。
      <label className="perm-reason"><span>变更原因</span><textarea rows={2} maxLength={200} value={reason} placeholder="必填，1—200 字" onChange={(event) => setReason(event.target.value)} /></label>
      <div className="acts">
        <button type="button" className="secondary-button" onClick={onCancel}>取消</button>
        <button type="button" className="perm-kill" disabled={!reason.trim()} onClick={() => setStep(2)}>下一步</button>
      </div>
    </> : <>
      <h2>再确认一次</h2>
      解除 <b>{name}</b> 和 <b>{storeNames}</b> 的绑定，并<b>停用账号</b>？
      <div className="acts">
        <button type="button" className="secondary-button" disabled={busy} onClick={onCancel}>取消</button>
        <button type="button" className="perm-kill" disabled={busy} onClick={() => onConfirm(reason)}>{busy ? "处理中…" : "确认解除并停用"}</button>
      </div>
    </>}
  </Dialog>;
}
