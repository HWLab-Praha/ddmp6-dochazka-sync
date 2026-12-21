from __future__ import annotations

import calendar
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from .config import (
    AppConfig,
    CalendarConfig,
    ExcelConfig,
    format_bonus_detail,
    normalize_bonus_items,
    resolve_bonus_hours,
)
from .graph_client import (
    GraphApiError,
    GraphClient,
    col_letter_to_index,
    excel_serial_to_date,
    find_date_row,
    sync_marker,
)

CZECH_MONTHS: dict[str, int] = {
    "leden": 1, "ledna": 1,
    "únor": 2, "unor": 2, "února": 2, "unora": 2,
    "březen": 3, "brezen": 3, "března": 3, "brezna": 3,
    "duben": 4, "dubna": 4,
    "květen": 5, "kveten": 5, "května": 5, "kvetna": 5,
    "červen": 6, "cerven": 6, "června": 6, "cervna": 6,
    "červenec": 7, "cervenec": 7, "července": 7, "cervence": 7,
    "srpen": 8, "srpna": 8,
    "září": 9, "zari": 9,
    "říjen": 10, "rijen": 10, "října": 10, "rijna": 10,
    "listopad": 11, "listopadu": 11,
    "prosinec": 12, "prosince": 12,
}
from .holidays_cz import holiday_name as cz_holiday_name
from .holidays_cz import is_working_day as is_cz_working_day
from .tracker import (
    AttendanceStore,
    DailyExcelAllocation,
    allocate_excel_day,
    clean_hours_number,
    get_session_tuples,
    round_hours_step,
    total_connected_minutes,
)

_WEEKDAY_KEYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_CZ: tuple[str, ...] = ("Pondělí", "Úterý", "Středa", "Čtvrtek", "Pátek", "Sobota", "Neděle")
_SPAN_START_RE = re.compile(r"(\d{1,2})\s*[:.]\s*(\d{2})")
_HHMM_RE = re.compile(r"^(\d{1,2})\s*[:.]\s*(\d{2})")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})")
_CZ_DATE_RE = re.compile(r"^(\d{1,2})\s*\.\s*(\d{1,2})\s*\.\s*(\d{4})")
_DAY_NUM_RE = re.compile(r"^(\d{1,2})\.?$")
_MONTH_RE = re.compile(r"\b(" + "|".join(sorted(CZECH_MONTHS, key=len, reverse=True)) + r")\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_MARKER_DATE_RE = re.compile(r"\[dochazka-sync:(\d{4}-\d{2}-\d{2})")


@dataclass(frozen=True)
class TimesheetDayEntry:
    target_date: date
    row_num: int
    hours: float
    start_dt: datetime
    end_dt: datetime
    note: str = ""


def parse_month_bounds(month_str: str | None, today: date | None = None) -> tuple[int, int, date, date]:
    """Parse YYYY-MM (default: today's month) into (year, month, first_day, last_day)."""
    ref = today or date.today()
    if month_str and month_str.strip():
        parts = month_str.strip().split("-")
        if len(parts) != 2:
            raise ValueError(f"Neplatný formát měsíce {month_str!r}. Použijte YYYY-MM.")
        year, month = int(parts[0]), int(parts[1])
        if not (1 <= month <= 12):
            raise ValueError(f"Neplatný měsíc v {month_str!r}.")
    else:
        year, month = ref.year, ref.month
    last_day_num = calendar.monthrange(year, month)[1]
    return year, month, date(year, month, 1), date(year, month, last_day_num)


def parse_year_bounds(year_val: str | int | None = None, today: date | None = None) -> tuple[int, date, date]:
    """Parse YYYY (default: today's year) into (year, YYYY-01-01, YYYY-12-31)."""
    ref = today or date.today()
    if year_val is not None and str(year_val).strip():
        text = str(year_val).strip()
        if not re.fullmatch(r"\d{4}", text):
            raise ValueError(f"Neplatný formát roku {year_val!r}. Použijte YYYY.")
        year = int(text)
    else:
        year = ref.year
    return year, date(year, 1, 1), date(year, 12, 31)


def _parse_float_cell(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if not math.isnan(val) else None
    text = str(raw).strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    if not text or text.startswith("#") or text.startswith("="):
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if not math.isnan(val) else None


def _parse_time_cell(raw: Any) -> tuple[int, int] | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        # Excel time fraction within a day (0.0 .. 1.0)
        if 0.0 <= val < 1.0:
            total_min = int(round(val * 24 * 60))
            return min(23, total_min // 60), total_min % 60
        return None
    text = str(raw).strip()
    m = _HHMM_RE.match(text)
    if not m:
        return None
    h, mn = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mn <= 59:
        return h, mn
    return None


def _parse_span_start(span: str) -> tuple[int, int] | None:
    if not span:
        return None
    m = _SPAN_START_RE.search(span)
    if not m:
        return None
    h, mn = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mn <= 59:
        return h, mn
    return None


def _parse_graph_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip().replace("Z", "+00:00")
    if "." in text:
        head, tail = text.split(".", 1)
        # Trim 7-digit Graph fractional seconds to 6 digits for Python fromisoformat
        frac_digits = ""
        rest = ""
        for idx, ch in enumerate(tail):
            if ch.isdigit():
                frac_digits += ch
            else:
                rest = tail[idx:]
                break
        text = f"{head}.{frac_digits[:6]}{rest}"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=None)


def _clamp_window(target_date: date, start_h: int, start_m: int, hours: float) -> tuple[datetime, datetime]:
    start_dt = datetime.combine(target_date, time(start_h, start_m))
    end_of_day = datetime.combine(target_date, time(23, 59, 59))
    end_dt = start_dt + timedelta(minutes=max(1, int(round(hours * 60))))
    if end_dt > end_of_day:
        end_dt = end_of_day
        if end_dt <= start_dt:
            start_dt = max(datetime.combine(target_date, time.min), end_dt - timedelta(minutes=1))
    return start_dt, end_dt


def ideal_week_day_plan(
    ideal_week: dict[str, Any] | None,
    target_date: date,
    default_hours: float = 8.0,
    default_start_hour: int = 8,
) -> tuple[float, int, int, str]:
    """Return (planned_hours, start_hour, start_minute, presence_span) for target_date."""
    if not is_cz_working_day(target_date):
        return 0.0, default_start_hour, 0, ""

    d_key = _WEEKDAY_KEYS[target_date.weekday()]
    days = ideal_week.get("days") if isinstance(ideal_week, dict) and isinstance(ideal_week.get("days"), dict) else None
    if days is None:
        return float(default_hours), default_start_hour, 0, ""

    day_cfg = days.get(d_key)
    if not isinstance(day_cfg, dict):
        return 0.0, default_start_hour, 0, ""

    planned = float(day_cfg.get("planned_hours") or 0.0)
    span = str(day_cfg.get("presence_span") or "").strip()
    start_hm = _parse_span_start(span)
    if start_hm is not None:
        return planned, start_hm[0], start_hm[1], span
    return planned, default_start_hour, 0, span


def _parse_date_cell_with_context(
    raw: Any,
    row_text: str,
    ctx_year: int | None,
    ctx_month: int | None,
) -> tuple[date | None, int | None, int | None]:
    # Track Czech month headers on the row
    m_month = _MONTH_RE.search(row_text)
    if m_month:
        ctx_month = CZECH_MONTHS[m_month.group(1).lower()]
        m_year = _YEAR_RE.search(row_text)
        if m_year:
            ctx_year = int(m_year.group(1))

    if raw is None or isinstance(raw, bool):
        return None, ctx_year, ctx_month
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 30000:
            try:
                return excel_serial_to_date(val), ctx_year, ctx_month
            except (ValueError, OverflowError):
                return None, ctx_year, ctx_month
        if val.is_integer() and 1 <= int(val) <= 31 and ctx_month is not None:
            yr = ctx_year or date.today().year
            try:
                return date(yr, ctx_month, int(val)), ctx_year, ctx_month
            except ValueError:
                return None, ctx_year, ctx_month
        return None, ctx_year, ctx_month

    text = str(raw).strip()
    m_iso = _ISO_DATE_RE.match(text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))), ctx_year, ctx_month
        except ValueError:
            return None, ctx_year, ctx_month
    m_cz = _CZ_DATE_RE.match(text)
    if m_cz:
        try:
            return date(int(m_cz.group(3)), int(m_cz.group(2)), int(m_cz.group(1))), ctx_year, ctx_month
        except ValueError:
            return None, ctx_year, ctx_month
    m_day = _DAY_NUM_RE.match(text)
    if m_day and ctx_month is not None:
        yr = ctx_year or date.today().year
        try:
            return date(yr, ctx_month, int(m_day.group(1))), ctx_year, ctx_month
        except ValueError:
            return None, ctx_year, ctx_month
    return None, ctx_year, ctx_month


def extract_timesheet_rows(
    used_range: dict[str, Any],
    excel_cfg: ExcelConfig,
    *,
    ideal_week: dict[str, Any] | None = None,
    default_start_hour: int = 8,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[TimesheetDayEntry]:
    """Extract dated work-hour rows from a SharePoint Excel worksheet usedRange."""
    if not excel_cfg.hours_col:
        raise GraphApiError(
            "Chybí nastavení excel.hours_col v config.json. Spusťte 'inspect' a doplňte sloupec hodin."
        )

    values: list[list[Any]] = used_range.get("values") or []
    col_offset = int(used_range.get("column_index", 0))
    row_offset = int(used_range.get("row_index", 0)) + 1

    date_idx = col_letter_to_index(excel_cfg.date_col) - col_offset
    hours_idx = col_letter_to_index(excel_cfg.hours_col) - col_offset
    start_idx = col_letter_to_index(excel_cfg.start_col) - col_offset if excel_cfg.start_col else -1
    end_idx = col_letter_to_index(excel_cfg.end_col) - col_offset if excel_cfg.end_col else -1
    note_idx = col_letter_to_index(excel_cfg.note_col) - col_offset if excel_cfg.note_col else -1

    ctx_year: int | None = date_from.year if date_from else None
    ctx_month: int | None = None
    entries: list[TimesheetDayEntry] = []

    for r_i, row in enumerate(values):
        row_text = " ".join(str(c) for c in row if c is not None)
        raw_date = row[date_idx] if 0 <= date_idx < len(row) else None
        parsed_date, ctx_year, ctx_month = _parse_date_cell_with_context(raw_date, row_text, ctx_year, ctx_month)
        if parsed_date is None:
            continue
        if date_from and parsed_date < date_from:
            continue
        if date_to and parsed_date > date_to:
            continue

        raw_hours = row[hours_idx] if 0 <= hours_idx < len(row) else None
        hours = _parse_float_cell(raw_hours)
        if hours is None or hours <= 0:
            continue

        raw_start = row[start_idx] if 0 <= start_idx < len(row) else None
        raw_end = row[end_idx] if 0 <= end_idx < len(row) else None
        start_hm = _parse_time_cell(raw_start)
        end_hm = _parse_time_cell(raw_end)

        if start_hm is not None and end_hm is not None:
            start_dt = datetime.combine(parsed_date, time(start_hm[0], start_hm[1]))
            end_dt = datetime.combine(parsed_date, time(end_hm[0], end_hm[1]))
            if end_dt <= start_dt:
                start_dt, end_dt = _clamp_window(parsed_date, start_hm[0], start_hm[1], hours)
        elif start_hm is not None:
            start_dt, end_dt = _clamp_window(parsed_date, start_hm[0], start_hm[1], hours)
        else:
            _planned, def_h, def_m, _span = ideal_week_day_plan(
                ideal_week,
                parsed_date,
                default_hours=hours,
                default_start_hour=default_start_hour,
            )
            start_dt, end_dt = _clamp_window(parsed_date, def_h, def_m, hours)

        note_val = str(row[note_idx]).strip() if 0 <= note_idx < len(row) and row[note_idx] is not None else ""
        entries.append(
            TimesheetDayEntry(
                target_date=parsed_date,
                row_num=row_offset + r_i,
                hours=round(hours, 2),
                start_dt=start_dt,
                end_dt=end_dt,
                note=note_val,
            )
        )

    entries.sort(key=lambda e: (e.target_date, e.row_num))
    return entries


def _event_body_text(event: dict[str, Any]) -> str:
    body = event.get("body") or {}
    return f"{body.get('content', '')}\n{event.get('bodyPreview', '')}"


def _event_has_sync_marker(event: dict[str, Any]) -> bool:
    return "[dochazka-sync:" in _event_body_text(event)


def _is_work_event(event: dict[str, Any], subject_expected: str) -> bool:
    if _event_has_sync_marker(event):
        return True
    subj = str(event.get("subject") or "").strip().lower()
    exp = subject_expected.strip().lower()
    if exp and (subj == exp or exp in subj):
        return True
    return any(tok in subj for tok in ("docházka", "dochazka", "práce", "prace"))


def _event_window(event: dict[str, Any]) -> tuple[datetime, datetime] | None:
    start_dt = _parse_graph_dt((event.get("start") or {}).get("dateTime"))
    end_dt = _parse_graph_dt((event.get("end") or {}).get("dateTime"))
    if start_dt is None or end_dt is None or end_dt <= start_dt:
        return None
    return start_dt, end_dt


def _overlap_ratio(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> float:
    inter_start = max(a_start, b_start)
    inter_end = min(a_end, b_end)
    if inter_end <= inter_start:
        return 0.0
    inter_sec = (inter_end - inter_start).total_seconds()
    min_dur = min((a_end - a_start).total_seconds(), (b_end - b_start).total_seconds())
    if min_dur <= 0:
        return 0.0
    return inter_sec / min_dur


def find_duplicate_calendar_events(
    events: list[dict[str, Any]],
    subject_expected: str = "Práce",
) -> list[dict[str, Any]]:
    """Group duplicate/overlapping work events per day and pick one canonical event to keep."""
    by_day: dict[date, list[tuple[datetime, datetime, dict[str, Any]]]] = {}
    for ev in events:
        if not ev.get("id") or not _is_work_event(ev, subject_expected):
            continue
        win = _event_window(ev)
        if win is None:
            continue
        by_day.setdefault(win[0].date(), []).append((win[0], win[1], ev))

    groups: list[dict[str, Any]] = []
    for day in sorted(by_day):
        items = by_day[day]
        if len(items) < 2:
            continue

        # Sort so marked [dochazka-sync:...] events are preferred as canonical keeper
        items.sort(
            key=lambda it: (
                0 if _event_has_sync_marker(it[2]) else 1,
                it[0],
                it[1],
                str(it[2].get("id", "")),
            )
        )

        # Union-find clustering of duplicate/overlapping pairs
        n = len(items)
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                if ra < rb:
                    parent[rb] = ra
                else:
                    parent[ra] = rb

        for i in range(n):
            si, ei, evi = items[i]
            mi = _event_has_sync_marker(evi)
            for j in range(i + 1, n):
                sj, ej, evj = items[j]
                mj = _event_has_sync_marker(evj)
                same_window = abs((si - sj).total_seconds()) <= 60 and abs((ei - ej).total_seconds()) <= 60
                ratio = _overlap_ratio(si, ei, sj, ej)
                is_dup = same_window or (mi and mj and ratio > 0.0) or (ratio >= 0.5)
                if is_dup:
                    union(i, j)

        clusters: dict[int, list[tuple[datetime, datetime, dict[str, Any]]]] = {}
        for idx, item in enumerate(items):
            clusters.setdefault(find(idx), []).append(item)

        for members in clusters.values():
            if len(members) < 2:
                continue
            keeper = members[0]
            dups = members[1:]
            groups.append(
                {
                    "date": day.isoformat(),
                    "keep": {
                        "id": str(keeper[2]["id"]),
                        "subject": str(keeper[2].get("subject", "")),
                        "start": keeper[0].strftime("%H:%M"),
                        "end": keeper[1].strftime("%H:%M"),
                        "marked": _event_has_sync_marker(keeper[2]),
                    },
                    "remove": [
                        {
                            "id": str(d[2]["id"]),
                            "subject": str(d[2].get("subject", "")),
                            "start": d[0].strftime("%H:%M"),
                            "end": d[1].strftime("%H:%M"),
                            "marked": _event_has_sync_marker(d[2]),
                        }
                        for d in dups
                    ],
                }
            )
    return groups


def dedupe_calendar_events(
    client: GraphClient,
    start_date: date,
    end_date: date,
    calendar_cfg: CalendarConfig,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Scan Outlook calendar for duplicate work events and optionally delete redundant copies."""
    events = client.list_calendar_events_range(start_date, end_date, calendar_cfg.timezone)
    groups = find_duplicate_calendar_events(events, subject_expected=calendar_cfg.subject)
    removed_ids: list[str] = []
    if apply:
        for grp in groups:
            for item in grp["remove"]:
                client.delete_calendar_event(item["id"])
                removed_ids.append(item["id"])
    return {
        "from": start_date.isoformat(),
        "to": end_date.isoformat(),
        "scanned_events": len(events),
        "duplicate_groups": groups,
        "duplicate_count": sum(len(g["remove"]) for g in groups),
        "removed_ids": removed_ids,
        "dry_run": not apply,
    }


def backfill_calendar_from_excel(
    client: GraphClient,
    excel_cfg: ExcelConfig,
    calendar_cfg: CalendarConfig,
    start_date: date,
    end_date: date,
    *,
    ideal_week: dict[str, Any] | None = None,
    default_start_hour: int = 8,
    update_existing: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Retroactively create/update Outlook Calendar events from SharePoint Excel timesheet rows."""
    file_info = client.resolve_sharepoint_file(excel_cfg.sharepoint_url)
    used_range = client.get_worksheet_used_range(
        file_info["drive_id"],
        file_info["item_id"],
        excel_cfg.worksheet_name,
    )
    entries = extract_timesheet_rows(
        used_range,
        excel_cfg,
        ideal_week=ideal_week,
        default_start_hour=default_start_hour,
        date_from=start_date,
        date_to=end_date,
    )

    existing_events = client.list_calendar_events_range(start_date, end_date, calendar_cfg.timezone)
    by_day: dict[date, list[tuple[datetime, datetime, dict[str, Any]]]] = {}
    for ev in existing_events:
        if not _is_work_event(ev, calendar_cfg.subject):
            continue
        win = _event_window(ev)
        if win is not None:
            by_day.setdefault(win[0].date(), []).append((win[0], win[1], ev))

    created = 0
    updated = 0
    skipped_duplicate = 0
    skipped_existing = 0
    details: list[dict[str, Any]] = []

    for entry in entries:
        day_events = by_day.get(entry.target_date, [])
        base_marker = sync_marker(entry.target_date)
        marked_match: tuple[datetime, datetime, dict[str, Any]] | None = None
        manual_overlap = False

        for s_dt, e_dt, ev in day_events:
            ratio = _overlap_ratio(entry.start_dt, entry.end_dt, s_dt, e_dt)
            same_win = abs((entry.start_dt - s_dt).total_seconds()) <= 300 and abs((entry.end_dt - e_dt).total_seconds()) <= 300
            if base_marker in _event_body_text(ev):
                marked_match = (s_dt, e_dt, ev)
                break
            if same_win or ratio >= 0.5:
                manual_overlap = True

        body_text = (
            f"Zpětně doplněno z výkazu práce ({excel_cfg.worksheet_name}).\n"
            f"Hodiny ve výkazu: {entry.hours:g} h\n"
            f"Čas: {entry.start_dt.strftime('%H:%M')}–{entry.end_dt.strftime('%H:%M')}\n"
            + (f"Poznámka: {entry.note}\n" if entry.note else "")
            + f"{base_marker} [dochazka-sync:from-excel]"
        )

        if manual_overlap:
            skipped_duplicate += 1
            details.append(
                {
                    "date": entry.target_date.isoformat(),
                    "action": "skipped_duplicate",
                    "hours": entry.hours,
                    "start": entry.start_dt.strftime("%H:%M"),
                    "end": entry.end_dt.strftime("%H:%M"),
                }
            )
            continue

        if marked_match is not None:
            ms, me, mev = marked_match
            same_win = abs((entry.start_dt - ms).total_seconds()) <= 300 and abs((entry.end_dt - me).total_seconds()) <= 300
            if same_win or not update_existing:
                skipped_existing += 1
                details.append(
                    {
                        "date": entry.target_date.isoformat(),
                        "action": "skipped_existing",
                        "hours": entry.hours,
                        "event_id": str(mev["id"]),
                    }
                )
                continue
            if not dry_run:
                client.update_calendar_event_from_window(
                    event_id=str(mev["id"]),
                    start_dt=entry.start_dt,
                    end_dt=entry.end_dt,
                    subject=calendar_cfg.subject,
                    body_text=body_text,
                    calendar_cfg=calendar_cfg,
                )
            updated += 1
            details.append(
                {
                    "date": entry.target_date.isoformat(),
                    "action": "updated" if not dry_run else "would_update",
                    "hours": entry.hours,
                    "start": entry.start_dt.strftime("%H:%M"),
                    "end": entry.end_dt.strftime("%H:%M"),
                }
            )
            continue

        if not dry_run:
            client.create_calendar_event_from_window(
                start_dt=entry.start_dt,
                end_dt=entry.end_dt,
                subject=calendar_cfg.subject,
                body_text=body_text,
                calendar_cfg=calendar_cfg,
            )
        created += 1
        details.append(
            {
                "date": entry.target_date.isoformat(),
                "action": "created" if not dry_run else "would_create",
                "hours": entry.hours,
                "start": entry.start_dt.strftime("%H:%M"),
                "end": entry.end_dt.strftime("%H:%M"),
            }
        )

    return {
        "from": start_date.isoformat(),
        "to": end_date.isoformat(),
        "timesheet_rows": len(entries),
        "created": created,
        "updated": updated,
        "skipped_duplicate": skipped_duplicate,
        "skipped_existing": skipped_existing,
        "dry_run": dry_run,
        "entries": details,
    }


def _local_day_hours(cfg: AppConfig, record: dict[str, Any], target_date: date) -> float:
    ledger = record.get("ledger")
    if isinstance(ledger, dict) and "excel_hours" in ledger:
        try:
            return max(0.0, float(ledger.get("excel_hours") or 0.0))
        except (TypeError, ValueError):
            pass
    connected_min = total_connected_minutes(record, poll_interval_minutes=cfg.wifi.poll_interval_minutes)
    if connected_min < cfg.hours.min_wifi_minutes:
        return 0.0
    alloc = allocate_excel_day(
        target_date=target_date,
        connected_minutes=connected_min,
        carryover_in=0.0,
        bonus_hours=cfg.hours.bonus_hours,
        max_hours_per_day=cfg.hours.max_hours_per_day,
        min_wifi_minutes=cfg.hours.min_wifi_minutes,
        rounding_mode=cfg.hours.rounding_mode,
        skip_weekends_and_holidays=cfg.hours.skip_weekends_and_holidays,
        bonus_on_non_working_days=cfg.hours.bonus_on_non_working_days,
        rounding_step=cfg.hours.rounding_step,
    )
    return float(alloc.excel_hours)


def compute_monthly_shortfall(
    cfg: AppConfig,
    store: AttendanceStore,
    ideal_week: dict[str, Any] | None,
    year: int,
    month: int,
    *,
    today: date | None = None,
    excel_hours_by_date: dict[date, float] | None = None,
) -> dict[str, Any]:
    """Compare recorded hours in (year, month) against the ideal-week minimum plan."""
    ref_today = today or date.today()
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    cutoff = min(ref_today, last_day) if ref_today >= first_day else (first_day - timedelta(days=1))

    all_data = store.load()
    excel_map = excel_hours_by_date or {}

    monthly_target = 0.0
    expected_to_date = 0.0
    actual_to_date = 0.0
    deficient_days: list[dict[str, Any]] = []

    day = first_day
    while day <= last_day:
        planned, start_h, start_m, span = ideal_week_day_plan(
            ideal_week,
            day,
            default_hours=8.0,
            default_start_hour=cfg.hours.default_start_hour,
        )
        monthly_target += planned
        if day <= cutoff:
            expected_to_date += planned
            rec = all_data.get(day.isoformat())
            local_h = _local_day_hours(cfg, rec if isinstance(rec, dict) else {}, day)
            actual_h = max(local_h, float(excel_map.get(day, 0.0)))
            actual_to_date += actual_h

            target_stepped = (
                min(
                    float(cfg.hours.max_hours_per_day),
                    round_hours_step(planned, step=cfg.hours.rounding_step, mode="ceil"),
                )
                if planned > 0
                else 0.0
            )
            if target_stepped > 0 and actual_h + 1e-6 < target_stepped:
                delta = round(target_stepped - actual_h, 2)
                s_dt, e_dt = _clamp_window(day, start_h, start_m, float(target_stepped))
                deficient_days.append(
                    {
                        "date": day.isoformat(),
                        "weekday_cz": _WEEKDAY_CZ[day.weekday()],
                        "planned_hours": round(planned, 2),
                        "actual_hours": round(actual_h, 2),
                        "topup_to_hours": clean_hours_number(target_stepped),
                        "delta_hours": delta,
                        "presence_span": span or f"{s_dt.strftime('%H:%M')}-{e_dt.strftime('%H:%M')}",
                        "start_iso": s_dt.isoformat(),
                        "end_iso": e_dt.isoformat(),
                    }
                )
        day += timedelta(days=1)

    deficit_to_date = round(max(0.0, expected_to_date - actual_to_date), 2)
    deficit_month = round(max(0.0, monthly_target - actual_to_date), 2)
    total_topup_needed = round(sum(d["delta_hours"] for d in deficient_days), 2)

    return {
        "month": f"{year:04d}-{month:02d}",
        "cutoff_date": cutoff.isoformat() if cutoff >= first_day else "",
        "has_ideal_week": isinstance(ideal_week, dict),
        "monthly_target_hours": round(monthly_target, 2),
        "expected_to_date_hours": round(expected_to_date, 2),
        "actual_to_date_hours": round(actual_to_date, 2),
        "deficit_to_date_hours": deficit_to_date,
        "deficit_month_hours": deficit_month,
        "topup_total_hours": total_topup_needed,
        "has_shortfall": len(deficient_days) > 0,
        "deficient_days": deficient_days,
    }


def apply_monthly_topup(
    cfg: AppConfig,
    store: AttendanceStore,
    ideal_week: dict[str, Any] | None,
    year: int,
    month: int,
    *,
    today: date | None = None,
    dry_run: bool = False,
    skip_excel: bool = False,
    skip_calendar: bool = False,
    client: GraphClient | None = None,
) -> dict[str, Any]:
    """Top up all deficient working days in (year, month) to minimum ideal-week hours."""
    warnings: list[str] = []
    excel_hours_map: dict[date, float] = {}
    file_info: dict[str, Any] | None = None
    used_range: dict[str, Any] | None = None
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])

    if client is not None and not skip_excel and cfg.excel.sharepoint_url and cfg.excel.hours_col:
        try:
            file_info = client.resolve_sharepoint_file(cfg.excel.sharepoint_url)
            used_range = client.get_worksheet_used_range(
                file_info["drive_id"],
                file_info["item_id"],
                cfg.excel.worksheet_name,
            )
            for row_entry in extract_timesheet_rows(
                used_range,
                cfg.excel,
                ideal_week=ideal_week,
                default_start_hour=cfg.hours.default_start_hour,
                date_from=first_day,
                date_to=last_day,
            ):
                excel_hours_map[row_entry.target_date] = max(
                    excel_hours_map.get(row_entry.target_date, 0.0),
                    row_entry.hours,
                )
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Nepodařilo se načíst aktuální hodnoty z Excelu: {exc}")
    elif not skip_excel and client is not None and not cfg.excel.hours_col:
        warnings.append("Není nastaven excel.hours_col – doplnění do Excelu bylo přeskočeno (spusťte inspect).")
    elif not skip_excel and client is None:
        warnings.append("Microsoft 365 není připojen – dorovnání proběhlo pouze lokálně (pro Excel/Outlook se přihlaste).")

    report = compute_monthly_shortfall(
        cfg=cfg,
        store=store,
        ideal_week=ideal_week,
        year=year,
        month=month,
        today=today,
        excel_hours_by_date=excel_hours_map,
    )

    cal_by_day: dict[date, list[tuple[datetime, datetime, dict[str, Any]]]] = {}
    if client is not None and not skip_calendar and cfg.calendar.enabled and report["deficient_days"]:
        try:
            existing_events = client.list_calendar_events_range(first_day, last_day, cfg.calendar.timezone)
            for ev in existing_events:
                if not _is_work_event(ev, cfg.calendar.subject):
                    continue
                win = _event_window(ev)
                if win is not None:
                    cal_by_day.setdefault(win[0].date(), []).append((win[0], win[1], ev))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Nepodařilo se načíst Outlook kalendář pro kontrolu duplicit: {exc}")

    excel_updated = 0
    calendar_updated = 0
    skipped_duplicates = 0
    topped_up: list[dict[str, Any]] = []

    for item in report["deficient_days"]:
        d = date.fromisoformat(item["date"])
        target_hours = clean_hours_number(float(item["topup_to_hours"]))
        s_dt = datetime.fromisoformat(item["start_iso"])
        e_dt = datetime.fromisoformat(item["end_iso"])
        delta = float(item["delta_hours"])
        day_result: dict[str, Any] = {
            "date": item["date"],
            "previous_hours": item["actual_hours"],
            "new_hours": target_hours,
            "added_hours": delta,
            "excel": "skipped",
            "calendar": "skipped",
        }

        if not dry_run:
            store.merge_intervals(d, [(s_dt, e_dt, "IDEAL_WEEK_TOPUP")])
            alloc = DailyExcelAllocation(
                target_date=d,
                is_working_day=is_cz_working_day(d),
                holiday_name=cz_holiday_name(d),
                physical_minutes=(e_dt - s_dt).total_seconds() / 60.0,
                earned_hours=float(target_hours),
                carryover_in=0.0,
                excel_hours=float(target_hours),
                carryover_out=0.0,
            )
            store.save_ledger(d, alloc)

        if client is not None and not skip_excel and file_info and used_range and cfg.excel.hours_col:
            date_col_idx = col_letter_to_index(cfg.excel.date_col) - int(used_range["column_index"])
            row_num = find_date_row(
                used_range["values"],
                d,
                date_col_index=date_col_idx,
                row_offset=int(used_range["row_index"]) + 1,
            )
            if row_num is None:
                warnings.append(f"Řádek pro {d.isoformat()} nebyl v listu '{cfg.excel.worksheet_name}' nalezen.")
                day_result["excel"] = "row_not_found"
            else:
                try:
                    client.update_attendance_row(
                        drive_id=file_info["drive_id"],
                        item_id=file_info["item_id"],
                        worksheet_name=cfg.excel.worksheet_name,
                        row_num=row_num,
                        start_dt=s_dt,
                        end_dt=e_dt,
                        total_hours=target_hours,
                        excel_cfg=cfg.excel,
                        note_text=f"Dorovnáno dle ideálního týdne (+{delta:g} h)",
                        dry_run=dry_run,
                    )
                    excel_updated += 1
                    day_result["excel"] = "dry_run" if dry_run else "updated"
                except GraphApiError as exc:
                    warnings.append(f"Excel {d.isoformat()}: {exc}")
                    day_result["excel"] = "error"

        if client is not None and not skip_calendar and cfg.calendar.enabled:
            base_marker = sync_marker(d)
            day_events = cal_by_day.get(d, [])
            marked_ev: dict[str, Any] | None = None
            has_manual_overlap = False
            for es, ee, ev in day_events:
                if base_marker in _event_body_text(ev):
                    marked_ev = ev
                    break
                if _overlap_ratio(s_dt, e_dt, es, ee) >= 0.5:
                    has_manual_overlap = True

            body_text = (
                f"Dorovnáno na minimum dle plánu pracovní doby (ideální týden).\n"
                f"Čas: {s_dt.strftime('%H:%M')}–{e_dt.strftime('%H:%M')} ({target_hours} h)\n"
                f"{base_marker} [dochazka-sync:topup]"
            )
            if has_manual_overlap and marked_ev is None:
                skipped_duplicates += 1
                day_result["calendar"] = "skipped_duplicate"
            elif dry_run:
                calendar_updated += 1
                day_result["calendar"] = "dry_run"
            else:
                try:
                    if marked_ev is not None:
                        client.update_calendar_event_from_window(
                            event_id=str(marked_ev["id"]),
                            start_dt=s_dt,
                            end_dt=e_dt,
                            subject=cfg.calendar.subject,
                            body_text=body_text,
                            calendar_cfg=cfg.calendar,
                        )
                    else:
                        client.create_calendar_event_from_window(
                            start_dt=s_dt,
                            end_dt=e_dt,
                            subject=cfg.calendar.subject,
                            body_text=body_text,
                            calendar_cfg=cfg.calendar,
                        )
                    calendar_updated += 1
                    day_result["calendar"] = "updated"
                except GraphApiError as exc:
                    warnings.append(f"Outlook {d.isoformat()}: {exc}")
                    day_result["calendar"] = "error"

        topped_up.append(day_result)

    return {
        "month": report["month"],
        "dry_run": dry_run,
        "topped_up_days": len(topped_up),
        "total_added_hours": round(sum(x["added_hours"] for x in topped_up), 2),
        "excel_updated": excel_updated,
        "calendar_updated": calendar_updated,
        "skipped_duplicates": skipped_duplicates,
        "warnings": warnings,
        "days": topped_up,
    }


def log_manual_work_entry(
    cfg: AppConfig,
    store: AttendanceStore,
    target_date: date,
    *,
    start_time: str = "",
    end_time: str = "",
    hours: float | None = None,
    excel_mode: str = "auto",
    bonus_hours_override: float | None = None,
    bonus_items_override: list[dict[str, Any]] | None = None,
    note: str = "",
    ideal_week: dict[str, Any] | None = None,
    write_calendar: bool = True,
    write_excel: bool = True,
    dry_run: bool = False,
    client: GraphClient | None = None,
) -> dict[str, Any]:
    """Log manual work hours (on-site physical + non-physical WFH/commute/OOO) to local store, Outlook, and Excel."""
    items_override: list[dict[str, Any]] | None = None
    if bonus_items_override is not None:
        items_override = normalize_bonus_items(bonus_items_override)
    if bonus_hours_override is not None:
        bonus_override_val: float | None = float(bonus_hours_override)
        if bonus_override_val < 0 or bonus_override_val > 12:
            raise ValueError("Přípočet (bonus_hours) musí být v rozsahu 0 až 12 h.")
    elif items_override is not None:
        bonus_override_val = resolve_bonus_hours(0.0, items_override)
        if bonus_override_val > 12:
            raise ValueError("Součet hodin mimo pracoviště nesmí překročit 12 h.")
    else:
        bonus_override_val = None

    mode = (excel_mode or "auto").strip().lower()
    if mode not in ("auto", "exact"):
        mode = "auto"

    start_hm = _parse_time_cell(start_time) if start_time.strip() else None
    if start_hm is None:
        _planned, def_h, def_m, _span = ideal_week_day_plan(
            ideal_week,
            target_date,
            default_hours=8.0,
            default_start_hour=cfg.hours.default_start_hour,
        )
        start_hm = (def_h, def_m)

    start_dt = datetime.combine(target_date, time(start_hm[0], start_hm[1]))

    end_hm = _parse_time_cell(end_time) if end_time.strip() else None
    if end_hm is not None:
        end_dt = datetime.combine(target_date, time(end_hm[0], end_hm[1]))
        if end_dt <= start_dt:
            raise ValueError("Čas 'do' musí být později než čas 'od'.")
        physical_minutes = (end_dt - start_dt).total_seconds() / 60.0
    elif hours is not None and float(hours) > 0:
        start_dt, end_dt = _clamp_window(target_date, start_hm[0], start_hm[1], float(hours))
        physical_minutes = (end_dt - start_dt).total_seconds() / 60.0
    elif (hours is not None and float(hours) == 0) or (not end_time.strip() and hours is None):
        if mode == "auto" and bonus_override_val is not None and bonus_override_val > 0:
            end_dt = start_dt
            physical_minutes = 0.0
        else:
            raise ValueError(
                "Zadejte buď čas v práci (od–do / hodiny), nebo hodiny mimo pracoviště (WFH / dojíždění / příprava)."
            )
    else:
        raise ValueError(
            "Zadejte buď čas v práci (od–do / hodiny), nebo hodiny mimo pracoviště (WFH / dojíždění / příprava)."
        )

    if physical_minutes < 0 or physical_minutes > 24 * 60:
        raise ValueError("Neplatný rozsah odpracovaného času.")

    carryover_in = store.get_carryover_in(target_date)
    working = is_cz_working_day(target_date)
    h_name = cz_holiday_name(target_date)

    effective_items: list[dict[str, Any]] = (
        list(items_override)
        if items_override is not None
        else (list(cfg.hours.bonus_items) if bonus_override_val is None else [])
    )

    applied_bonus = 0.0
    step = 0.5 if float(cfg.hours.rounding_step) <= 0.5 else 1.0
    if mode == "exact":
        earned_exact = round(
            min(
                float(cfg.hours.max_hours_per_day),
                max(step, round_hours_step(physical_minutes / 60.0, step=step, mode=cfg.hours.rounding_mode)),
            ),
            2,
        )
        if cfg.hours.skip_weekends_and_holidays and not working:
            allocation = DailyExcelAllocation(
                target_date=target_date,
                is_working_day=False,
                holiday_name=h_name,
                physical_minutes=physical_minutes,
                earned_hours=earned_exact,
                carryover_in=carryover_in,
                excel_hours=0.0,
                carryover_out=round(carryover_in + earned_exact, 2),
            )
        else:
            available = round(carryover_in + earned_exact, 2)
            excel_h = round(min(float(cfg.hours.max_hours_per_day), available), 2)
            allocation = DailyExcelAllocation(
                target_date=target_date,
                is_working_day=working,
                holiday_name=h_name,
                physical_minutes=physical_minutes,
                earned_hours=earned_exact,
                carryover_in=carryover_in,
                excel_hours=excel_h,
                carryover_out=round(max(0.0, available - excel_h), 2),
            )
    elif physical_minutes == 0:
        effective_bonus_cfg = cfg.hours.bonus_hours if bonus_override_val is None else bonus_override_val
        applied_bonus = effective_bonus_cfg if (working or cfg.hours.bonus_on_non_working_days) else 0.0
        earned_non_phys = (
            round_hours_step(applied_bonus, step=step, mode=cfg.hours.rounding_mode)
            if applied_bonus > 0
            else 0.0
        )
        if cfg.hours.skip_weekends_and_holidays and not working:
            allocation = DailyExcelAllocation(
                target_date=target_date,
                is_working_day=False,
                holiday_name=h_name,
                physical_minutes=0.0,
                earned_hours=earned_non_phys,
                carryover_in=carryover_in,
                excel_hours=0.0,
                carryover_out=round(carryover_in + earned_non_phys, 2),
            )
        else:
            available = round(carryover_in + earned_non_phys, 2)
            excel_h = round(min(float(cfg.hours.max_hours_per_day), available), 2)
            allocation = DailyExcelAllocation(
                target_date=target_date,
                is_working_day=working,
                holiday_name=h_name,
                physical_minutes=0.0,
                earned_hours=earned_non_phys,
                carryover_in=carryover_in,
                excel_hours=excel_h,
                carryover_out=round(max(0.0, available - excel_h), 2),
            )
    else:
        effective_bonus_cfg = cfg.hours.bonus_hours if bonus_override_val is None else bonus_override_val
        applied_bonus = effective_bonus_cfg if (working or cfg.hours.bonus_on_non_working_days) else 0.0
        allocation = allocate_excel_day(
            target_date=target_date,
            connected_minutes=physical_minutes,
            carryover_in=carryover_in,
            bonus_hours=effective_bonus_cfg,
            max_hours_per_day=cfg.hours.max_hours_per_day,
            min_wifi_minutes=0,
            rounding_mode=cfg.hours.rounding_mode,
            skip_weekends_and_holidays=cfg.hours.skip_weekends_and_holidays,
            bonus_on_non_working_days=cfg.hours.bonus_on_non_working_days,
            rounding_step=cfg.hours.rounding_step,
        )

    clean_note = note.strip()
    label = f"MANUAL:{clean_note}" if clean_note else "MANUAL"
    warnings: list[str] = []

    if physical_minutes == 0:
        sessions = get_session_tuples(store.get_day(target_date))
        if not dry_run:
            store.save_ledger(target_date, allocation)
    elif dry_run:
        record = store.get_day(target_date)
        sessions = sorted(get_session_tuples(record) + [(start_dt, end_dt, label)], key=lambda x: x[0])
    else:
        record = store.merge_intervals(target_date, [(start_dt, end_dt, label)])
        store.save_ledger(target_date, allocation)
        sessions = get_session_tuples(record)

    # Strictly physical-only Outlook Calendar (WFH / commute / OOO NEVER go to Outlook)
    calendar_status = "skipped"
    calendar_event_id: str | None = None
    if physical_minutes == 0:
        calendar_status = "skipped_non_physical"
    elif write_calendar and cfg.calendar.enabled:
        if client is None:
            calendar_status = "not_connected"
            warnings.append("Microsoft 365 není připojen – zápis do Outlook kalendáře přeskočen (uloženo lokálně).")
        elif dry_run:
            calendar_status = "dry_run"
        else:
            try:
                cal_res = client.sync_physical_calendar_sessions(
                    target_date=target_date,
                    sessions=sessions,
                    calendar_cfg=cfg.calendar,
                    dry_run=False,
                )
                calendar_status = "updated"
                for ev in cal_res:
                    if ev.get("id"):
                        calendar_event_id = str(ev["id"])
            except GraphApiError as exc:
                calendar_status = "error"
                warnings.append(f"Outlook kalendář: {exc}")

    excel_status = "skipped"
    excel_row: int | None = None
    if write_excel:
        if allocation.excel_hours == 0:
            excel_status = "carried_over"
        elif client is None:
            excel_status = "not_connected"
            warnings.append("Microsoft 365 není připojen – zápis do SharePoint Excelu přeskočen (uloženo lokálně).")
        elif not cfg.excel.hours_col:
            excel_status = "missing_hours_col"
            warnings.append("V config.json chybí excel.hours_col – zápis do Excelu přeskočen (spusťte inspect).")
        else:
            try:
                file_info = client.resolve_sharepoint_file(cfg.excel.sharepoint_url)
                used_range = client.get_worksheet_used_range(
                    file_info["drive_id"],
                    file_info["item_id"],
                    cfg.excel.worksheet_name,
                )
                date_col_idx = col_letter_to_index(cfg.excel.date_col) - int(used_range["column_index"])
                excel_row = find_date_row(
                    used_range["values"],
                    target_date,
                    date_col_index=date_col_idx,
                    row_offset=int(used_range["row_index"]) + 1,
                )
                if excel_row is None:
                    excel_status = "row_not_found"
                    warnings.append(f"V listu '{cfg.excel.worksheet_name}' nebyl nalezen řádek pro {target_date.isoformat()}.")
                else:
                    note_parts = [clean_note] if clean_note else []
                    if physical_minutes > 0:
                        note_parts.append(f"V práci ({start_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M')})")
                    if applied_bonus > 0:
                        if effective_items:
                            note_parts.append(f"mimo pracoviště {format_bonus_detail(applied_bonus, effective_items)}")
                        else:
                            note_parts.append(f"přípočet +{applied_bonus:g} h")
                    if allocation.carryover_out > 0:
                        note_parts.append(f"přenos {clean_hours_number(allocation.carryover_out):g} h")
                    client.update_attendance_row(
                        drive_id=file_info["drive_id"],
                        item_id=file_info["item_id"],
                        worksheet_name=cfg.excel.worksheet_name,
                        row_num=excel_row,
                        start_dt=start_dt,
                        end_dt=end_dt,
                        total_hours=clean_hours_number(allocation.excel_hours),
                        excel_cfg=cfg.excel,
                        note_text=", ".join(note_parts),
                        dry_run=dry_run,
                    )
                    excel_status = "dry_run" if dry_run else "updated"
            except GraphApiError as exc:
                excel_status = "error"
                warnings.append(f"SharePoint Excel: {exc}")

    if not dry_run and (excel_row is not None or calendar_event_id is not None):
        store.update_last_sync(
            target_date=target_date,
            hours=clean_hours_number(allocation.excel_hours),
            excel_row=excel_row,
            calendar_event_id=calendar_event_id,
        )

    summary_parts: list[str] = []
    if physical_minutes == 0:
        summary_parts.append("Outlook beze změny (jen práce mimo pracoviště)")
    elif calendar_status in ("updated", "dry_run"):
        phys_clean = clean_hours_number(physical_minutes / 60.0)
        summary_parts.append(f"Outlook {start_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M')} ({phys_clean:g} h)")
    elif calendar_status == "not_connected":
        summary_parts.append("Outlook čeká na připojení M365")

    excel_clean = clean_hours_number(allocation.excel_hours)
    carry_clean = clean_hours_number(allocation.carryover_out)
    if excel_clean > 0:
        ex_txt = f"Výkaz {excel_clean:g} h"
        if carry_clean > 0:
            ex_txt += f" (přenos +{carry_clean:g} h)"
        summary_parts.append(ex_txt)
    elif carry_clean > 0:
        summary_parts.append(f"Přeneseno +{carry_clean:g} h na další pracovní den")

    summary_text = " · ".join(summary_parts) if summary_parts else "Uloženo."

    return {
        "ok": True,
        "date": target_date.isoformat(),
        "is_working_day": working,
        "start": start_dt.strftime("%H:%M") if physical_minutes > 0 else "",
        "end": end_dt.strftime("%H:%M") if physical_minutes > 0 else "",
        "physical_minutes": round(physical_minutes, 1),
        "physical_hours": round(physical_minutes / 60.0, 2),
        "excel_mode": mode,
        "bonus_hours_applied": round(applied_bonus, 2),
        "bonus_items_applied": effective_items,
        "excel_hours": excel_clean,
        "carryover_in": clean_hours_number(allocation.carryover_in),
        "carryover_out": carry_clean,
        "calendar_status": calendar_status,
        "excel_status": excel_status,
        "excel_row": excel_row,
        "summary_text": summary_text,
        "warnings": warnings,
        "dry_run": dry_run,
    }
