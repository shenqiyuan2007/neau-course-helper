# -*- coding: utf-8 -*-
"""解析「班级 → 指定课序号 / 上课时间」对照表（.xls / .xlsx）。

表结构（附件1）：
  第1行 大标题（合并）、第2行 说明文字（合并）、第3行 表头（列名有重名）
  数据行：学年学期 | 班级(逗号分隔) | 指定课序号 | 指定上课时间 | 课程号/课程名 × 6
解析时自动定位表头行，按列位置取值，不依赖列名与行数。
"""
import io
import re
from typing import Any, Dict, List, Tuple

WEEK_CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}


def _norm(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        if v.is_integer():
            return str(int(v))
        return str(v)
    return str(v).strip()


def _read_rows(raw: bytes, filename: str) -> List[List[str]]:
    name = (filename or "").lower()
    if name.endswith(".xlsx") or raw[:2] == b"PK":
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        ws = wb.active
        return [[_norm(c) for c in row] for row in ws.iter_rows(values_only=True)]
    import xlrd
    book = xlrd.open_workbook(file_contents=raw)
    sh = book.sheet_by_index(0)
    return [[_norm(sh.cell_value(r, c)) for c in range(sh.ncols)] for r in range(sh.nrows)]


def parse_time_slots(text: str) -> List[Dict[str, int]]:
    """'周一1-2节/周四5-6节' -> [{weekday:1,sec_start:1,sec_end:2}, ...]"""
    out = []
    for seg in re.split(r"[/、,，;；]", text or ""):
        seg = seg.strip()
        if not seg:
            continue
        m = re.search(r"周([一二三四五六日天])\s*(\d+)\s*[-~—–]\s*(\d+)", seg)
        if not m:
            m2 = re.search(r"周([一二三四五六日天])\s*(\d+)", seg)
            if not m2:
                continue
            wd, s, e = WEEK_CN[m2.group(1)], int(m2.group(2)), int(m2.group(2))
        else:
            wd, s, e = WEEK_CN[m.group(1)], int(m.group(2)), int(m.group(3))
        out.append({"weekday": wd, "sec_start": s, "sec_end": e})
    return out


def parse_class_map(raw: bytes, filename: str = "") -> Dict[str, Any]:
    """返回 {classes: {班级: {...}}, courses: [{kch,kcm}], terms: [...], rows: n}"""
    rows = _read_rows(raw, filename)
    if not rows:
        raise ValueError("表格为空")

    # 定位表头行：同一行里既有「班级」列又有「课序号」列（且都是短标签，排除说明长文）
    header_idx = -1
    col_class = col_kxh = col_time = col_term = -1
    for i, row in enumerate(rows[:15]):
        cells = [c.replace(" ", "").replace("　", "") for c in row]
        short = [c for c in cells if c and len(c) <= 10]
        if not any("班级" in c for c in short) or not any("课序号" in c for c in short):
            continue
        header_idx = i
        for j, c in enumerate(cells):
            if not c or len(c) > 10:
                continue
            if col_class < 0 and "班级" in c:
                col_class = j
            elif col_kxh < 0 and "课序号" in c:
                col_kxh = j
            elif col_time < 0 and ("上课时间" in c or "时间" in c):
                col_time = j
            elif col_term < 0 and ("学年" in c or "学期" in c):
                col_term = j
        break
    if header_idx < 0 or col_class < 0 or col_kxh < 0:
        raise ValueError("未找到「班级」「指定课序号」表头，请确认上传的是班级课序号对照表")

    # 表头里的 课程号/课程名 成对列（可能有 6 对）
    header = rows[header_idx]
    course_cols = [j for j, c in enumerate(header) if c.replace(" ", "") == "课程号"]

    classes: Dict[str, Dict[str, Any]] = {}
    courses: List[Dict[str, str]] = []
    terms = set()
    data_rows = 0
    for row in rows[header_idx + 1:]:
        if len(row) <= max(col_class, col_kxh):
            continue
        cls_cell = row[col_class]
        kxh = row[col_kxh].strip()
        if not cls_cell or not kxh:
            continue
        data_rows += 1
        term = row[col_term] if 0 <= col_term < len(row) else ""
        time_text = row[col_time] if 0 <= col_time < len(row) else ""
        if term:
            terms.add(term)
        # 该行的课程号/课程名（第一行数据即可，全部行通常一致）
        for j in course_cols:
            kch = row[j] if j < len(row) else ""
            kcm = row[j + 1] if j + 1 < len(row) else ""
            if kch and not any(c["kch"] == kch for c in courses):
                courses.append({"kch": kch, "kcm": kcm})
        for name in re.split(r"[,，、;；\s]+", cls_cell):
            name = name.strip()
            if not name:
                continue
            classes[name] = {
                "class_name": name, "kxh": kxh, "time": time_text, "term": term,
                "slots": parse_time_slots(time_text),
            }
    if not classes:
        raise ValueError("没有解析到任何班级数据")
    return {"classes": classes, "courses": courses, "terms": sorted(terms), "rows": data_rows}


def match_slots(expected: List[Dict[str, int]], actual: List[Dict[str, Any]]) -> bool:
    """候选课堂的实际时间片是否覆盖对照表要求的时间片。

    用「包含」而不是「完全相等」：对照表写「周一1」而课堂是 1-2 节连上时，
    也应当视为匹配，否则会误杀合法课堂。
    """
    if not expected:
        return True
    for e in expected:
        hit = any(a.get("weekday") == e["weekday"]
                  and a.get("sec_start", 0) <= e["sec_start"]
                  and a.get("sec_end", 0) >= e["sec_end"] for a in actual)
        if not hit:
            return False
    return True
