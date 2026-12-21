import { NETSHOP_HOT_KEYWORDS_PATH } from "@/lib/django/netshop-service";
import { readJdBatch3Api } from "@/lib/netshop/jd-batch3-read";

const keys = new Set(["category", "list", "endDate"]);

export async function GET(request: Request) { return readJdBatch3Api(request, NETSHOP_HOT_KEYWORDS_PATH, keys, "热门关键词读取失败"); }
