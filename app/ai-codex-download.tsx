"use client";

import type { PiFile } from "./ai-pi-agent-view";

// Legacy files have neither marker. A new or unknown status fails closed.
export function canReadPiFile(file: PiFile) {
  return file.validationStatus === "passed" || (!file.chunked && file.validationStatus === undefined);
}

export function PiFileDownload({ file, compact = false }: { file: PiFile; compact?: boolean }) {
  if (!canReadPiFile(file)) {
    const label = file.validationStatus === "failed" ? "校验失败" :
      ["pending", "processing"].includes(file.validationStatus ?? "") ? "校验中" : "尚未通过校验";
    return <span className="cx-file-blocked">
      {!compact && file.fileName + " · "}{label}{file.validationReason && " · " + file.validationReason}
    </span>;
  }
  return <a download href={`/api/ai/pi/files/${encodeURIComponent(file.id)}/content`} aria-label={compact ? `下载 ${file.fileName}` : undefined}>
    {compact ? "下载" : file.fileName}
  </a>;
}
