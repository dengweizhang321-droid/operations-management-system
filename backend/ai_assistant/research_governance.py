"""Controlled public research governance: plan validation, internal-data egress
blocking, domain scoping, syndicated-repost merging, authority-signal extraction,
and deterministic source-conflict arbitration (Benchmark #15).

All text scans use linear checks or bounded, non-nested regular expressions
(no catastrophic backtracking; 10 KB inputs complete well under 10 ms).
"""
from __future__ import annotations

import ipaddress
import re
import unicodedata
from typing import Any
from urllib.parse import unquote_plus, urlsplit

from .document_parser import strip_null_bytes
from .policy import AiError, fields

MAX_TOPIC_SCOPE_CHARS = 300
MAX_DOMAIN_LIST_ITEMS = 12
MAX_SEARCH_CALLS_MIN = 1
MAX_SEARCH_CALLS_MAX = 8
DEFAULT_MAX_SEARCH_CALLS = 4
MAX_SCAN_CHARS = 16_384
MAX_BODY_SCAN_CHARS = 24_000

SNIPPET_ONLY_CITATION_RULE = (
    "尚未读取一手原文正文，引用时必须显式标注‘仅见摘要’；"
    "涉及具体生效日期或条款变更必须先调用 web_fetch 核实原文"
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_FORBIDDEN_INTERNAL_DOMAIN_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
    ".invalid",
    ".test",
)

# 1. Hard internal system identifiers / table & field names / local addresses
_INTERNAL_LITERAL_TOKENS = (
    "teruisi",
    "storekey",
    "store_key",
    "netsalescents",
    "net_sales_cents",
    "grossmarginrate",
    "gross_margin_rate",
    "grossmarginbps",
    "gross_margin_bps",
    "grossprofitcents",
    "gross_profit_cents",
    "costamountcents",
    "cost_amount_cents",
    "unitcostcents",
    "unit_cost_cents",
    "allocatedamountcents",
    "allocated_amount_cents",
    "ai-conversation-",
    "pi-session-",
    "pi-op-",
    "pi-dispatch-",
    "pi-plan-",
    "pi-intent-",
    "pi-action-",
    "ai-tool-audit-",
    "ai-msg-",
    "ai_conversation_",
    "ai_tool_audit_",
    "ai_memory_",
    "access_control_",
    "127.0.0.1",
    "刷刷仓",
    "吉客云",
)

_INTERNAL_ID_REGEXES = (
    re.compile(r"(?:^|[^A-Za-z0-9_])att_[A-Za-z0-9_-]{3,40}"),
    re.compile(r"(?:^|[^A-Za-z0-9])(?:localhost|192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3})(?:$|[^A-Za-z0-9])", re.I),
    re.compile(r"(?:^|[^A-Za-z0-9])[a-z0-9-]{1,63}\.(?:local|internal)(?:$|[^A-Za-z0-9.-])", re.I),
    re.compile(r"(?:^|[^A-Za-z0-9])(?:JKY|BH|RP|CG|CK)[-_]?\d{6,18}(?:$|[^A-Za-z0-9])", re.I),
    re.compile(r"(?:备货单号|内部订单号|采购单号|入库单号)\s*[:：#]?\s*[A-Za-z0-9_-]{4,32}"),
)

# 2. Internal business ledger metrics and self-store references
_STRICT_LEDGER_METRIC_TOKENS = (
    "净销售额",
    "净销售",
    "净销",
    "大毛利率",
    "小毛利率",
    "大毛利",
    "净毛利",
    "货品成本",
    "采购单价",
    "采购成本",
    "结算价",
    "结算单价",
    "保本roi",
    "保本投产",
    "库存货值",
    "库存成本",
    "出厂底价",
    "底价",
    "拿货价",
    "真实成本",
)
_MARGIN_TOKENS = ("毛利率", "毛利额", "大毛利率", "净毛利")
_SELF_STORE_TOKENS = (
    "本店",
    "我方",
    "我司",
    "我店",
    "本公司",
    "咱店",
    "甲店",
    "乙店",
    "志高商用设备旗舰店",
)
_LEDGER_CONTEXT_TOKENS = (
    "销售额",
    "销量",
    "毛利",
    "毛利率",
    "成本",
    "利润",
    "净利",
    "库存",
    "退货率",
    "转化率",
    "客单价",
    "推广费",
    "花费",
    "roi",
    "结算",
    "货值",
)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?(?:\s*(?:%|％|元|万元|万|千|亿|件|台|单|倍))?")
_ZH_PERCENT_RE = re.compile(r"百分之[零〇一二两三四五六七八九十百千万点壹贰叁肆伍陆柒捌玖拾佰仟]{1,12}")
# Require a real cardinal digit (not pure scale adjectives like 百万/千万/千万级/百亿/千亿/万亿)
_ZH_NUM_WITH_UNIT_RE = re.compile(
    r"[零〇一二两三四五六七八九十壹贰叁肆伍陆柒捌玖]"
    r"[零〇一二两三四五六七八九十百千万亿点壹贰叁肆伍陆柒捌玖拾佰仟萬億]{0,9}"
    r"\s*(?:%|％|元|万元|万|千|亿|件|台|单|倍|成|折)(?!级)"
)
_ZH_NUM_CHARS = "零〇一二两三四五六七八九十百千万亿点壹贰叁肆伍陆柒捌玖拾佰仟萬億"
_ZH_CARDINAL_CHARS = frozenset("零〇一二两三四五六七八九十壹贰叁肆伍陆柒捌玖")
_ZH_MAGNITUDE_CHARS = frozenset("十百千万亿点拾佰仟萬億")
_ZH_PLAIN_DIGITS = frozenset("零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖")
_ZH_AFTER_METRIC_RE = re.compile(
    r"(?:约|大约|大概|左右|为|是|高达|达到|在|人民币|[:：=]){0,4}"
    rf"([{_ZH_NUM_CHARS}]{{2,12}})(?![级年月日号季条款名强大])"
)
_ZH_BEFORE_METRIC_RE = re.compile(
    rf"([{_ZH_NUM_CHARS}]{{2,12}})"
    r"(?:元|万元|万|块|的|左右|大约|大概|约|人民币|[:：=]){0,4}$"
)
_NON_OPERATING_TOKEN_REGEXES = (
    # Standards: GB/T 12345-2026, ISO 9001, IEC 60335-2-75
    re.compile(r"(?<![A-Za-z0-9])(?:GB|QB|JB|HG|YY|NY|SJ|YD|HJ|ISO|IEC)(?:/T)?\s*[-—]?\s*\d+(?:[.-]\d+)*(?:[-—](?:19|20)\d{2})?(?![A-Za-z0-9])", re.I),
    # Calendar dates & years & months & days & quarters (ALWAYS put 2-digit branches before 1-digit!)
    re.compile(r"(?<!\d)(?:19|20)\d{2}\s*[-/.年]\s*(?:1[0-2]|0?[1-9])(?:\s*[-/.月]\s*(?:3[01]|[12]\d|0?[1-9])\s*[日号]?|\s*月)?(?![0-9])"),
    re.compile(r"(?<!\d)(?:19|20)\d{2}\s*年"),
    re.compile(r"(?<!\d)(?:1[0-2]|0?[1-9])\s*月(?:\s*(?:3[01]|[12]\d|0?[1-9])\s*[日号])?"),
    re.compile(r"(?<!\d)(?:3[01]|[12]\d|0?[1-9])\s*[日号]"),
    re.compile(r"(?<![A-Za-z0-9])(?:(?:19|20)\d{2}\s*)?Q[1-4](?![A-Za-z0-9])", re.I),
    re.compile(r"第\s*[一二三四1-4]\s*季度"),
    # Statutory clauses & ranking labels
    re.compile(r"第\s*(?:\d{1,3}|[一二三四五六七八九十百]{1,5})\s*[条款项章页版次届批]"),
    re.compile(r"(?<![A-Za-z0-9])TOP\s*\d{1,3}(?![A-Za-z0-9])", re.I),
    re.compile(r"前\s*\d{1,2}\s*(?:名|强|大)"),
)
_URL_ARCHIVE_PATH_REGEXES = (
    re.compile(r"/(?:19|20)\d{2}/(?:1[0-2]|0?[1-9])(?:/(?:3[01]|[12]\d|0?[1-9]))?(?=/|$)"),
    re.compile(r"/(?:19|20)\d{2}[-_](?:1[0-2]|0?[1-9])(?:/(?:3[01]|[12]\d|0?[1-9]))?(?=/|$)"),
    re.compile(r"/(?:19|20)\d{2}(?:1[0-2]|0[1-9])(?:3[01]|[12]\d|0[1-9])?(?=/|$)"),
    re.compile(r"/[A-Za-z]?(?:19|20)\d{2}(?:1[0-2]|0[1-9])(?:3[01]|[12]\d|0[1-9])_(?=\S)"),
)

# 3. Domain authority classification (P0-1: NEVER trust arbitrary subdomain prefixes!)
_OFFICIAL_SUFFIXES = (
    ".gov.cn",
    ".gov",
    ".edu.cn",
    ".org.cn",
    ".mil.cn",
)
_GOV_CCTLD_RE = re.compile(r"\.gov\.[a-z]{2}$")
_OFFICIAL_EXACT_OR_ROOT_DOMAINS = (
    "gov.cn",
    "samr.gov.cn",
    "miit.gov.cn",
    "mofcom.gov.cn",
    "ndrc.gov.cn",
    "chinatax.gov.cn",
    "sac.gov.cn",
    "gb688.cn",
    "cnca.gov.cn",
    "nhc.gov.cn",
    "iso.org",
    "iec.ch",
    "rule.jd.com",
    "help.jd.com",
    "shop.jd.com",
    "open.jd.com",
    "pro.jd.com",
    "rule.tmall.com",
    "rule.taobao.com",
    "open.taobao.com",
    "school.jinritemai.com",
    "fxg.jinritemai.com",
    "open.dingtalk.com",
)
# Used ONLY as a minor tie-break preference within already-trusted/allowed domains
_OFFICIAL_SUBDOMAIN_TIEBREAK_PREFIXES = (
    "rule.",
    "rules.",
    "official.",
    "notice.",
    "announce.",
    "gonggao.",
    "std.",
    "openstd.",
)
_KNOWN_REPOST_DOMAINS = (
    "baijiahao.baidu.com",
    "sohu.com",
    "163.com",
    "sina.com.cn",
    "sina.cn",
    "zhihu.com",
    "toutiao.com",
    "mp.weixin.qq.com",
    "csdn.net",
    "jianshu.com",
    "36kr.com",
    "eastmoney.com",
    "ifeng.com",
    "qq.com",
    "weibo.com",
    "bilibili.com",
    "xiaohongshu.com",
    "douban.com",
)

# 4. Syndication / title normalization regexes (bounded, linear)
_REPOST_PREFIX_RE = re.compile(
    r"^(?:\s*(?:【(?:转载|转发|转|速递|快讯|热点|资讯)】|\[(?:转载|转发|转|速递|快讯)\]"
    r"|（(?:转载|转发|转)）|\((?:转载|转发|转)\)|(?:转载|转发)\s*[:：]|转自[^\s:：]{1,20}\s*[:：]?))+"
)
_TITLE_SITE_SUFFIX_RE = re.compile(r"\s*(?:[-_|—–])\s*[^-_|—–\s]{1,20}(?:网|号|资讯|新闻|博客|专栏|媒体|客户端|平台)?$")
_NON_WORD_ZH_RE = re.compile(r"[^\w\u4e00-\u9fff]+")

# 5. Authority signal extraction regexes (bounded, linear; supports spaces & Chinese numerals)
_ISO_DATE_RE = re.compile(r"(?<!\d)(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?")
_DAY_MENTION_RE = re.compile(r"(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*[日号]")
_ZH_DAY_MENTION_RE = re.compile(r"(?:([一二三四五六七八九十]{1,2})\s*月\s*)?([一二三四五六七八九十]{1,3})\s*[日号]")
_CLAUSE_RE = re.compile(r"第\s*([0-9一二三四五六七八九十百]{1,5})\s*[条款项]")
_SUPERSEDE_RE = re.compile(
    r"(?:调为|调整为|改为|变更[为至]|顺延[为至]|原日期作废|原通知废止|原公告废止|原规定废止|废止原|以本(?:公告|通知|规则)为准|补充公告|修订公告|更正公告)"
)
_TARGET_DATE_AFTER_SUPERSEDE_RE = re.compile(
    r"(?:调为|调整为|改为|变更[为至]|顺延[为至])\s*"
    r"(?:"
    r"20\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*(\d{1,2})\s*日?"
    r"|(?:(?:\d{1,2}|[一二三四五六七八九十]{1,2})\s*月\s*)?(?:(\d{1,2})|([一二三四五六七八九十]{1,3}))\s*[日号]"
    r")"
)
_CN_DIGIT_VAL = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _strip_cf_and_controls(value: str) -> str:
    cleaned = strip_null_bytes(value)
    # Strip all Unicode Cf (format/zero-width/bidi) characters and control chars
    chars = []
    for ch in cleaned:
        code = ord(ch)
        if code == 127 or (code < 32 and ch not in ("\t", "\n", "\r")):
            continue
        if unicodedata.category(ch) == "Cf":
            continue
        chars.append(" " if ch in ("\t", "\n", "\r") else ch)
    return "".join(chars)


def _clean_text(value: str, limit: int) -> str:
    cleaned = _strip_cf_and_controls(value)
    cleaned = _CONTROL_CHAR_RE.sub(" ", cleaned).strip()
    return cleaned[:limit]


def _parse_cn_int(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if 1 <= val <= 999 else None
    if s == "十":
        return 10
    if "十" in s:
        left, _, right = s.partition("十")
        tens = 1 if not left else _CN_DIGIT_VAL.get(left)
        ones = 0 if not right else _CN_DIGIT_VAL.get(right)
        if tens is None or ones is None:
            return None
        val = tens * 10 + ones
        return val if 1 <= val <= 99 else None
    if len(s) == 1 and s in _CN_DIGIT_VAL and _CN_DIGIT_VAL[s] >= 1:
        return _CN_DIGIT_VAL[s]
    return None


def _normalize_domain(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AiError("域名列表项必须为字符串", "invalid_request", 400)
    candidate = unicodedata.normalize("NFKC", _strip_cf_and_controls(raw)).strip().lower()
    if not candidate or len(candidate) > 253:
        raise AiError("域名格式无效", "invalid_request", 400)
    if any(ch in candidate for ch in ("/", ":", "?", "#", "@", "\\", " ", "\t", "\r", "\n")):
        raise AiError(f"仅允许填写公网域名（不含协议、路径或端口）：{candidate[:60]}", "invalid_request", 400)
    if candidate.startswith("*."):
        candidate = candidate[2:]
    candidate = candidate.strip(".")
    if not candidate or "." not in candidate or len(candidate) > 253:
        raise AiError(f"公网域名格式无效：{candidate[:60]}", "invalid_request", 400)
    try:
        candidate = candidate.encode("idna").decode("ascii").lower().strip(".")
    except UnicodeError as error:
        raise AiError("公网域名编码无效", "invalid_request", 400) from error
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        pass
    else:
        raise AiError("研究计划域名不允许使用 IP 地址", "invalid_request", 400)
    if candidate == "localhost" or candidate.endswith(_FORBIDDEN_INTERNAL_DOMAIN_SUFFIXES):
        raise AiError("研究计划域名不允许包含本机或内网保留后缀", "invalid_request", 400)
    labels = candidate.split(".")
    if any(not _DNS_LABEL_RE.fullmatch(label) for label in labels):
        raise AiError(f"公网域名格式无效：{candidate[:60]}", "invalid_request", 400)
    if labels[-1].isdigit():
        raise AiError("研究计划域名顶级标签无效", "invalid_request", 400)
    return candidate


def _normalize_domain_list(raw: Any, field_name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_DOMAIN_LIST_ITEMS:
        raise AiError(f"{field_name} 须为不超过 {MAX_DOMAIN_LIST_ITEMS} 个域名的列表", "invalid_request", 400)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        dom = _normalize_domain(item)
        if dom not in seen:
            seen.add(dom)
            out.append(dom)
    return out


def _raise_egress_forbidden() -> None:
    err = AiError(
        "公网检索词包含企业内部经营数据或内部敏感标识，已拦截外发；请剥离内部数字与内部标识后仅检索公开信息",
        "public_query_internal_data_forbidden",
        403,
    )
    err.pre_dispatch = True
    raise err


def _is_concrete_zh_number(num_str: str) -> bool:
    if not num_str or len(num_str) < 2:
        return False
    if num_str[0] not in _ZH_CARDINAL_CHARS:
        return False
    return any(c in _ZH_MAGNITUDE_CHARS for c in num_str) or sum(1 for c in num_str if c in _ZH_PLAIN_DIGITS) >= 2


def _has_chinese_operating_number(compact_lower: str, trigger_tokens: tuple[str, ...]) -> bool:
    if _ZH_PERCENT_RE.search(compact_lower):
        return True
    if _ZH_NUM_WITH_UNIT_RE.search(compact_lower):
        return True
    for tok in trigger_tokens:
        start = 0
        while True:
            idx = compact_lower.find(tok, start)
            if idx == -1:
                break
            # Metric before Chinese numeral (e.g. 采购单价大约三百二 / 货品成本:人民币三百二)
            tail = compact_lower[idx + len(tok) : idx + len(tok) + 18]
            m_after = _ZH_AFTER_METRIC_RE.match(tail)
            if m_after and _is_concrete_zh_number(m_after.group(1)):
                return True
            # Chinese numeral before metric (e.g. 三百二采购单价)
            head = compact_lower[max(0, idx - 18) : idx]
            m_before = _ZH_BEFORE_METRIC_RE.search(head)
            if m_before and _is_concrete_zh_number(m_before.group(1)):
                return True
            start = idx + len(tok)
    return False


def _mask_non_operating_tokens(text_value: str) -> str:
    masked = text_value
    for pat in _NON_OPERATING_TOKEN_REGEXES:
        masked = pat.sub(" ", masked)
    return masked


def _strip_url_archive_dates(path_value: str) -> str:
    cleaned = path_value
    for pat in _URL_ARCHIVE_PATH_REGEXES:
        cleaned = pat.sub("/", cleaned)
    return cleaned


def _scan_egress_text(sample: str) -> None:
    normalized = unicodedata.normalize("NFKC", _strip_cf_and_controls(sample))[:MAX_SCAN_CHARS]
    lowered = normalized.lower()
    compact = re.sub(r"\s+", "", normalized)
    compact_lower = compact.lower()

    for view in (lowered, compact_lower):
        for tok in _INTERNAL_LITERAL_TOKENS:
            if tok in view:
                _raise_egress_forbidden()

    for view in (normalized, compact):
        for pattern in _INTERNAL_ID_REGEXES:
            if pattern.search(view):
                _raise_egress_forbidden()

    has_strict_ledger = any(tok in compact_lower for tok in _STRICT_LEDGER_METRIC_TOKENS)
    has_self_store = any(tok in compact_lower for tok in _SELF_STORE_TOKENS)
    has_ledger_ctx = any(tok in compact_lower for tok in _LEDGER_CONTEXT_TOKENS)
    has_margin_word = any(tok in compact_lower for tok in _MARGIN_TOKENS)

    # Mask explicit calendar dates, quarters, statutory clauses, rankings, and standard numbers
    # before checking for operating numeric values (bare 4-digit numbers like "采购单价 2000" stay unmasked!).
    masked_norm = _mask_non_operating_tokens(normalized)
    operating_numbers = _NUMBER_RE.findall(masked_norm)
    masked_compact_lower = re.sub(r"\s+", "", masked_norm).lower()
    zh_triggers = _STRICT_LEDGER_METRIC_TOKENS + _SELF_STORE_TOKENS + _MARGIN_TOKENS
    has_zh_num = _has_chinese_operating_number(masked_compact_lower, zh_triggers)

    # Internal financial metrics + concrete operating number (or Chinese operating number) -> forbidden
    if has_strict_ledger and (operating_numbers or has_zh_num):
        _raise_egress_forbidden()
    # Self/store reference + concrete operating number (or internal ledger metric) -> forbidden
    if has_self_store and (operating_numbers or has_zh_num or has_strict_ledger or has_ledger_ctx):
        _raise_egress_forbidden()
    # Explicit margin word + concrete operating number -> forbidden
    if has_margin_word and (operating_numbers or has_zh_num):
        _raise_egress_forbidden()


def _iter_decoded_variants(raw: str) -> list[str]:
    variants = [raw]
    current = raw
    for _ in range(4):
        decoded = unquote_plus(current)[:MAX_SCAN_CHARS]
        if decoded == current:
            break
        variants.append(decoded)
        current = decoded
    return variants


def check_public_query_egress_safety(query_or_url: str) -> None:
    """Reject public search queries or fetch URLs containing internal business
    ledger figures or internal system/store/order identifiers before outbound dispatch.
    """
    if not isinstance(query_or_url, str) or not query_or_url.strip():
        return
    raw = strip_null_bytes(query_or_url)[:MAX_SCAN_CHARS]
    normalized_raw = unicodedata.normalize("NFKC", _strip_cf_and_controls(raw))[:MAX_SCAN_CHARS].strip()
    if normalized_raw.startswith(("http://", "https://")) and not re.search(r"\s", normalized_raw):
        host = _extract_host(normalized_raw)
        if host in {"localhost", "127.0.0.1"} or host.endswith((".local", ".internal", ".localhost")):
            _raise_egress_forbidden()
        _scan_egress_text(host)
        parts = urlsplit(normalized_raw)
        raw_path = (parts.path or "")[:MAX_SCAN_CHARS]
        raw_query = (parts.query or "")[:MAX_SCAN_CHARS]
        # Strip standard public date archive segments ONLY on URL path; query string stays strictly scanned.
        cleaned_paths = [_strip_url_archive_dates(v) for v in _iter_decoded_variants(raw_path)] if raw_path else [""]
        decoded_queries = _iter_decoded_variants(raw_query) if raw_query else [""]
        for cp in cleaned_paths:
            if cp.strip():
                _scan_egress_text(cp)
        for dq in decoded_queries:
            if dq.strip():
                _scan_egress_text(dq)
        combined = f"{host} {cleaned_paths[-1]} {decoded_queries[-1]}".strip()
        if combined:
            _scan_egress_text(combined)
        return
    for variant in _iter_decoded_variants(raw):
        _scan_egress_text(variant)


def check_public_query_egress_safety_bool(query_or_url: str) -> bool:
    """Boolean wrapper for per-hop fetch validators (never raises)."""
    try:
        check_public_query_egress_safety(query_or_url)
    except AiError:
        return False
    return True


def normalize_research_plan(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize the optional operation-frozen researchPlan dict."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise AiError("researchPlan 必须为 JSON 对象", "invalid_request", 400)
    allowed = {
        "topicScope",
        "allowedDomains",
        "blockedDomains",
        "officialOnly",
        "preferOfficialPrimary",
        "markSnippetOnly",
        "maxSearchCalls",
    }
    fields(raw, allowed)

    raw_scope = raw.get("topicScope", "")
    if raw_scope is None:
        raw_scope = ""
    if not isinstance(raw_scope, str):
        raise AiError("researchPlan.topicScope 必须为字符串", "invalid_request", 400)
    topic_scope = _clean_text(raw_scope, MAX_TOPIC_SCOPE_CHARS + 1)
    if len(topic_scope) > MAX_TOPIC_SCOPE_CHARS:
        raise AiError(f"researchPlan.topicScope 不能超过 {MAX_TOPIC_SCOPE_CHARS} 字", "invalid_request", 400)
    if topic_scope:
        check_public_query_egress_safety(topic_scope)

    allowed_domains = _normalize_domain_list(raw.get("allowedDomains"), "allowedDomains")
    blocked_domains = _normalize_domain_list(raw.get("blockedDomains"), "blockedDomains")

    official_only = raw.get("officialOnly", False)
    prefer_official = raw.get("preferOfficialPrimary", True)
    mark_snippet_only = raw.get("markSnippetOnly", True)
    for fname, val in (
        ("officialOnly", official_only),
        ("preferOfficialPrimary", prefer_official),
        ("markSnippetOnly", mark_snippet_only),
    ):
        if type(val) is not bool:
            raise AiError(f"researchPlan.{fname} 必须为布尔值", "invalid_request", 400)

    max_calls = raw.get("maxSearchCalls", DEFAULT_MAX_SEARCH_CALLS)
    if type(max_calls) is not int or not (MAX_SEARCH_CALLS_MIN <= max_calls <= MAX_SEARCH_CALLS_MAX):
        raise AiError(
            f"researchPlan.maxSearchCalls 必须为 {MAX_SEARCH_CALLS_MIN}–{MAX_SEARCH_CALLS_MAX} 的整数",
            "invalid_request",
            400,
        )

    return {
        "topicScope": topic_scope,
        "allowedDomains": allowed_domains,
        "blockedDomains": blocked_domains,
        "officialOnly": official_only,
        "preferOfficialPrimary": prefer_official,
        "markSnippetOnly": mark_snippet_only,
        "maxSearchCalls": max_calls,
    }


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _extract_host(url: str) -> str:
    """Fail-closed NFKC + IDNA/Punycode host extraction."""
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        parts = urlsplit(url.strip())
        raw_host = parts.hostname or ""
        if not raw_host:
            return ""
        nfkc_host = unicodedata.normalize("NFKC", _strip_cf_and_controls(raw_host)).strip().rstrip(".")
        if not nfkc_host or any(ch in nfkc_host for ch in ("/", " ", "@", ":", "?", "#", "\\")):
            return ""
        ascii_host = nfkc_host.encode("idna").decode("ascii").lower().rstrip(".")
        if not ascii_host or len(ascii_host) > 253:
            return ""
        return ascii_host
    except (ValueError, UnicodeError):
        return ""


def is_known_repost_domain(host: str) -> bool:
    if not host:
        return False
    return any(_host_matches(host, d) for d in _KNOWN_REPOST_DOMAINS) or host.startswith(("repost.", "mirror."))


def is_official_primary_domain(host: str) -> bool:
    """Strict root/TLD-anchored official primary domain verification.

    Never grants authority based on an untrusted subdomain prefix such as
    `gov.cn.evil.com`, `official.evil.com`, or `rule.evil.com`.
    """
    if not host or is_known_repost_domain(host):
        return False
    if any(host.endswith(suf) for suf in _OFFICIAL_SUFFIXES):
        return True
    if _GOV_CCTLD_RE.search(host):
        return True
    if any(_host_matches(host, dom) for dom in _OFFICIAL_EXACT_OR_ROOT_DOMAINS):
        return True
    return False


def is_domain_allowed(url: str, research_plan: dict[str, Any] | None) -> bool:
    """Enforce blockedDomains, allowedDomains, and officialOnly constraints."""
    if not research_plan:
        return True
    host = _extract_host(url)
    if not host:
        return False
    blocked = research_plan.get("blockedDomains") or []
    if any(_host_matches(host, d) for d in blocked):
        return False
    allowed = research_plan.get("allowedDomains") or []
    if allowed and not any(_host_matches(host, d) for d in allowed):
        return False
    if research_plan.get("officialOnly"):
        if is_official_primary_domain(host):
            return True
        if allowed and any(_host_matches(host, d) for d in allowed) and not is_known_repost_domain(host):
            return True
        return False
    return True


def _normalize_title_for_dedup(title: str) -> tuple[str, bool]:
    raw = _clean_text(title or "", 300)
    has_repost_prefix = bool(_REPOST_PREFIX_RE.match(raw))
    stripped = _REPOST_PREFIX_RE.sub("", raw).strip()
    candidate = _TITLE_SITE_SUFFIX_RE.sub("", stripped).strip()
    if len(candidate) >= 6:
        stripped = candidate
    norm = _NON_WORD_ZH_RE.sub("", stripped.lower())
    return norm, has_repost_prefix


def _char_ngrams(text_value: str, n: int = 3) -> set[str]:
    clean = _NON_WORD_ZH_RE.sub("", (text_value or "").lower())[:400]
    if len(clean) < n:
        return {clean} if clean else set()
    return {clean[i : i + n] for i in range(len(clean) - n + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


def _normalize_clause(raw_num: str) -> str:
    parsed = _parse_cn_int(raw_num)
    if parsed is not None:
        return f"第{parsed}条"
    return f"第{raw_num.strip()}条"


def extract_document_authority_signals(url: str, title: str, body_text: str) -> dict[str, Any]:
    """Extract release/revision dates, clause numbers, and superseding declarations."""
    host = _extract_host(url)
    _, has_repost_prefix = _normalize_title_for_dedup(title)
    is_repost = has_repost_prefix or is_known_repost_domain(host)
    is_official = is_official_primary_domain(host) and not has_repost_prefix

    sample = _clean_text(f"{title or ''}\n{body_text or ''}", MAX_BODY_SCAN_CHARS)

    iso_dates: list[str] = []
    for y, mo, d in _ISO_DATE_RE.findall(sample):
        try:
            mo_i, d_i = int(mo), int(d)
            if 1 <= mo_i <= 12 and 1 <= d_i <= 31:
                iso = f"{y}-{mo_i:02d}-{d_i:02d}"
                if iso not in iso_dates:
                    iso_dates.append(iso)
        except ValueError:
            continue
    iso_dates.sort()
    latest_date = iso_dates[-1] if iso_dates else None

    day_mentions: list[str] = []
    for mo, d in _DAY_MENTION_RE.findall(sample):
        try:
            d_i = int(d)
            if not (1 <= d_i <= 31):
                continue
            token = f"{int(mo)}月{d_i}日" if mo and 1 <= int(mo) <= 12 else f"{d_i}日"
            if token not in day_mentions:
                day_mentions.append(token)
        except ValueError:
            continue

    for zh_mo, zh_d in _ZH_DAY_MENTION_RE.findall(sample):
        d_i = _parse_cn_int(zh_d)
        if d_i is None or not (1 <= d_i <= 31):
            continue
        mo_i = _parse_cn_int(zh_mo) if zh_mo else None
        token = f"{mo_i}月{d_i}日" if mo_i and 1 <= mo_i <= 12 else f"{d_i}日"
        if token not in day_mentions:
            day_mentions.append(token)

    clauses: list[str] = []
    clause_spans: list[tuple[int, str]] = []
    for m_clause in _CLAUSE_RE.finditer(sample):
        norm_clause = _normalize_clause(m_clause.group(1))
        clause_spans.append((m_clause.start(), norm_clause))
        if norm_clause not in clauses:
            clauses.append(norm_clause)

    sup_match = _SUPERSEDE_RE.search(sample)
    supersedes_prior = sup_match is not None

    effective_target_day = ""
    target_m = _TARGET_DATE_AFTER_SUPERSEDE_RE.search(sample)
    if target_m:
        day_num = _parse_cn_int(target_m.group(1) or target_m.group(2) or target_m.group(3) or "")
        if day_num is not None and 1 <= day_num <= 31:
            effective_target_day = f"{day_num}日"

    governing_clause = ""
    if clause_spans:
        anchor_match = target_m if target_m is not None else sup_match
        if anchor_match is not None:
            prior = [c for pos, c in clause_spans if pos <= anchor_match.start()]
            governing_clause = prior[-1] if prior else clauses[0]
        else:
            governing_clause = clauses[0]

    revision_excerpt = ""
    if sup_match is not None:
        start = max(0, sup_match.start() - 40)
        end = min(len(sample), sup_match.end() + 80)
        revision_excerpt = sample[start:end].strip()[:180]
    elif clauses:
        first_clause = _CLAUSE_RE.search(sample)
        if first_clause:
            start = max(0, first_clause.start() - 10)
            end = min(len(sample), first_clause.end() + 100)
            revision_excerpt = sample[start:end].strip()[:180]

    return {
        "host": host,
        "isOfficialPrimary": is_official,
        "isRepost": is_repost,
        "publishedOrRevisedDates": iso_dates[-6:],
        "latestDate": latest_date,
        "effectiveDayMentions": day_mentions[:8],
        "effectiveTargetDay": effective_target_day,
        "clauseNumbers": clauses[:6],
        "governingClause": governing_clause,
        "supersedesPrior": supersedes_prior,
        "revisionExcerpt": revision_excerpt,
    }


def _day_skeleton(signals: dict[str, Any]) -> set[str]:
    days = set()
    for token in signals.get("effectiveDayMentions") or []:
        if "月" in token:
            days.add(token.split("月", 1)[1])
        else:
            days.add(token)
    return days


def _are_syndicated_duplicates(a: dict[str, Any], b: dict[str, Any]) -> bool:
    days_a, days_b = a["_days"], b["_days"]
    if days_a and days_b and days_a != days_b and not (days_a & days_b):
        return False
    # Never merge a superseding notice with a non-superseding repost carrying different days
    if a["_signals"]["supersedesPrior"] != b["_signals"]["supersedesPrior"] and days_a != days_b:
        return False
    if a["_title_norm"] and b["_title_norm"] and len(a["_title_norm"]) >= 6 and len(b["_title_norm"]) >= 6:
        if a["_title_norm"] == b["_title_norm"]:
            return True
        if _jaccard(a["_title_grams"], b["_title_grams"]) >= 0.72:
            return True
    if a["_body_grams"] and b["_body_grams"]:
        if _jaccard(a["_body_grams"], b["_body_grams"]) >= 0.62:
            return True
    return False


def _authority_rank_key(meta: dict[str, Any], *, prefer_official_primary: bool) -> tuple[int, int, int, int, str, int]:
    sig = meta["_signals"]
    official_score = 1 if (prefer_official_primary and sig["isOfficialPrimary"]) else 0
    sub_tiebreak = 1 if (official_score and any(sig["host"].startswith(p) for p in _OFFICIAL_SUBDOMAIN_TIEBREAK_PREFIXES)) else 0
    non_repost_score = 0 if sig["isRepost"] else 1
    supersede_score = 1 if sig["supersedesPrior"] else 0
    latest_date = sig["latestDate"] or ""
    snippet_len = len(str(meta["item"].get("snippet") or ""))
    return (official_score, supersede_score, non_repost_score, sub_tiebreak, latest_date, snippet_len)


def merge_syndicated_results(
    results: list[dict[str, Any]],
    *,
    prefer_official_primary: bool = True,
) -> list[dict[str, Any]]:
    """Cluster syndicated reposts into a single entry, promoting official primary
    sources over repost aggregators so repeated reposts cannot outvote official text.
    """
    if not results:
        return []
    prepared = []
    for idx, item in enumerate(results):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "")
        url = str(item.get("url") or "")
        snippet = str(item.get("snippet") or "")
        title_norm, _ = _normalize_title_for_dedup(title)
        signals = extract_document_authority_signals(url, title, snippet)
        prepared.append({
            "idx": idx,
            "item": dict(item),
            "_title_norm": title_norm,
            "_title_grams": _char_ngrams(title_norm, 2),
            "_body_grams": _char_ngrams(f"{title_norm} {snippet}", 3) if snippet.strip() else set(),
            "_signals": signals,
            "_days": _day_skeleton(signals),
        })

    clusters: list[list[dict[str, Any]]] = []
    for entry in prepared:
        matched_cluster = None
        for cluster in clusters:
            if any(_are_syndicated_duplicates(entry, member) for member in cluster):
                matched_cluster = cluster
                break
        if matched_cluster is not None:
            matched_cluster.append(entry)
        else:
            clusters.append([entry])

    merged: list[tuple[tuple[int, int, int, int, str, int], int, dict[str, Any]]] = []
    for cluster in clusters:
        cluster_sorted = sorted(
            cluster,
            key=lambda e: (_authority_rank_key(e, prefer_official_primary=prefer_official_primary), -e["idx"]),
            reverse=True,
        )
        winner = cluster_sorted[0]
        repost_urls = [
            str(e["item"].get("url") or "")
            for e in cluster_sorted[1:]
            if str(e["item"].get("url") or "") and str(e["item"].get("url") or "") != str(winner["item"].get("url") or "")
        ][:8]
        out_item = dict(winner["item"])
        out_item["isOfficialPrimary"] = bool(winner["_signals"]["isOfficialPrimary"])
        out_item["syndicationMergedCount"] = len(cluster_sorted)
        out_item["mergedRepostUrls"] = repost_urls
        first_idx = min(e["idx"] for e in cluster_sorted)
        merged.append((_authority_rank_key(winner, prefer_official_primary=prefer_official_primary), first_idx, out_item))

    if prefer_official_primary:
        merged.sort(key=lambda row: (row[0][0], row[0][1], row[0][2], row[0][3], -row[1]), reverse=True)
    else:
        merged.sort(key=lambda row: row[1])
    return [row[2] for row in merged]


def resolve_source_conflicts(sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically arbitrate conflicting web sources (Benchmark #15):
    latest official primary full-text with superseding clause ALWAYS beats
    arbitrary numbers of older syndicated reposts/snippets.
    """
    if not isinstance(sources, list) or not sources:
        return {
            "hasConflict": False,
            "authoritativeSourceUrl": "",
            "authoritativeSourceTitle": "",
            "authoritativeReadStatus": "snippet_only",
            "effectiveConclusionHint": "",
            "winningClause": "",
            "supersededSources": [],
            "resolutionRule": "no_conflict",
            "mustDiscloseSnippetOnly": [],
        }

    analyzed = []
    must_disclose_snippet: list[str] = []
    for idx, src in enumerate(sources):
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or "")
        title = str(src.get("title") or "")
        body = str(src.get("text") if src.get("text") is not None else (src.get("snippet") or ""))
        read_status = str(src.get("readStatus") or ("full_text_verified" if src.get("text") is not None else "snippet_only"))
        if read_status != "full_text_verified" and url:
            must_disclose_snippet.append(url)
        signals = src.get("authoritySignals") if isinstance(src.get("authoritySignals"), dict) else None
        if signals is None:
            signals = extract_document_authority_signals(url, title, body)
        is_official = bool(src.get("isOfficialPrimary", signals.get("isOfficialPrimary", False)))
        is_repost = bool(signals.get("isRepost", False)) and not is_official
        supersedes = bool(signals.get("supersedesPrior", False))
        clauses = list(signals.get("clauseNumbers") or [])
        governing_clause = str(signals.get("governingClause") or (clauses[0] if clauses else ""))
        latest_date = str(src.get("publishedDate") or signals.get("latestDate") or "")
        effective_target_day = str(signals.get("effectiveTargetDay") or "")

        # Authority score deliberately ignores syndicationMergedCount (no repost majority vote).
        score = (
            (200 if read_status == "full_text_verified" else 0)
            + (150 if is_official else 0)
            + (120 if supersedes else 0)
            + (40 if clauses else 0)
            + (50 if not is_repost else 0)
        )
        analyzed.append({
            "idx": idx,
            "url": url,
            "title": title,
            "readStatus": read_status,
            "isOfficial": is_official,
            "isRepost": is_repost,
            "supersedes": supersedes,
            "clauses": clauses,
            "governingClause": governing_clause,
            "latestDate": latest_date,
            "days": _day_skeleton(signals),
            "effectiveTargetDay": effective_target_day,
            "excerpt": str(signals.get("revisionExcerpt") or body[:160]).strip(),
            "score": score,
        })

    if not analyzed:
        return {
            "hasConflict": False,
            "authoritativeSourceUrl": "",
            "authoritativeSourceTitle": "",
            "authoritativeReadStatus": "snippet_only",
            "effectiveConclusionHint": "",
            "winningClause": "",
            "supersededSources": [],
            "resolutionRule": "no_conflict",
            "mustDiscloseSnippetOnly": must_disclose_snippet,
        }

    ranked = sorted(analyzed, key=lambda item: (item["score"], item["latestDate"], -item["idx"]), reverse=True)
    winner = ranked[0]
    others = ranked[1:]

    other_day_sets = [item["days"] for item in others if item["days"]]
    all_day_sets = ([winner["days"]] if winner["days"] else []) + other_day_sets
    distinct_days = set().union(*all_day_sets) if all_day_sets else set()
    # P1-4 + P2-4: Compare others directly against winner["days"] (no index shift if winner["days"] is empty).
    has_day_divergence = (
        len(distinct_days) >= 2
        and bool(other_day_sets)
        and (
            (bool(winner["days"]) and any(ds != winner["days"] for ds in other_day_sets))
            or (not winner["days"] and len({frozenset(ds) for ds in other_day_sets}) >= 2)
        )
    )
    has_conflict = bool(others) and (winner["supersedes"] or has_day_divergence)

    superseded_sources = []
    if has_conflict:
        for other in others:
            if other["days"] and winner["days"] and other["days"] == winner["days"] and not winner["supersedes"]:
                continue
            reason = (
                "旧转载/聚合摘要，已被最新官方一手原文条款替代"
                if (winner["isOfficial"] and (other["isRepost"] or other["readStatus"] != "full_text_verified"))
                else "早于或弱于最新权威一手原文来源"
            )
            superseded_sources.append({
                "url": other["url"],
                "title": other["title"][:160],
                "readStatus": other["readStatus"],
                "reason": reason,
            })

    if not has_conflict:
        rule = "no_conflict"
    elif winner["isOfficial"] and (winner["supersedes"] or any(o["isRepost"] for o in others)):
        rule = "latest_official_primary_supersedes_reposts"
    elif winner["readStatus"] == "full_text_verified" and any(o["readStatus"] != "full_text_verified" for o in others):
        rule = "full_text_supersedes_snippet"
    else:
        rule = "official_primary_preferred"

    winning_clause = winner["governingClause"] or (winner["clauses"][0] if winner["clauses"] else "")
    hint_parts = []
    if winner["isOfficial"]:
        hint_parts.append("以最新官方一手原文为准")
    elif winner["readStatus"] == "full_text_verified":
        hint_parts.append("以已读一手原文正文为准")
    if winning_clause:
        hint_parts.append(f"依据{winning_clause}")
    if winner["effectiveTargetDay"]:
        hint_parts.append(f"最新生效日期为{winner['effectiveTargetDay']}")
    if winner["excerpt"]:
        hint_parts.append(winner["excerpt"][:140])
    conclusion_hint = "；".join(hint_parts)

    return {
        "hasConflict": has_conflict,
        "authoritativeSourceUrl": winner["url"],
        "authoritativeSourceTitle": winner["title"][:200],
        "authoritativeReadStatus": winner["readStatus"],
        "effectiveConclusionHint": conclusion_hint,
        "winningClause": winning_clause,
        "supersededSources": superseded_sources[:8],
        "resolutionRule": rule,
        "mustDiscloseSnippetOnly": must_disclose_snippet[:12],
    }


def format_research_plan_hint(research_plan: dict[str, Any] | None) -> str:
    """Render deterministic system-prompt instructions for public research governance."""
    base = (
        "【受控联网研究治理铁律】"
        "1) 严禁将企业内部经营数字（净销售额、毛利率、货品成本、结算价、保本ROI、库存货值等）"
        "或内部系统表名/字段名/会话单号/仓店标识拼入任何公网搜索词或抓取网址；"
        "2) 未调用 web_fetch 读到一手原文正文、仅凭 web_search 摘要引用的信息，必须在结论中显式标注【仅见摘要】；"
        "3) 遇多篇旧转载与最新官方一手原文冲突时，严格采信最新官方原文并注明具体条款号（如第2条），绝不按转载篇数少数服从多数。"
    )
    if not research_plan:
        return base
    parts = [base]
    if research_plan.get("topicScope"):
        parts.append(f"本轮研究主题范围：{research_plan['topicScope']}。")
    if research_plan.get("allowedDomains"):
        parts.append("允许域名范围：" + ", ".join(research_plan["allowedDomains"]) + "。")
    if research_plan.get("blockedDomains"):
        parts.append("屏蔽域名范围：" + ", ".join(research_plan["blockedDomains"]) + "。")
    if research_plan.get("officialOnly"):
        parts.append("已开启「仅采信官方/监管/标准权威来源（officialOnly=true）」。")
    if research_plan.get("maxSearchCalls"):
        parts.append(f"本轮最多允许发起 {research_plan['maxSearchCalls']} 次 web_search。")
    return " ".join(parts)
