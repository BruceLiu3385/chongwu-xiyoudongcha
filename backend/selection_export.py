import csv
import math
import re
from decimal import Decimal
from io import TextIOWrapper
from tempfile import SpooledTemporaryFile
from urllib.parse import urlsplit


TRAFFIC_POSITIONS = {
    "or": "OR 自然搜索", "ac": "AC Amazon’s Choice", "sp": "SP 商品推广",
    "sb": "SB 品牌推广", "sbv": "SBV 品牌视频广告",
}
DETAIL_STATUS = {
    "available": "已取得", "partial": "部分取得", "noData": "无可用数据", "failed": "查询失败",
    "unconfirmed": "待确认", "skipped": "已跳过", "pending": "待查询",
}
CATEGORY_STATUS = {"verified": "类目路径已确认", "outside": "类目路径未匹配", "unknown": "类目路径暂无数据"}
FORMULA_PREFIX = re.compile(r"^[\s\ufeff]*[=+\-@\t\r\n＝＋－＠]")
DECIMAL_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")


def _object(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    if not isinstance(value, str):
        return ""
    return "'" + value if FORMULA_PREFIX.match(value) else value


def _number(value):
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return Decimal(str(value))
    if isinstance(value, str) and len(value) <= 64 and DECIMAL_NUMBER.fullmatch(value.strip()):
        return Decimal(value)
    return None


def _percent(value):
    number = _number(value) if not isinstance(value, Decimal) else value
    if number is None:
        return ""
    return format((Decimal(number) * 100).normalize(), "f") + "%"


def _ratio(row, key, score, total):
    ratio = _number(row.get(key))
    if ratio is not None:
        return ratio
    numerator, denominator = _number(row.get(score)), _number(row.get(total))
    return Decimal(numerator) / Decimal(denominator) if numerator is not None and denominator else None


def _web_url(*values):
    for value in values:
        if not isinstance(value, str):
            continue
        try:
            url = urlsplit(value)
        except ValueError:
            continue
        if url.scheme in ("https", "http") and url.hostname:
            return value
    return ""


def _path(nodes):
    if isinstance(nodes, str):
        return nodes
    if not isinstance(nodes, list):
        return ""
    names = []
    for node in nodes:
        if isinstance(node, dict):
            node = node.get("name") or node.get("id")
        if isinstance(node, (str, int)) and node:
            names.append(str(node))
    return " › ".join(names)


def _batches(values):
    return [_object(row) for row in values] if isinstance(values, list) else []


def _batch_names(batches):
    return "、".join(f"{row['name']}（{row['country']}）" for row in batches if row.get("name") and row.get("country"))


def _source_categories(batches):
    sources = []
    for row in batches:
        category = _object(row.get("amazonCategory"))
        path = _path(category.get("path")) or category.get("name")
        if path:
            sources.append(f"{row.get('name') or ''}：{path}")
    return "、".join(sources)


def _dates(record, label, period):
    record[f"{label}开始日期"] = period.get("startDate") or period.get("start") or ""
    record[f"{label}结束日期"] = period.get("endDate") or period.get("end") or ""


def _record(row):
    product = _object(row.get("productInfo"))
    details = _object(row.get("trafficDetails"))
    scores = _object(details.get("scores"))
    counts = _object(details.get("keywordCounts"))
    recent, previous = _object(scores.get("recent")), _object(scores.get("previous"))
    sources = _batches(row.get("batches"))
    windows = _object(row.get("windows"))
    seller = _object(product.get("seller"))

    def product_value(field):
        value = row.get(field)
        return product.get(field) if value is None else value

    fields = {
        "站点": row.get("country"),
        "ASIN": row.get("asin"),
        "商品标题": row.get("title") or product.get("title"),
        "商品图片链接": _web_url(row.get("imageUrl"), product.get("imageUrl"), product.get("largeImageUrl")),
        "亚马逊商品链接": _web_url(product.get("amazonUrl"), row.get("amazonUrl"), row.get("url")),
        "品牌": row.get("brand") or product.get("brand"),
        "上架日期": row.get("listingDate") or row.get("streetDate") or product.get("listingDate") or product.get("streetDate"),
        "配送方式": row.get("fulfillmentType") or product.get("fulfillmentType"),
        "卖家名称": row.get("sellerName") or seller.get("name"),
        "卖家 ID": row.get("sellerId") or seller.get("id"),
        "卖家店铺链接": _web_url(row.get("sellerUrl"), seller.get("url")),
        "发货方": row.get("shippedBy") or seller.get("shippedBy"),
        "卖家记录来源": {"manual": "人工核对", "sellersprite": "卖家精灵"}.get(row.get("sellerSource") or seller.get("source"), ""),
        "卖家资料状态": "已取得" if seller.get("name") or row.get("sellerName") else DETAIL_STATUS.get(seller.get("status"), ""),
        "卖家核对时间（UTC）": row.get("sellerObservedAt") or seller.get("observedAt"),
        "商品资料状态": DETAIL_STATUS.get(product.get("status"), ""),
        "价格": _number(product_value("price")),
        "币种": product_value("currency"),
        "星级": _number(product_value("stars")),
        "评分数": _number(product_value("ratings")),
        "近 30 天订单量": _number(row.get("sales")),
        "近 30 天西柚预估销量": _number(row.get("marketSales")),
        "大类 BSR": _number(row.get("bsr")),
        "BSR 所属大类": row.get("bsrCategory"),
        "BSR 数据日期": row.get("bsrDate"),
        "小类 BSR": _number(row.get("smallBsr")),
        "BSR 所属小类": row.get("smallBsrCategory"),
        "小类 BSR 数据日期": row.get("smallBsrDate"),
        "亚马逊前台类目路径": _path(row.get("amazonCategoryPath")) or _path(row.get("amazonCategoryIds")),
        "前台类目核验": CATEGORY_STATUS.get(row.get("amazonScopeStatus")),
        "收录来源批次": _batch_names(sources),
        "来源批次筛选类目": _source_categories(sources),
        "出现批次": _batch_names(_batches(row.get("batchAppearances"))),
        "加入结果集时间（UTC）": row.get("selectedAt"),
        "近 30 天自然流量得分占比": _percent(row.get("marketOrganicRatio")),
        "近 7 天自然流量得分": _number(row.get("organicScore")),
        "前 7 天自然流量得分": _number(row.get("priorOrganicScore")),
        "近 7 天广告流量得分": _number(row.get("advertising")),
        "前 7 天广告流量得分": _number(row.get("priorAdvertising")),
        "近 7 天总流量得分": _number(row.get("total")),
        "前 7 天总流量得分": _number(row.get("priorTotal")),
        "近 7 天自然流量得分占比": _percent(_ratio(row, "organicRatio", "organicScore", "total")),
        "前 7 天自然流量得分占比": _percent(_ratio(row, "priorOrganicRatio", "priorOrganicScore", "priorTotal")),
        "近 7 天广告流量得分占比": _percent(_ratio(row, "advertisingRatio", "advertising", "total")),
        "前 7 天广告流量得分占比": _percent(_ratio(row, "priorAdvertisingRatio", "priorAdvertising", "priorTotal")),
        "近 7 天自然词数": _number(row.get("organicKeywords")),
        "前 7 天自然词数": _number(row.get("priorOrganicKeywords")),
        "近 7 天广告词数": _number(row.get("adKeywords")),
        "前 7 天广告词数": _number(row.get("priorAdKeywords")),
        "两期流量查询时间（UTC）": _object(row.get("enrichment")).get("trafficAt"),
    }
    _dates(fields, "近 7 天总体流量", _object(windows.get("recent")))
    _dates(fields, "前 7 天总体流量", _object(windows.get("prior") or windows.get("previous")))
    fields.update({
        "分位置得分状态": DETAIL_STATUS.get(scores.get("status"), "未补查"),
        "分位置得分查询时间（UTC）": scores.get("queriedAt"),
        "分位置得分统计口径": {"snapshot": "与两期总体流量对齐", "fallback": "按可用日趋势确定"}.get(scores.get("windowBasis"), ""),
    })
    _dates(fields, "近 7 天分位置得分", recent)
    _dates(fields, "前 7 天分位置得分", previous)
    fields["分位置近 7 天词数状态"] = DETAIL_STATUS.get(counts.get("status"), "未补查")
    fields["分位置近 7 天词数查询时间（UTC）"] = counts.get("queriedAt")
    fields["分位置词数统计区间"] = "各位置可能不同" if counts.get("mixedPeriods") else ""
    _dates(fields, "分位置近 7 天词数", counts)
    recent_scores, prior_scores = _object(recent.get("positions")), _object(previous.get("positions"))
    word_counts, outcomes = _object(counts.get("positions")), _object(counts.get("outcomes"))
    for key, label in TRAFFIC_POSITIONS.items():
        outcome = _object(outcomes.get(key))
        count = word_counts.get(key)
        fields[f"近 7 天 {label} 得分"] = _number(recent_scores.get(key))
        fields[f"前 7 天 {label} 得分"] = _number(prior_scores.get(key))
        fields[f"近 7 天 {label} 词数"] = _number(outcome.get("count") if count is None else count)
        fields[f"{label} 词数状态"] = DETAIL_STATUS.get(outcome.get("status"), "")
        _dates(fields, f"{label} 词数", outcome)
        fields[f"{label} 词数查询时间（UTC）"] = outcome.get("queriedAt")
    return fields


def make_selection_csv(rows):
    """Write the complete export before sending response headers to the browser."""
    output = SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+b")
    try:
        text = TextIOWrapper(output, encoding="utf-8-sig", newline="")
        try:
            writer = csv.DictWriter(text, fieldnames=list(_record({})))
            writer.writeheader()
            for row in rows:
                writer.writerow({key: _text(value) if isinstance(value, str) else value for key, value in _record(row).items()})
        finally:
            text.detach()
        size = output.tell()
        output.seek(0)
        return output, size
    except BaseException:
        output.close()
        raise
