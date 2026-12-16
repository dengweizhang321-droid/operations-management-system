import assert from "node:assert/strict";
import test from "node:test";
import {
  CHAT_DOCUMENT_MAX_BYTES,
  documentExtLabel,
  isSupportedChatDocument,
  prepareDocumentAttachment,
} from "../app/ai-document-attachments";

test("supported document detection and extension labels cover PDF/DOCX/XLSX/CSV/MD/JSON", () => {
  for (const name of ["spec.pdf", "manual.docx", "prices.xlsx", "sales.csv", "notes.md", "config.json", "trace.log"]) {
    const file = new File(["hello"], name);
    assert.equal(isSupportedChatDocument(file), true, name);
  }
  assert.equal(isSupportedChatDocument(new File(["bin"], "archive.zip")), false);
  assert.equal(documentExtLabel("report.xlsx"), "XLSX");
});

test("prepareDocumentAttachment encodes bounded documents and rejects oversized files", async () => {
  const file = new File(["SKU,Qty\nA1,12\n"], "sku.csv", { type: "text/csv" });
  const prepared = await prepareDocumentAttachment(file);
  assert.equal(prepared.name, "sku.csv");
  assert.equal(prepared.mimeType, "text/csv");
  assert.equal(prepared.extLabel, "CSV");
  assert.equal(Buffer.from(prepared.base64, "base64").toString("utf-8"), "SKU,Qty\nA1,12\n");

  const huge = new File([new Uint8Array(CHAT_DOCUMENT_MAX_BYTES + 1)], "big.xlsx");
  await assert.rejects(() => prepareDocumentAttachment(huge), /智能体/);
});
