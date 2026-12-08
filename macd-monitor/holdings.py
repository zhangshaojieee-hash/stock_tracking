#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""持仓 Excel / CSV 读取模块(纯标准库, 零第三方依赖)。

持仓唯一事实源为 Excel/CSV 文件, 不新建数据库表。

K线行格式与 webui/monitor 保持一致; 本模块只做持仓台账解析与模板生成。
"""
import csv
import io
import os
import re
import zipfile
import xml.etree.ElementTree as ET

# ---------------- 字段别名容错 ----------------

FIELD_ALIASES = {
    "code": ["代码", "股票代码", "证券代码", "code", "symbol"],
    "name": ["名称", "股票名称", "name"],
    "strategy": ["策略", "周期", "持仓类型", "方案", "strategy"],
    "entry_date": ["买入日期", "买入日", "建仓日期", "entry_date"],
    "entry_price": ["成本价", "买入价", "成本", "entry_price"],
    "shares": ["持仓股数", "股数", "数量", "shares", "qty"],
    "stop_price": ["自定义止损", "止损价", "止损", "stop_price"],
    "status": ["状态", "持仓状态", "status"],
    "note": ["备注", "说明", "note"],
}

CLOSED_STATUS = {"已平仓", "已卖出", "已清仓", "closed", "sold", "平仓", "卖出"}

STRATEGY_MONTHLY = {"月", "月级", "周", "方案一", "monthly", "month", "weekly"}
STRATEGY_SHORT = {"短", "短线", "天", "日", "方案二", "short", "day", "daily"}

HOLDING_SHEETS = ["持仓", "当前持仓", "holdings", "positions"]
CLOSED_SHEET_KEYS = ["已平仓", "已卖出", "已清仓", "closed", "sold"]


# ---------------- 代码 / 日期 / 价格标准化 ----------------

def _norm_code(raw):
    """标准化为 sh/sz/bj + 6 位数字; 无法识别返回 None。"""
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if not s:
        return None
    m = re.match(r"^(SH|SZ|BJ)?\s*([0-9A-Z]+)$", s)
    prefix = (m.group(1) or "").lower() if m else ""
    digits = re.sub(r"\D", "", m.group(2)) if m else re.sub(r"\D", "", s)
    if not digits:
        return None
    digits = digits.zfill(6)[-6:]
    if not prefix:
        if digits.startswith(("60", "68", "90")):
            prefix = "sh"
        elif digits.startswith(("00", "30", "20")):
            prefix = "sz"
        elif digits.startswith(("8", "4", "92")):
            prefix = "bj"
        else:
            prefix = "sh"
    return f"{prefix}{digits}"


def _norm_strategy(raw):
    s = str(raw or "").strip().lower()
    if s in STRATEGY_SHORT:
        return "short"
    if s in STRATEGY_MONTHLY:
        return "monthly"
    return "monthly" if s.startswith("month") else "short" if s.startswith("short") else "monthly"


def _norm_date(raw):
    """兼容 YYYY-MM-DD / YYYY/MM/DD / YYYYMMDD 与 Excel 日期序列号; 返回 YYYY-MM-DD。"""
    if raw is None or raw == "":
        return None
    # Excel 序列号(纯数字)
    if isinstance(raw, (int, float)):
        serial = float(raw)
        if 1 <= serial <= 60000:
            # 1900 日期系统: 1900-01-01 = 1
            from datetime import datetime, timedelta
            return (datetime(1899, 12, 30) + timedelta(days=serial)).strftime("%Y-%m-%d")
        return None
    s = str(raw).strip()
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def _norm_price(raw):
    """去千分位与货币符号; 返回 float 或 None。"""
    if raw is None or raw == "":
        return None
    s = str(raw).strip()
    s = re.sub(r"[¥￥$€,，\s]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def _norm_shares(raw):
    if raw is None or raw == "":
        return None
    s = re.sub(r"\D", "", str(raw))
    return int(s) if s else None


def _norm_status(raw):
    return str(raw or "").strip().lower()


# ---------------- xlsx 解析(标准库) ----------------

_NS = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _col_index(ref):
    m = re.match(r"([A-Z]+)", ref or "")
    if not m:
        return None
    idx = 0
    for ch in m.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _read_shared_strings(zf):
    try:
        xml_bytes = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(xml_bytes)
    out = []
    for si in root.findall("main:si", _NS):
        texts = [t.text or "" for t in si.iter("{%s}t" % _NS["main"])]
        out.append("".join(texts))
    return out


def _sheet_rows(zf, sheet_name, shared):
    """读取指定工作表为二维列表; 空表返回 []。"""
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    sheets = wb.findall("main:sheets/main:sheet", _NS)
    target_rid = None
    sheet_files = [n for n in zf.namelist() if n.startswith("xl/worksheets/")]
    rid_map = {}
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    for rel in rels:
        rid_map[rel.attrib["Id"]] = rel.attrib["Target"]
    for sh in sheets:
        name = sh.attrib.get("name", "")
        rid = sh.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        if name == sheet_name:
            target_rid = rid
            break
    if target_rid is None:
        return []
    target = rid_map.get(target_rid, "")
    path = target if target.startswith("xl/") else "xl/" + target
    if path not in zf.namelist() and sheet_files:
        path = sheet_files[0]
    root = ET.fromstring(zf.read(path))
    rows = []
    for row in root.iter("{%s}row" % _NS["main"]):
        cells = {}
        max_col = -1
        for c in row.findall("main:c", _NS):
            ref = c.attrib.get("r", "")
            ci = _col_index(ref)
            if ci is None:
                continue
            max_col = max(max_col, ci)
            t = c.attrib.get("t")
            v = c.find("main:v", _NS)
            is_node = c.find("main:is", _NS)
            if t == "s" and v is not None:
                val = shared[int(v.text)]
            elif is_node is not None:
                val = "".join(x.text or "" for x in is_node.iter("{%s}t" % _NS["main"]))
            elif v is not None:
                val = v.text
            else:
                val = ""
            cells[ci] = val
        if max_col >= 0:
            rows.append([cells.get(i) for i in range(max_col + 1)])
    return rows


def _list_sheet_names(zf):
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    return [sh.attrib.get("name", "") for sh in wb.findall("main:sheets/main:sheet", _NS)]


def _pick_holding_sheet(names):
    for key in HOLDING_SHEETS:
        for n in names:
            if n.lower() == key.lower():
                return n
    for n in names:
        if any(k in n for k in CLOSED_SHEET_KEYS):
            continue
        return n
    return names[0] if names else None


def _rows_to_records(rows):
    """二维表 → dict 列表; 首行视为表头, 按别名映射列。"""
    if not rows:
        return []
    header = [(str(c).strip() if c is not None else "") for c in rows[0]]
    col_field = {}
    for field, aliases in FIELD_ALIASES.items():
        for i, h in enumerate(header):
            if h in aliases:
                col_field[field] = i
                break
    records = []
    for raw in rows[1:]:
        if raw is None or all((c is None or str(c).strip() == "") for c in raw):
            continue
        rec = {}
        for field, i in col_field.items():
            rec[field] = raw[i] if i < len(raw) else None
        status = _norm_status(rec.get("status"))
        if status in {k.lower() for k in CLOSED_STATUS}:
            continue
        code = _norm_code(rec.get("code"))
        if not code:
            continue
        entry_price = _norm_price(rec.get("entry_price"))
        records.append({
            "code": code,
            "name": str(rec.get("name") or "").strip() or code,
            "strategy": _norm_strategy(rec.get("strategy")),
            "entry_date": _norm_date(rec.get("entry_date")),
            "entry_price": entry_price,
            "shares": _norm_shares(rec.get("shares")),
            "stop_price": _norm_price(rec.get("stop_price")),
            "note": str(rec.get("note") or "").strip(),
            "status": str(rec.get("status") or "").strip(),
        })
    return records


def load_holdings(path):
    """读取持仓文件(xlsx/csv), 返回 dict 列表(字段见模块说明)。"""
    if not path or not os.path.exists(path):
        return []
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        return _load_csv(path)
    return _load_xlsx(path)


def _load_csv(path):
    rows = []
    for enc in ("utf-8-sig", "gbk", "utf-8"):
        try:
            with open(path, encoding=enc, newline="") as f:
                rows = list(csv.reader(f))
            break
        except UnicodeDecodeError:
            continue
    return _rows_to_records(rows)


def _load_xlsx(path):
    with zipfile.ZipFile(path) as zf:
        shared = _read_shared_strings(zf)
        names = _list_sheet_names(zf)
        target = _pick_holding_sheet(names)
        if target is None:
            return []
        rows = _sheet_rows(zf, target, shared)
    return _rows_to_records(rows)


# ---------------- 模板生成 ----------------

TEMPLATE_HEADER = ["代码", "名称", "策略", "买入日期", "成本价",
                   "持仓股数", "自定义止损", "状态", "备注"]
TEMPLATE_SAMPLE = [
    ["sh600519", "贵州茅台", "monthly", "2026-11-01", 1680.00, 100, "", "持仓", "示例行可删除"],
    ["sz000001", "平安银行", "short", "2026-12-05", 10.85, 500, "", "持仓", "短线示例"],
]


def write_template_csv(path):
    """生成空白持仓 CSV 模板(含一行示例)。"""
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(TEMPLATE_HEADER)
        w.writerows(TEMPLATE_SAMPLE)
    return path


def _xlsx_sheet_xml(rows):
    def esc(v):
        return (str(v).replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;"))
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>']
    out.append('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
    out.append("<sheetData>")
    for r_idx, row in enumerate(rows, 1):
        out.append(f'<row r="{r_idx}">')
        for c_idx, val in enumerate(row, 1):
            col = ""
            n = c_idx
            while n:
                n, rem = divmod(n - 1, 26)
                col = chr(65 + rem) + col
            ref = f"{col}{r_idx}"
            if isinstance(val, (int, float)) and val != "":
                out.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                out.append(f'<c r="{ref}" t="inlineStr"><is><t>{esc(val)}</t></is></c>')
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def write_template_xlsx(path):
    """生成空白持仓 XLSX 模板(含一行示例与已平仓归档 Sheet)。"""
    rows = [TEMPLATE_HEADER] + TEMPLATE_SAMPLE
    closed_rows = [["代码", "名称", "策略", "卖出日期", "卖出价", "盈亏", "备注"]]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml",
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                    '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                    "</Types>")
        zf.writestr("xl/_rels/workbook.xml.rels",
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
                    "</Relationships>")
        zf.writestr("xl/workbook.xml",
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                    '<sheets><sheet name="持仓" sheetId="1" r:id="rId1"/>'
                    '<sheet name="已平仓" sheetId="2" r:id="rId2"/></sheets></workbook>')
        zf.writestr("xl/worksheets/sheet1.xml", _xlsx_sheet_xml(rows))
        zf.writestr("xl/worksheets/sheet2.xml", _xlsx_sheet_xml(closed_rows))
    return path
