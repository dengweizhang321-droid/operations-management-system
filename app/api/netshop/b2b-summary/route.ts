import { NETSHOP_B2B_SUMMARY_PATH } from "@/lib/django/netshop-service";
import { readJdBatch3Api } from "@/lib/netshop/jd-batch3-read";

const keys = new Set(["startDate", "endDate"]);

export async function GET(request: Request) {
  return readJdBatch3Api(request, NETSHOP_B2B_SUMMARY_PATH, keys, "企业购汇总读取失败");
}
