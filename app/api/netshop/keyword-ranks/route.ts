import { NETSHOP_KEYWORD_RANKS_PATH } from "@/lib/django/netshop-service";
import { readJdBatch3Api } from "@/lib/netshop/jd-batch3-read";

const keys = new Set(["mode", "shop", "skuId", "endDate"]);

export async function GET(request: Request) { return readJdBatch3Api(request, NETSHOP_KEYWORD_RANKS_PATH, keys, "关键词搜索排名读取失败"); }
