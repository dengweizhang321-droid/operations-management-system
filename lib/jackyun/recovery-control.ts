import { createHash } from "node:crypto";

export const recoveryProtocol = "jackyun-recovery-control-v1";
export type RecoveryRequest = { version: typeof recoveryProtocol; kind: "new" }
  | { version: typeof recoveryProtocol; kind: "retry"; logicalExecutionId: string; failedExecutionId: string };
export const controlDigest = (v: unknown) => createHash("sha256").update(JSON.stringify(v)).digest("hex");
