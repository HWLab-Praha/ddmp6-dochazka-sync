from __future__ import annotations

import io
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS = {"m": _MAIN_NS}

_DAY_KEYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DEFAULT_DAY_COLS: tuple[tuple[str, str], ...] = (
    ("C", "mon"),
    ("D", "tue"),
    ("E", "wed"),
    ("F", "thu"),
    ("G", "fri"),
    ("H", "sat"),
    ("I", "sun"),
)

_DAY_NAME_MAP: dict[str, str] = {
    "pondeli": "mon",
    "utery": "tue",
    "streda": "wed",
    "ctvrtek": "thu",
    "patek": "fri",
    "sobota": "sat",
    "nedele": "sun",
}

_MONTH_MAP: dict[str, int] = {
    "leden": 1,
    "ledna": 1,
    "unor": 2,
    "unora": 2,
    "brezen": 3,
    "brezna": 3,
    "duben": 4,
    "dubna": 4,
    "kveten": 5,
    "kvetna": 5,
    "cerven": 6,
    "cervna": 6,
    "cervenec": 7,
    "cervence": 7,
    "srpen": 8,
    "srpna": 8,
    "zari": 9,
    "rijen": 10,
    "rijna": 10,
    "listopad": 11,
    "listopadu": 11,
    "prosinec": 12,
    "prosince": 12,
}

_DEFAULT_LIMITS: dict[str, Any] = {
    "pvc_min_weekly_hours": {
        "vedouci_oddeleni": 6,
        "ostatni": 8,
    },
    "priprava_max_weekly_hours": 10,
    "priprava_max_daily_hours": 4,
    "sluzba_included_in_dc": True,
}

_COL_RE = re.compile(r"^([A-Z]+)")
_YEAR_RE = re.compile(r"(20\d{2})")
_PLACEHOLDER_NORMS = frozenset({"", "od-do", "od - do", "co", "-", "—", "–"})


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _norm_label(val: str | None) -> str:
    if val is None:
        return ""
    collapsed = re.sub(r"\s+", " ", str(val)).strip().lower()
    return _strip_accents(collapsed)


def _clean_text(val: str | None) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val)).strip()


def _is_placeholder(val: str | None) -> bool:
    if val is None:
        return True
    cleaned = re.sub(r"\s+", " ", str(val)).strip().lower()
    if cleaned in _PLACEHOLDER_NORMS:
        return True
    if cleaned.startswith("#"):
        return True
    return False


def _to_float(val: str | None) -> float:
    if val is None:
        return 0.0
    text = str(val).strip()
    if not text or text.startswith("#"):
        return 0.0
    text = text.replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        num = float(text)
    except ValueError:
        return 0.0
    if num != num:  # NaN check
        return 0.0
    return round(num, 4)


def _parse_period(text: str) -> str:
    norm = _norm_label(text)
    year_match = _YEAR_RE.search(norm)
    if not year_match:
        return ""
    year = int(year_match.group(1))
    month = 0
    for token in re.split(r"[^a-z]+", norm):
        if token in _MONTH_MAP:
            month = _MONTH_MAP[token]
            break
    if not month:
        return ""
    return f"{year:04d}-{month:02d}"


def _normalize_target(target: str) -> str:
    t = target.replace("\\", "/").lstrip("/")
    if not t.startswith("xl/"):
        t = "xl/" + t
    parts: list[str] = []
    for part in t.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _read_workbook_sheets(zf: zipfile.ZipFile) -> list[dict[str, str]]:
    if "xl/workbook.xml" not in zf.namelist():
        raise ValueError("Soubor .xlsx neobsahuje xl/workbook.xml.")
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))

    rel_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
            rid = rel.attrib.get("Id", "")
            target = rel.attrib.get("Target", "")
            if rid and target:
                rel_map[rid] = _normalize_target(target)
        # Fallback if relationships omit package namespace
        if not rel_map:
            for rel in rels_root:
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    rel_map[rid] = _normalize_target(target)

    sheets: list[dict[str, str]] = []
    for sheet in wb_root.findall(".//m:sheets/m:sheet", _NS):
        name = sheet.attrib.get("name", "")
        state = sheet.attrib.get("state", "visible") or "visible"
        rid = sheet.attrib.get(f"{{{_REL_NS}}}id", "")
        target = rel_map.get(rid, "")
        if name and target:
            sheets.append({"name": name, "state": state, "target": target})
    return sheets


def _read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    sst_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    t_tag = f"{{{_MAIN_NS}}}t"
    strings: list[str] = []
    for si in sst_root.findall("m:si", _NS):
        strings.append("".join(el.text or "" for el in si.iter(t_tag)))
    return strings


def _parse_sheet_rows(
    zf: zipfile.ZipFile,
    target: str,
    shared_strings: list[str],
) -> dict[int, dict[str, tuple[str | None, str | None]]]:
    if target not in zf.namelist():
        raise ValueError(f"List '{target}' nebyl uvnitř souboru .xlsx nalezen.")
    root = ET.fromstring(zf.read(target))
    t_tag = f"{{{_MAIN_NS}}}t"
    rows: dict[int, dict[str, tuple[str | None, str | None]]] = {}
    for row in root.findall(".//m:sheetData/m:row", _NS):
        rnum_raw = row.attrib.get("r")
        if not rnum_raw:
            continue
        rnum = int(rnum_raw)
        col_map: dict[str, tuple[str | None, str | None]] = {}
        for cell in row.findall("m:c", _NS):
            ref = cell.attrib.get("r", "")
            m_col = _COL_RE.match(ref)
            if not m_col:
                continue
            col = m_col.group(1)
            ctype = cell.attrib.get("t")
            v_el = cell.find("m:v", _NS)
            f_el = cell.find("m:f", _NS)
            is_el = cell.find("m:is", _NS)

            val: str | None = None
            if ctype == "s" and v_el is not None and v_el.text is not None:
                try:
                    val = shared_strings[int(v_el.text)]
                except (ValueError, IndexError):
                    val = None
            elif ctype == "inlineStr" and is_el is not None:
                val = "".join(el.text or "" for el in is_el.iter(t_tag))
            elif v_el is not None:
                val = v_el.text

            formula = f_el.text if f_el is not None else None
            if val is not None or formula is not None:
                col_map[col] = (val, formula)
        if col_map:
            rows[rnum] = col_map
    return rows


def _open_xlsx(source: Path | bytes) -> zipfile.ZipFile:
    if isinstance(source, (bytes, bytearray)):
        return zipfile.ZipFile(io.BytesIO(bytes(source)))
    return zipfile.ZipFile(source)


def list_workbook_sheets(source: Path | bytes) -> list[dict[str, str]]:
    """Return list of sheets with {'name', 'state'} from an .xlsx file or bytes."""
    try:
        with _open_xlsx(source) as zf:
            sheets = _read_workbook_sheets(zf)
    except zipfile.BadZipFile as exc:
        raise ValueError("Nahraný soubor není platný Excel (.xlsx).") from exc
    return [{"name": s["name"], "state": s["state"]} for s in sheets]


def _find_sheet_entry(sheets: list[dict[str, str]], sheet_name: str) -> dict[str, str]:
    wanted = sheet_name.strip()
    if not wanted:
        raise ValueError("Název listu nesmí být prázdný.")

    # 1. Exact match
    for s in sheets:
        if s["name"] == wanted:
            return s
    # 2. Case-insensitive stripped match
    wanted_low = wanted.lower()
    for s in sheets:
        if s["name"].strip().lower() == wanted_low:
            return s
    # 3. Accent-insensitive stripped match
    wanted_norm = _norm_label(wanted)
    for s in sheets:
        if _norm_label(s["name"]) == wanted_norm:
            return s

    visible = [s["name"] for s in sheets if s["state"] == "visible"]
    available = ", ".join(visible[:15]) + ("..." if len(visible) > 15 else "")
    raise ValueError(
        f"List '{sheet_name}' nebyl v souboru .xlsx nalezen. "
        f"Viditelné listy: {available or '(žádné)'}"
    )


def _cell_val(rows: dict[int, dict[str, tuple[str | None, str | None]]], rnum: int, col: str) -> str | None:
    return rows.get(rnum, {}).get(col, (None, None))[0]


def _cell_formula(rows: dict[int, dict[str, tuple[str | None, str | None]]], rnum: int, col: str) -> str | None:
    return rows.get(rnum, {}).get(col, (None, None))[1]


def _find_top_table_end(rows: dict[int, dict[str, tuple[str | None, str | None]]]) -> int:
    """Return the inclusive last row number belonging to the active top table."""
    sorted_rnums = sorted(rows)
    if not sorted_rnums:
        return 0

    end_row = sorted_rnums[-1]
    seen_celkem = False
    for rnum in sorted_rnums:
        a_norm = _norm_label(_cell_val(rows, rnum, "A"))
        b_norm = _norm_label(_cell_val(rows, rnum, "B"))
        if rnum > 10 and a_norm.startswith("pracovni doba"):
            return rnum - 1
        if b_norm.startswith("pozn"):
            return rnum
        if b_norm == "celkem":
            seen_celkem = True
            end_row = rnum
        elif seen_celkem and rnum > end_row + 1:
            return end_row
    return end_row


def _detect_period(rows: dict[int, dict[str, tuple[str | None, str | None]]], max_row: int) -> tuple[str, str]:
    for rnum in sorted(r for r in rows if r <= min(max_row, 10)):
        a_val = _clean_text(_cell_val(rows, rnum, "A"))
        if a_val and _norm_label(a_val).startswith("pracovni doba"):
            return _parse_period(a_val), a_val
    return "", ""


def _detect_template_type(rows: dict[int, dict[str, tuple[str | None, str | None]]], max_row: int) -> str:
    top_rnums = [r for r in sorted(rows) if r <= max_row]
    for rnum in top_rnums:
        b_norm = _norm_label(_cell_val(rows, rnum, "B"))
        if (
            b_norm.startswith("prima")
            or b_norm.startswith("dalsi")
            or b_norm == "priprava"
            or b_norm == "pvc"
            or b_norm == "dc"
        ):
            return "pedagogical"

    for rnum in top_rnums:
        a_norm = _norm_label(_cell_val(rows, rnum, "A"))
        b_norm = _norm_label(_cell_val(rows, rnum, "B"))
        h_formula = (_cell_formula(rows, rnum, "H") or "").upper()
        if a_norm == "h/tydne" or "uvazek" in b_norm or "SUM(" in h_formula:
            return "non_pedagogical"

    raise ValueError(
        "Nepodporovaná struktura listu v souboru .xlsx "
        "(očekávána šablona DDM P6 '26-27 vzor pg' nebo 'vzor nepg.')."
    )


def _empty_days() -> dict[str, dict[str, Any]]:
    return {
        day: {
            "presence_span": "",
            "planned_hours": 0.0,
            "lunch": "",
            "pvc": [],
            "dc": [],
            "priprava": [],
            "sluzba": [],
        }
        for day in _DAY_KEYS
    }


def _extract_day_cols(
    rows: dict[int, dict[str, tuple[str | None, str | None]]],
    max_row: int,
) -> tuple[int | None, list[tuple[str, str]]]:
    for rnum in sorted(r for r in rows if r <= max_row):
        mapping: list[tuple[str, str]] = []
        for col, (val, _f) in sorted(rows[rnum].items()):
            d_key = _DAY_NAME_MAP.get(_norm_label(val))
            if d_key:
                mapping.append((col, d_key))
        if len(mapping) >= 3:
            # Ensure all 7 days exist by falling back to C..I for omitted columns
            used_cols = {c for c, _ in mapping}
            used_days = {d for _, d in mapping}
            for col, d_key in _DEFAULT_DAY_COLS:
                if col not in used_cols and d_key not in used_days:
                    mapping.append((col, d_key))
            col_order = {c: idx for idx, (c, _) in enumerate(_DEFAULT_DAY_COLS)}
            mapping.sort(key=lambda item: col_order.get(item[0], 99))
            return rnum, mapping
    return None, list(_DEFAULT_DAY_COLS)


def _is_totals_row(rows: dict[int, dict[str, tuple[str | None, str | None]]], rnum: int) -> bool:
    b_norm = _norm_label(_cell_val(rows, rnum, "B"))
    c_formula = (_cell_formula(rows, rnum, "C") or "").upper()
    d_norm = _norm_label(_cell_val(rows, rnum, "D"))
    if b_norm in ("pvc", "dc", "celkem"):
        return True
    if b_norm == "priprava" and ("SUM(" in c_formula or "souvisejici" in d_norm):
        return True
    return False


def _parse_pedagogical_sheet(
    rows: dict[int, dict[str, tuple[str | None, str | None]]],
    sheet_name: str,
    max_row: int,
) -> dict[str, Any]:
    period, period_label = _detect_period(rows, max_row)
    day_header_row, day_cols = _extract_day_cols(rows, max_row)
    top_rnums = [r for r in sorted(rows) if r <= max_row]

    h_row: int | None = None
    for rnum in top_rnums:
        if _norm_label(_cell_val(rows, rnum, "A")) == "h/tydne":
            h_row = rnum
            break
    if h_row is None and day_header_row is not None:
        h_row = day_header_row + 1
    if h_row is None:
        raise ValueError(f"List '{sheet_name}' neobsahuje řádek 'h/týdně' ani hlavičku dnů.")

    summary_row: int | None = None
    for cand in range(h_row + 1, min(h_row + 4, max_row + 1)):
        b_cand = _norm_label(_cell_val(rows, cand, "B"))
        if b_cand.startswith("prima") or b_cand.startswith("dalsi") or b_cand == "priprava":
            break
        a_fml = (_cell_formula(rows, cand, "A") or "").upper()
        a_val = _to_float(_cell_val(rows, cand, "A"))
        if "SUM(" in a_fml or a_val > 0:
            summary_row = cand
            break
    if summary_row is None:
        summary_row = h_row + 1

    employee_raw = _clean_text(_cell_val(rows, h_row, "B"))
    employee_label = (
        employee_raw
        if employee_raw and _norm_label(employee_raw) not in ("jmeno", "prijmeni")
        else sheet_name
    )

    days = _empty_days()
    for col, day_key in day_cols:
        span_parts = []
        for span_r in range(h_row, summary_row):
            span_raw = _clean_text(_cell_val(rows, span_r, col))
            if not _is_placeholder(span_raw):
                span_parts.append(span_raw)
        if span_parts:
            days[day_key]["presence_span"] = ", ".join(span_parts)
        days[day_key]["planned_hours"] = _to_float(_cell_val(rows, summary_row, col))

    weekly_target = _to_float(_cell_val(rows, summary_row, "A"))
    fte = _to_float(_cell_val(rows, summary_row, "B"))

    # Discover section anchors strictly inside the body (below summary_row)
    body_anchors: list[tuple[int, str]] = []
    obed_row: int | None = None
    totals_start_row: int | None = None
    totals_cached: dict[str, float] = {}

    for rnum in top_rnums:
        if rnum <= summary_row:
            continue
        b_norm = _norm_label(_cell_val(rows, rnum, "B"))
        if not b_norm:
            continue
        if _is_totals_row(rows, rnum):
            if totals_start_row is None:
                totals_start_row = rnum
            if b_norm == "pvc":
                totals_cached["pvc"] = _to_float(_cell_val(rows, rnum, "C"))
            elif b_norm == "dc":
                totals_cached["dc"] = _to_float(_cell_val(rows, rnum, "C"))
            elif b_norm == "priprava":
                totals_cached["priprava"] = _to_float(_cell_val(rows, rnum, "C"))
            elif b_norm == "celkem":
                totals_cached["total_net_hours"] = _to_float(_cell_val(rows, rnum, "C"))
            continue

        if b_norm == "obed" and obed_row is None:
            obed_row = rnum
            continue
        if totals_start_row is not None:
            continue
        if b_norm.startswith("prima") and all(s != "pvc" for _, s in body_anchors):
            body_anchors.append((rnum, "pvc"))
        elif b_norm.startswith("dalsi") and all(s != "dc" for _, s in body_anchors):
            body_anchors.append((rnum, "dc"))
        elif b_norm == "priprava" and all(s != "priprava" for _, s in body_anchors):
            body_anchors.append((rnum, "priprava"))
        elif b_norm.startswith("sluzba") and all(s != "sluzba" for _, s in body_anchors):
            body_anchors.append((rnum, "sluzba"))

    body_anchors.sort(key=lambda item: item[0])
    hard_end = (obed_row if obed_row is not None else (totals_start_row if totals_start_row is not None else max_row + 1))

    for idx, (start_r, sec_name) in enumerate(body_anchors):
        end_r = body_anchors[idx + 1][0] if idx + 1 < len(body_anchors) else hard_end
        if end_r <= start_r:
            continue

        if sec_name == "pvc":
            r = start_r
            while r < end_r:
                # Some sheets start PVČ on a heading row and put the first od-do row one step below
                # or directly on start_r; handle both cleanly.
                span_row = r
                act_row = r + 1
                hrs_row = r + 2
                if hrs_row >= end_r:
                    break
                for col, day_key in day_cols:
                    span_raw = _clean_text(_cell_val(rows, span_row, col))
                    act_raw = _clean_text(_cell_val(rows, act_row, col))
                    hours = _to_float(_cell_val(rows, hrs_row, col))
                    span = "" if _is_placeholder(span_raw) else span_raw
                    activity = "" if _is_placeholder(act_raw) else act_raw
                    if hours > 0 or span or activity:
                        entry: dict[str, Any] = {"span": span, "hours": hours}
                        if activity:
                            entry["activity"] = activity
                        days[day_key]["pvc"].append(entry)
                r += 3

        elif sec_name in ("dc", "priprava"):
            r = start_r
            while r + 1 < end_r:
                for col, day_key in day_cols:
                    span_raw = _clean_text(_cell_val(rows, r, col))
                    hours = _to_float(_cell_val(rows, r + 1, col))
                    span = "" if _is_placeholder(span_raw) else span_raw
                    if hours > 0 or span:
                        days[day_key][sec_name].append({"span": span, "hours": hours})
                r += 2

        elif sec_name == "sluzba":
            for r in range(start_r, end_r):
                for col, day_key in day_cols:
                    span_raw = _clean_text(_cell_val(rows, r, col))
                    if not _is_placeholder(span_raw):
                        days[day_key]["sluzba"].append({"span": span_raw})

    if obed_row is not None:
        for col, day_key in day_cols:
            lunch_raw = _clean_text(_cell_val(rows, obed_row, col))
            if not _is_placeholder(lunch_raw):
                days[day_key]["lunch"] = lunch_raw

    # Compute slot sums as fallback when formula cached values are missing/zero
    sum_pvc = round(sum(slot["hours"] for d in days.values() for slot in d["pvc"]), 4)
    sum_dc = round(sum(slot["hours"] for d in days.values() for slot in d["dc"]), 4)
    sum_priprava = round(sum(slot["hours"] for d in days.values() for slot in d["priprava"]), 4)
    sum_planned = round(sum(d["planned_hours"] for d in days.values()), 4)

    total_pvc = totals_cached.get("pvc", 0.0) or sum_pvc
    total_dc = totals_cached.get("dc", 0.0) or sum_dc
    total_priprava = totals_cached.get("priprava", 0.0) or sum_priprava
    total_net = totals_cached.get("total_net_hours", 0.0) or sum_planned or round(total_pvc + total_dc + total_priprava, 4)

    if weekly_target <= 0 and sum_planned > 0:
        weekly_target = sum_planned
    elif weekly_target <= 0 and total_net > 0:
        weekly_target = total_net
    if fte <= 0 and weekly_target > 0:
        fte = round(weekly_target / 40.0, 4)

    return {
        "template_type": "pedagogical",
        "sheet_name": sheet_name,
        "period": period,
        "period_label": period_label,
        "employee_label": employee_label,
        "role_label": "",
        "fte": fte,
        "weekly_hours_target": weekly_target,
        "limits": {
            "pvc_min_weekly_hours": dict(_DEFAULT_LIMITS["pvc_min_weekly_hours"]),
            "priprava_max_weekly_hours": _DEFAULT_LIMITS["priprava_max_weekly_hours"],
            "priprava_max_daily_hours": _DEFAULT_LIMITS["priprava_max_daily_hours"],
            "sluzba_included_in_dc": _DEFAULT_LIMITS["sluzba_included_in_dc"],
        },
        "days": days,
        "totals": {
            "pvc": round(total_pvc, 4),
            "dc": round(total_dc, 4),
            "priprava": round(total_priprava, 4),
            "total_net_hours": round(total_net, 4),
        },
    }


def _parse_non_pedagogical_sheet(
    rows: dict[int, dict[str, tuple[str | None, str | None]]],
    sheet_name: str,
    max_row: int,
) -> dict[str, Any]:
    period, period_label = _detect_period(rows, max_row)
    top_rnums = [r for r in sorted(rows) if r <= max_row]

    h_row: int | None = None
    hours_row: int | None = None
    for rnum in top_rnums:
        if _norm_label(_cell_val(rows, rnum, "A")) == "h/tydne" and h_row is None:
            h_row = rnum
        h_fml = (_cell_formula(rows, rnum, "H") or "").upper()
        if "SUM(" in h_fml and hours_row is None:
            hours_row = rnum

    if hours_row is None and h_row is not None:
        hours_row = h_row + 2
    if hours_row is None:
        raise ValueError(f"Ne-pedagogický list '{sheet_name}' neobsahuje řádek 'h/týdně' ani součet hodin.")

    info_row = hours_row - 1
    if h_row is None:
        h_row = info_row - 1
    role_row = hours_row + 1

    days = _empty_days()
    # Non-pedagogical layout covers Po–Pá in columns C..G, total formula in H
    nepg_day_cols = _DEFAULT_DAY_COLS[:5]
    for col, day_key in nepg_day_cols:
        # Presence spans may live on h_row (vzor nepg.) or directly on info_row when h_row is omitted
        span_raw = _clean_text(_cell_val(rows, h_row, col)) if h_row in rows else ""
        if _is_placeholder(span_raw):
            span_raw = _clean_text(_cell_val(rows, info_row, col))
        if not _is_placeholder(span_raw):
            days[day_key]["presence_span"] = span_raw
        days[day_key]["planned_hours"] = _to_float(_cell_val(rows, hours_row, col))

    weekly_target = _to_float(_cell_val(rows, info_row, "A"))
    employee_raw = _clean_text(_cell_val(rows, info_row, "B"))
    employee_label = (
        employee_raw
        if employee_raw and _norm_label(employee_raw) not in ("jmeno", "prijmeni")
        else sheet_name
    )

    fte = _to_float(_cell_val(rows, hours_row, "B"))
    sum_daily = round(sum(d["planned_hours"] for d in days.values()), 4)
    total_h = _to_float(_cell_val(rows, hours_row, "H"))
    total_net = total_h if total_h > 0 else sum_daily

    if weekly_target <= 0 and total_net > 0:
        weekly_target = total_net
    if fte <= 0 and weekly_target > 0:
        fte = round(weekly_target / 40.0, 4)

    role_raw = _clean_text(_cell_val(rows, role_row, "B"))
    role_label = "" if _norm_label(role_raw) == "prac. pozice" else role_raw

    return {
        "template_type": "non_pedagogical",
        "sheet_name": sheet_name,
        "period": period,
        "period_label": period_label,
        "employee_label": employee_label,
        "role_label": role_label,
        "fte": fte,
        "weekly_hours_target": weekly_target,
        "limits": {
            "pvc_min_weekly_hours": dict(_DEFAULT_LIMITS["pvc_min_weekly_hours"]),
            "priprava_max_weekly_hours": _DEFAULT_LIMITS["priprava_max_weekly_hours"],
            "priprava_max_daily_hours": _DEFAULT_LIMITS["priprava_max_daily_hours"],
            "sluzba_included_in_dc": _DEFAULT_LIMITS["sluzba_included_in_dc"],
        },
        "days": days,
        "totals": {
            "pvc": 0.0,
            "dc": 0.0,
            "priprava": 0.0,
            "total_net_hours": round(total_net, 4),
        },
    }


def parse_ideal_week_xlsx_bytes(data: bytes, sheet_name: str) -> dict[str, Any]:
    """Parse a single employee sheet from a DDM P6 'Pracovní doba' .xlsx workbook."""
    if not data:
        raise ValueError("Soubor .xlsx je prázdný.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            sheets = _read_workbook_sheets(zf)
            entry = _find_sheet_entry(sheets, sheet_name)
            shared_strings = _read_shared_strings(zf)
            rows = _parse_sheet_rows(zf, entry["target"], shared_strings)
    except zipfile.BadZipFile as exc:
        raise ValueError("Nahraný soubor není platný Excel (.xlsx).") from exc

    if not rows:
        raise ValueError(f"List '{entry['name']}' je prázdný.")

    max_row = _find_top_table_end(rows)
    template_type = _detect_template_type(rows, max_row)
    if template_type == "pedagogical":
        return _parse_pedagogical_sheet(rows, entry["name"], max_row)
    return _parse_non_pedagogical_sheet(rows, entry["name"], max_row)


def parse_ideal_week_xlsx(path: Path, sheet_name: str) -> dict[str, Any]:
    """Read and parse a single employee sheet from a local .xlsx file."""
    if not path.is_file():
        raise FileNotFoundError(f"Soubor neexistuje: {path}")
    return parse_ideal_week_xlsx_bytes(path.read_bytes(), sheet_name)


def validate_ideal_week(plan: dict[str, Any], role: str | None = None) -> list[str]:
    """Validate parsed ideal-week plan against DDM P6 rules and return Czech warnings."""
    warnings: list[str] = []
    days = plan.get("days") if isinstance(plan.get("days"), dict) else {}
    totals = plan.get("totals") if isinstance(plan.get("totals"), dict) else {}
    weekly_target = float(plan.get("weekly_hours_target") or 0.0)
    fte = float(plan.get("fte") or 0.0)
    template_type = str(plan.get("template_type") or "pedagogical")

    planned_sum = round(sum(float((days.get(d) or {}).get("planned_hours") or 0.0) for d in _DAY_KEYS), 4)
    if abs(planned_sum - weekly_target) > 0.01:
        warnings.append(
            f"Součet plánovaných denních hodin ({planned_sum:g} h) neodpovídá týdennímu fondu ({weekly_target:g} h)."
        )

    if fte > 0 and abs(fte * 40.0 - weekly_target) > 0.25:
        warnings.append(
            f"Úvazek ({fte:g} × 40 h = {fte * 40.0:g} h) neodpovídá týdennímu fondu ({weekly_target:g} h)."
        )

    if template_type == "pedagogical":
        priprava_total = float(totals.get("priprava") or 0.0)
        if priprava_total > 10.0 + 1e-6:
            warnings.append(f"Příprava překračuje týdenní limit 10 h ({priprava_total:g} h).")

        day_labels = {
            "mon": "Pondělí",
            "tue": "Úterý",
            "wed": "Středa",
            "thu": "Čtvrtek",
            "fri": "Pátek",
            "sat": "Sobota",
            "sun": "Neděle",
        }
        for d_key in _DAY_KEYS:
            day_data = days.get(d_key) or {}
            prip_slots = day_data.get("priprava") or []
            day_prip = round(sum(float(slot.get("hours") or 0.0) for slot in prip_slots if isinstance(slot, dict)), 4)
            if day_prip > 4.0 + 1e-6:
                warnings.append(
                    f"Příprava v den {day_labels[d_key]} překračuje denní limit 4 h ({day_prip:g} h)."
                )

        pvc_total = float(totals.get("pvc") or 0.0)
        if role == "vedouci_oddeleni" and pvc_total < 6.0 - 1e-6:
            warnings.append(f"PVČ je pod minimem pro vedoucí oddělení (6 h): {pvc_total:g} h.")
        elif role == "ostatni" and pvc_total < 8.0 - 1e-6:
            warnings.append(f"PVČ je pod minimem pro ostatní pedagogy (8 h): {pvc_total:g} h.")

    return warnings


def list_employee_sheets(source: Path | bytes) -> list[str]:
    """Return visible employee sheet names excluding blank template tabs ('vzor')."""
    sheets = list_workbook_sheets(source)
    names: list[str] = []
    for s in sheets:
        if s["state"] != "visible":
            continue
        norm = _norm_label(s["name"])
        if norm.startswith("vzor") or " vzor" in norm:
            continue
        names.append(s["name"])
    return names


def sync_users_from_shared_plan(xlsx_path: Path, registry: Any) -> dict[str, Any]:
    """Match and import ideal-week schedules from one shared workbook for all enrolled users."""
    data = xlsx_path.read_bytes()
    employee_sheets = list_employee_sheets(data)
    matched: list[str] = []
    unmatched: list[str] = []
    for user in registry.list_users():
        try:
            plan = parse_ideal_week_xlsx_bytes(data, user.worksheet_name)
        except ValueError:
            unmatched.append(user.user_id)
            continue
        user.ideal_week = plan
        registry.save_user(user)
        matched.append(user.user_id)
    return {
        "total_sheets": len(employee_sheets),
        "employee_sheets": employee_sheets,
        "matched_users": matched,
        "unmatched_users": unmatched,
    }
