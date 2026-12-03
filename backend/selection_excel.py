from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
from math import isfinite
from tempfile import SpooledTemporaryFile
from time import monotonic
from urllib.parse import urlsplit

import requests
import xlsxwriter
from PIL import Image, ImageOps, UnidentifiedImageError

from .selection_export import _number, _object, _record


EXCEL_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
IMAGE_HOSTS = frozenset({"m.media-amazon.com", "images-na.ssl-images-amazon.com",
                         "images-eu.ssl-images-amazon.com", "images-fe.ssl-images-amazon.com",
                         "ecx.images-amazon.com", "images.amazon.com"})
MAX_IMAGE_BYTES = 3 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
IMAGE_BUDGET = 45
IMAGE_SIZE = 74
HEADER_ROW = 3


def _trusted_image_url(value):
    if not isinstance(value, str) or len(value) > 1024:
        return False
    try:
        url = urlsplit(value)
        return (url.scheme == "https" and url.hostname in IMAGE_HOSTS and url.port in (None, 443)
                and url.username is None and url.password is None and url.path.startswith("/images/I/"))
    except ValueError:
        return False


def _image_links(row):
    info = _object(row.get("productInfo"))
    values = (row.get("imageUrl"), info.get("imageUrl"), info.get("largeImageUrl"))
    return tuple(dict.fromkeys(value for value in values if _trusted_image_url(value)))


def _read_thumbnail(url, deadline):
    try:
        with requests.get(url, timeout=(2.5, 3), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                return None
            raw = BytesIO()
            for chunk in response.iter_content(16 * 1024):
                if monotonic() >= deadline or raw.tell() + len(chunk) > MAX_IMAGE_BYTES:
                    return None
                raw.write(chunk)
        raw.seek(0)
        with Image.open(raw, formats=("JPEG", "PNG", "WEBP", "GIF")) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                return None
            thumb = ImageOps.exif_transpose(image).convert("RGBA")
            thumb.thumbnail((IMAGE_SIZE, IMAGE_SIZE), Image.Resampling.LANCZOS)
            tile = Image.new("RGB", (IMAGE_SIZE, IMAGE_SIZE), "white")
            tile.paste(thumb, ((IMAGE_SIZE - thumb.width) // 2, (IMAGE_SIZE - thumb.height) // 2), thumb)
            result = BytesIO()
            tile.save(result, format="JPEG", quality=82)
            return result.getvalue()
    except (requests.RequestException, OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return None


def _thumbnail(links, deadline):
    for url in links:
        if monotonic() >= deadline:
            break
        if image := _read_thumbnail(url, deadline):
            return image
    return None


def _collect_thumbnails(rows):
    refs = [_image_links(row) for row in rows]
    unique = dict.fromkeys(ref for ref in refs if ref)
    if not unique:
        return refs, {}
    deadline = monotonic() + IMAGE_BUDGET
    pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="selection-images")
    try:
        pending = {pool.submit(_thumbnail, links, deadline): links for links in unique}
        done, _ = wait(pending, timeout=max(0, deadline - monotonic()))
        return refs, {pending[task]: image for task in done if (image := task.result()) is not None}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _excel_date(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if result.year < 1900:
        return None
    return result.astimezone(timezone.utc).replace(tzinfo=None) if result.tzinfo is not None else result


def _formats(book):
    base = {"font_name": "Microsoft YaHei", "font_size": 10, "font_color": "#192A26", "valign": "vcenter"}
    formats = {
        "title": book.add_format({**base, "font_size": 16, "bold": True, "font_color": "#FFFFFF", "bg_color": "#1C3834"}),
        "subtitle": book.add_format({**base, "font_color": "#485C55", "bg_color": "#E9EFEC"}),
        "header": book.add_format({**base, "bold": True, "font_color": "#FFFFFF", "bg_color": "#285F4B",
                                   "text_wrap": True, "border": 1, "border_color": "#345D52"}),
    }
    kinds = {"text": {"text_wrap": True}, "asset": {"align": "center"},
             "link": {"font_color": "#285F4B", "underline": True}, "count": {"num_format": "#,##0"},
             "decimal": {"num_format": "#,##0.00"}, "percent": {"num_format": "0.00%"},
             "date": {"num_format": "yyyy-mm-dd", "align": "center"},
             "datetime": {"num_format": "yyyy-mm-dd hh:mm", "align": "center"}}
    for band, color in enumerate(("#FFFFFF", "#F2F5F3")):
        for kind, attributes in kinds.items():
            formats[kind, band] = book.add_format({**base, "bg_color": color, "bottom": 1,
                                                  "bottom_color": "#D8E2DD", **attributes})
    return formats


def _width(label):
    return {"商品图片": 12, "ASIN": 15, "站点": 9, "商品标题": 57, "品牌": 24, "卖家名称": 26,
            "币种": 9, "亚马逊前台类目路径": 42, "来源批次筛选类目": 40, "收录来源批次": 31,
            "出现批次": 31, "BSR 所属大类": 23, "BSR 所属小类": 26}.get(label, 20 if len(label) > 7 else 16)


def _prepare_sheet(sheet, headers, title, note, formats, frozen_columns):
    sheet.hide_gridlines(2)
    sheet.set_zoom(90)
    sheet.set_tab_color("#285F4B")
    sheet.set_row(0, 29)
    sheet.set_row(1, 24)
    sheet.set_row(2, 6)
    sheet.set_row(HEADER_ROW, 31)
    end = min(6, len(headers) - 1)
    sheet.merge_range(0, 0, 0, end, title, formats["title"])
    sheet.merge_range(1, 0, 1, end, note, formats["subtitle"])
    for index, label in enumerate(headers):
        sheet.set_column(index, index, _width(label))
        sheet.write_string(HEADER_ROW, index, label, formats["header"])
    sheet.freeze_panes(HEADER_ROW + 1, frozen_columns)


def _write_value(sheet, index, column, label, value, formats, band):
    if isinstance(value, (int, float, Decimal)) and isfinite(float(value)):
        fmt = "decimal" if label in {"价格", "星级"} else "count"
        sheet.write_number(index, column, float(value), formats[fmt, band])
        return
    if isinstance(value, str) and value:
        if label.endswith("占比") and value.endswith("%"):
            sheet.write_number(index, column, float(value[:-1]) / 100, formats["percent", band])
        elif (label.endswith("日期") or label.endswith("（UTC）")) and (date := _excel_date(value)) is not None:
            sheet.write_datetime(index, column, date, formats[("date" if len(value) == 10 else "datetime"), band])
        elif label.endswith("链接"):
            sheet.write_url(index, column, value, formats["link", band], "打开链接")
        else:
            sheet.write_string(index, column, value, formats["text", band])
        return
    sheet.write_blank(index, column, None, formats["text", band])


def _finish_sheet(sheet, row_count, width):
    sheet.autofilter(HEADER_ROW, 0, HEADER_ROW + row_count, width - 1)
    sheet.repeat_rows(HEADER_ROW)


def make_selection_xlsx(rows):
    refs, thumbnails = _collect_thumbnails(rows)
    base_headers = list(_record({}))
    detail_start = base_headers.index("分位置得分状态")
    outgoing_links = [label for label in base_headers[:detail_start] if label.endswith("链接")]
    headers = ["商品图片", "ASIN", "商品标题", *[label for label in base_headers[:detail_start]
                                             if label not in {"ASIN", "商品标题", *outgoing_links}], *outgoing_links]
    detail_headers = ["站点", "ASIN", "商品标题", *base_headers[detail_start:]]
    bsr_headers = ["站点", "ASIN", "商品标题", "BSR 所属小类", "小类 BSR", "小类 BSR 数据日期", "节点 ID"]
    image_count = sum(ref in thumbnails for ref in refs)
    output = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        with xlsxwriter.Workbook(output, {"constant_memory": True, "strings_to_formulas": False,
                                          "strings_to_urls": False}) as book:
            book.set_properties({"title": "崇伍科技 · 西柚选品结果集"})
            formats = _formats(book)
            main = book.add_worksheet("选品结果")
            _prepare_sheet(main, headers, "崇伍科技 · 西柚选品结果集",
                           f"符合导出条件 {len(rows):,} 件 · 已嵌入图片 {image_count:,} 张", formats, 3)
            detail = breakdown = None
            detail_count = rank_count = 0
            for offset, (row, ref) in enumerate(zip(rows, refs)):
                index = HEADER_ROW + 1 + offset
                fields = _record(row)
                image = thumbnails.get(ref)
                main.set_row(index, 62 if image else 38)
                band = offset % 2
                main.write_blank(index, 0, None, formats["asset", band])
                if image:
                    main.insert_image(index, 0, "thumbnail.jpg", {"image_data": BytesIO(image), "x_offset": 7,
                                      "y_offset": 4, "object_position": 4,
                                      "description": f"商品图片 {fields.get('ASIN') or ''}"})
                elif fields["商品图片链接"]:
                    main.write_url(index, 0, fields["商品图片链接"], formats["link", band], "图片链接")
                for col, label in enumerate(headers[1:], start=1):
                    _write_value(main, index, col, label, fields[label], formats, band)
                if _object(row.get("trafficDetails")).keys() & {"scores", "keywordCounts"}:
                    if detail is None:
                        detail = book.add_worksheet("分位置流量")
                        _prepare_sheet(detail, detail_headers, "分位置流量明细", "OR、AC、SP、SB 和 SBV", formats, 3)
                    detail.set_row(HEADER_ROW + 1 + detail_count, 36)
                    for col, label in enumerate(detail_headers):
                        _write_value(detail, HEADER_ROW + 1 + detail_count, col, label, fields[label], formats, detail_count % 2)
                    detail_count += 1
                for rank in row.get("smallBsrRanks") or ():
                    if not isinstance(rank, dict) or _number(rank.get("rank")) is None:
                        continue
                    if breakdown is None:
                        breakdown = book.add_worksheet("小类 BSR 明细")
                        _prepare_sheet(breakdown, bsr_headers, "小类 BSR 明细", "每个类目排名单独一行", formats, 3)
                    values = (fields["站点"], fields["ASIN"], fields["商品标题"], rank.get("category"),
                              _number(rank.get("rank")), rank.get("date"), rank.get("categoryId"))
                    breakdown.set_row(HEADER_ROW + 1 + rank_count, 30)
                    for col, (label, value) in enumerate(zip(bsr_headers, values)):
                        _write_value(breakdown, HEADER_ROW + 1 + rank_count, col, label, value, formats, rank_count % 2)
                    rank_count += 1
            _finish_sheet(main, len(rows), len(headers))
            if detail is not None:
                _finish_sheet(detail, detail_count, len(detail_headers))
            if breakdown is not None:
                _finish_sheet(breakdown, rank_count, len(bsr_headers))
        size = output.tell()
        output.seek(0)
        return output, size
    except BaseException:
        output.close()
        raise
