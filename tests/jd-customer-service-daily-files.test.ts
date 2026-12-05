import assert from "node:assert/strict";
import test from "node:test";
import * as XLSX from "xlsx";
import { buildCustomerServiceDailyFiles } from "../tools/jd-customer-service-daily-files";
const period = { scheduledDate: "2026-10-06", startDate: "2026-09-06", endDate: "2026-10-05" };
const separator = "/*****************以下为一通会话************************************/\n";
function workbook(rows: unknown[][]) {
  const book = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(book, XLSX.utils.aoa_to_sheet([
    ["咨询时间", "顾客", "cid", "新平均响应时间(S)"], ...rows,
  ]), "会话");
  return new Uint8Array(XLSX.write(book, { type: "array", bookType: "xlsx" }));
}
const bytes = (value: string) => new TextEncoder().encode(value);
test("自然日分拆保留全部业务值、缺失值和跨截止日消息", () => {
  const source = workbook([
    ["2026-09-06 10:00:00", "synthetic01", "first", "-"],
    ["2026-10-05 23:00:00", "synthetic02", "last", 0],
  ]);
  const log = bytes(separator + "synthetic01 2026-09-06 10:00:00\n测试1\n" + separator
    + "synthetic02 2026-10-05 23:00:00\n测试2\n客服 2026-10-06 09:00:00\n次日回复\n");
  const result = buildCustomerServiceDailyFiles(source, log, period);
  assert.deepEqual(result.files.map(file => file.date), ["2026-09-06", "2026-10-05"]);
  assert.equal(result.conversationCount, 2);
  assert.ok(result.files.every(file => file.normalizedBytes < 16 * 1024 * 1024));
  assert.match(new TextDecoder().decode(result.files[1].chatBytes), /次日回复/);
  assert.deepEqual(buildCustomerServiceDailyFiles(source, log, period).files.map(x => x.contentSha256), result.files.map(x => x.contentSha256));
});
test("跨午夜分拆改变匹配时拒绝，不丢掉前一天候选", () => {
  const source = workbook([
    ["2026-09-06 23:00:00", "synthetic01", "one", 0],
    ["2026-09-06 23:59:30", "synthetic02", "two", 0],
    ["2026-09-07 00:00:30", "synthetic03", "three", 0],
  ]);
  const log = bytes(separator + "synthetic01 2026-09-06 23:00:00\n测试\n" + separator
    + "不唯一的客服 2026-09-07 00:00:00\n测试\n");
  assert.throws(() => buildCustomerServiceDailyFiles(source, log, period), /DAILY_PARTITION_CHANGED_BUSINESS_VALUES/);
});
test("错范围、单边有数、非法编码均失败关闭", () => {
  const source = workbook([["2026-09-06 10:00:00", "synthetic01", "one", 0]]);
  assert.throws(() => buildCustomerServiceDailyFiles(source, bytes(separator + "synthetic01 2026-09-07 10:00:00\n测试\n"), period), /UNPAIRED_SOURCE_DAY/);
  // Before period.startDate is still a real out-of-scope rejection (unlike a
  // block starting after period.endDate, which is now dropped -- see the
  // dedicated test below for that case).
  assert.throws(() => buildCustomerServiceDailyFiles(source, bytes(separator + "synthetic01 2026-09-05 10:00:00\n测试\n"), period), /FILE_DATE_OUT_OF_SCOPE/);
  assert.throws(() => buildCustomerServiceDailyFiles(source, new Uint8Array([0xff]), period), /PAIR_PARSE_REJECTED/);
});
// 2026-12 切肉机店 12116 真实文件复现：聊天记录导出按"截止 23:59:59"筛选会话，
// 但仍带入零点刚过几秒开始的会话（下一个自然日的会话，属于下一轮滚动 30 天）。
// 拆天时只应丢弃这类"开始日晚于截止日"的聊天 log 段并记录丢弃证据，不应因此
// 拒绝整对文件；早于起始日的段仍必须拒绝（见上一测试）。
test("聊天记录含截止日之后开始的会话块：整段丢弃并记录证据，不因此拒绝整对文件", () => {
  const source = workbook([
    ["2026-09-06 10:00:00", "synthetic01", "one", 0],
  ]);
  const log = bytes(separator + "synthetic01 2026-09-06 10:00:00\n测试\n" + separator
    + "下一轮会话 2026-10-06 00:00:01\n单条未匹配消息\n");
  const result = buildCustomerServiceDailyFiles(source, log, period);
  assert.deepEqual(result.files.map(file => file.date), ["2026-09-06"]);
  assert.equal(result.conversationCount, 1);
  assert.equal(result.droppedLogBlockCount, 1);
  assert.deepEqual(result.droppedLogBlockStartedAt, ["2026-10-06 00:00:01"]);
  // Re-running with identical input is deterministic (no content leaked into
  // the dropped-block evidence beyond the timestamp).
  const again = buildCustomerServiceDailyFiles(source, log, period);
  assert.deepEqual(again.droppedLogBlockStartedAt, result.droppedLogBlockStartedAt);
});
test("聊天记录全部会话块都晚于截止日：丢弃后为空对，仍失败关闭而不是假装成功", () => {
  const source = workbook([["2026-09-06 10:00:00", "synthetic01", "one", 0]]);
  const log = bytes(separator + "synthetic01 2026-10-06 00:00:01\n单条消息\n");
  assert.throws(() => buildCustomerServiceDailyFiles(source, log, period));
});
test("零点前后只有配对标签不同的聊天行：以分天结果为准并计数，其他差异仍拒绝", () => {
  // Mirrors the cut-meat store on 2026-12-05: two late-night session rows with
  // no chat of their own make a 00:00:01 chat-only line ambiguous in the full
  // range, while its own day file has no candidate and keeps it chat_only.
  const source = workbook([
    ["2026-09-06 10:00:00", "synthetic01", "one", 0],
    ["2026-09-06 23:59:00", "synthetic02", "two", 0],
    ["2026-09-06 23:59:30", "synthetic03", "three", 0],
    ["2026-09-07 10:00:00", "synthetic04", "four", 0],
  ]);
  const log = bytes(separator + "synthetic01 2026-09-06 10:00:00\n测试1\n" + separator
    + "synthetic04 2026-09-07 10:00:00\n测试4\n" + separator
    + "不认识的顾客 2026-09-07 00:00:01\n只有一条\n");
  const result = buildCustomerServiceDailyFiles(source, log, period);
  assert.equal(result.boundaryRelabeledCount, 1);
  assert.deepEqual(result.files.map(file => file.date), ["2026-09-06", "2026-09-07"]);
  assert.equal(result.conversationCount, 5);
});
