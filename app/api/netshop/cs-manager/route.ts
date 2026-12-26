import { NETSHOP_CS_MANAGER_PATH } from "@/lib/django/netshop-service";
import { readJdBatch3Api } from "@/lib/netshop/jd-batch3-read";

const keys = new Set(["shop", "startDate", "endDate", "orderType", "orderPage", "orderPageSize", "orderKeyword"]);

export async function GET(request: Request) { return readJdBatch3Api(request, NETSHOP_CS_MANAGER_PATH, keys, "客服管家读取失败", { storePage: "cs-manager" }); }
