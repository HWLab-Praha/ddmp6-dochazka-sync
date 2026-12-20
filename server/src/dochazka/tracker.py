from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .holidays_cz import holiday_name as cz_holiday_name
from .holidays_cz import is_working_day as is_cz_working_day


def clean_hours_number(value: float) -> int | float:
    r = round(float(value), 2)
    return int(round(r)) if abs(r - round(r)) < 1e-9 else r


def round_hours_step(raw: float, step: float = 0.5, mode: str = "round") -> float:
    s = 0.5 if float(step) <= 0.5 else 1.0
    scaled = float(raw) / s
    m = mode.strip().lower()
    if m == "ceil":
        q = math.ceil(scaled - 1e-9)
    elif m == "floor":
        q = math.floor(scaled + 1e-9)
    else:
        q = math.floor(scaled + 0.5 + 1e-9)
    return round(max(0.0, q * s), 2)


@dataclass(frozen=True)
class DailyExcelAllocation:
    target_date: date
    is_working_day: bool
    holiday_name: str | None
    physical_minutes: float
    earned_hours: float
    carryover_in: float
    excel_hours: float
    carryover_out: float


def _default_day_record(target_date: date) -> dict[str, Any]:
    return {
        "date": target_date.isoformat(),
        "sessions": [],
        "poll_count": 0,
        "last_sync": None,
    }


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _format_iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat()


def _merge_session_list(sessions: list[dict[str, str]]) -> list[dict[str, str]]:
    if not sessions:
        return []
    parsed: list[tuple[datetime, datetime, str]] = []
    for item in sessions:
        start = _parse_iso(item["start"])
        end = _parse_iso(item["end"])
        if end < start:
            end = start
        parsed.append((start, end, str(item.get("ssid", ""))))
    parsed.sort(key=lambda x: (x[0], x[1]))

    merged: list[list[Any]] = []
    for start, end, ssid in parsed:
        if not merged:
            merged.append([start, end, ssid])
            continue
        prev = merged[-1]
        if start <= prev[1]:
            if end > prev[1]:
                prev[1] = end
            if not prev[2] and ssid:
                prev[2] = ssid
        else:
            merged.append([start, end, ssid])

    return [
        {"start": _format_iso(start), "end": _format_iso(end), "ssid": ssid}
        for start, end, ssid in merged
    ]


class AttendanceStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.path)

    def get_day(self, target_date: date) -> dict[str, Any]:
        data = self.load()
        key = target_date.isoformat()
        record = data.get(key)
        if not isinstance(record, dict):
            return _default_day_record(target_date)
        return record

    def record_poll(
        self,
        now: datetime,
        ssid: str,
        poll_interval_minutes: int = 1,
        gap_split_minutes: int = 10,
    ) -> dict[str, Any]:
        data = self.load()
        target_date = now.date()
        key = target_date.isoformat()
        record = data.get(key)
        if not isinstance(record, dict):
            record = _default_day_record(target_date)

        now_clean = now.replace(microsecond=0)
        end_of_day = datetime.combine(target_date, time(23, 59, 59))
        poll_end = min(now_clean + timedelta(minutes=poll_interval_minutes), end_of_day)

        sessions: list[dict[str, str]] = list(record.get("sessions", []))
        if sessions:
            last = sessions[-1]
            last_start = _parse_iso(last["start"])
            last_end = _parse_iso(last["end"])
            if (
                last_start.date() == target_date
                and now_clean >= last_start
                and (now_clean - last_end) <= timedelta(minutes=gap_split_minutes)
            ):
                if poll_end > last_end:
                    last["end"] = _format_iso(poll_end)
                if not last.get("ssid"):
                    last["ssid"] = ssid
            else:
                sessions.append({"start": _format_iso(now_clean), "end": _format_iso(poll_end), "ssid": ssid})
        else:
            sessions.append({"start": _format_iso(now_clean), "end": _format_iso(poll_end), "ssid": ssid})

        record["sessions"] = _merge_session_list(sessions)
        record["poll_count"] = int(record.get("poll_count", 0)) + 1
        data[key] = record
        self.save(data)
        return record

    def merge_intervals(
        self,
        target_date: date,
        intervals: list[tuple[datetime, datetime, str]],
    ) -> dict[str, Any]:
        data = self.load()
        key = target_date.isoformat()
        record = data.get(key)
        if not isinstance(record, dict):
            record = _default_day_record(target_date)

        sessions: list[dict[str, str]] = list(record.get("sessions", []))
        for start, end, ssid in intervals:
            if end <= start:
                continue
            sessions.append({"start": _format_iso(start), "end": _format_iso(end), "ssid": ssid})

        record["sessions"] = _merge_session_list(sessions)
        data[key] = record
        self.save(data)
        return record

    def set_sessions(
        self,
        target_date: date,
        intervals: list[tuple[datetime, datetime, str]],
    ) -> dict[str, Any]:
        data = self.load()
        key = target_date.isoformat()
        record = data.get(key)
        if not isinstance(record, dict):
            record = _default_day_record(target_date)

        sessions = [
            {"start": _format_iso(start), "end": _format_iso(end), "ssid": ssid}
            for start, end, ssid in intervals
            if end > start
        ]
        record["sessions"] = _merge_session_list(sessions)
        record["poll_count"] = len(record["sessions"])
        data[key] = record
        self.save(data)
        return record

    def get_carryover_in(self, target_date: date) -> float:
        data = self.load()
        latest_date: date | None = None
        latest_out = 0.0
        for key, record in data.items():
            if not isinstance(record, dict):
                continue
            ledger = record.get("ledger")
            if not isinstance(ledger, dict) or "carryover_out" not in ledger:
                continue
            try:
                rec_date = date.fromisoformat(key)
            except ValueError:
                continue
            if rec_date >= target_date:
                continue
            if latest_date is None or rec_date > latest_date:
                latest_date = rec_date
                latest_out = float(ledger["carryover_out"])
        return max(0.0, round(latest_out, 2))

    def get_latest_ledger_date_before(self, target_date: date) -> date | None:
        data = self.load()
        latest_date: date | None = None
        for key, record in data.items():
            if not isinstance(record, dict):
                continue
            ledger = record.get("ledger")
            if not isinstance(ledger, dict) or "carryover_out" not in ledger:
                continue
            try:
                rec_date = date.fromisoformat(key)
            except ValueError:
                continue
            if rec_date >= target_date:
                continue
            if latest_date is None or rec_date > latest_date:
                latest_date = rec_date
        return latest_date

    def save_ledger(self, target_date: date, allocation: DailyExcelAllocation) -> dict[str, Any]:
        data = self.load()
        key = target_date.isoformat()
        record = data.get(key)
        if not isinstance(record, dict):
            record = _default_day_record(target_date)

        record["ledger"] = {
            "carryover_in": clean_hours_number(allocation.carryover_in),
            "earned_hours": clean_hours_number(allocation.earned_hours),
            "excel_hours": clean_hours_number(allocation.excel_hours),
            "carryover_out": clean_hours_number(allocation.carryover_out),
            "is_working_day": bool(allocation.is_working_day),
            "holiday_name": allocation.holiday_name,
        }
        data[key] = record
        self.save(data)
        return record

    def record_checkin(self, now: datetime, ssid: str = "Work-WiFi") -> dict[str, Any]:
        data = self.load()
        target_date = now.date()
        key = target_date.isoformat()
        record = data.get(key)
        if not isinstance(record, dict):
            record = _default_day_record(target_date)

        now_clean = now.replace(microsecond=0)
        if not isinstance(record.get("open_checkin"), dict):
            record["open_checkin"] = {
                "start": _format_iso(now_clean),
                "ssid": ssid.strip() or "Work-WiFi",
            }
            record["poll_count"] = int(record.get("poll_count", 0)) + 1
        data[key] = record
        self.save(data)
        return record

    def record_checkout(self, now: datetime, ssid: str = "") -> dict[str, Any]:
        data = self.load()
        target_date = now.date()
        key = target_date.isoformat()
        record = data.get(key)
        if not isinstance(record, dict):
            record = _default_day_record(target_date)

        now_clean = now.replace(microsecond=0)
        open_ci = record.get("open_checkin")
        if isinstance(open_ci, dict) and open_ci.get("start"):
            start_dt = _parse_iso(str(open_ci["start"]))
            sess_ssid = str(open_ci.get("ssid") or ssid or "Work-WiFi")
            if now_clean > start_dt:
                sessions: list[dict[str, str]] = list(record.get("sessions", []))
                sessions.append({"start": _format_iso(start_dt), "end": _format_iso(now_clean), "ssid": sess_ssid})
                record["sessions"] = _merge_session_list(sessions)
            record.pop("open_checkin", None)
        else:
            # Check if previous day had an unclosed checkin spanning midnight
            prev_key = (target_date - timedelta(days=1)).isoformat()
            prev_rec = data.get(prev_key)
            if isinstance(prev_rec, dict) and isinstance(prev_rec.get("open_checkin"), dict):
                prev_ci = prev_rec.pop("open_checkin")
                prev_start = _parse_iso(str(prev_ci["start"]))
                prev_end = datetime.combine(target_date - timedelta(days=1), time(23, 59, 59))
                prev_ssid = str(prev_ci.get("ssid") or ssid or "Work-WiFi")
                if prev_end > prev_start:
                    prev_sessions: list[dict[str, str]] = list(prev_rec.get("sessions", []))
                    prev_sessions.append({"start": _format_iso(prev_start), "end": _format_iso(prev_end), "ssid": prev_ssid})
                    prev_rec["sessions"] = _merge_session_list(prev_sessions)
                data[prev_key] = prev_rec
                day_start = datetime.combine(target_date, time.min)
                if now_clean > day_start:
                    sessions = list(record.get("sessions", []))
                    sessions.append({"start": _format_iso(day_start), "end": _format_iso(now_clean), "ssid": prev_ssid})
                    record["sessions"] = _merge_session_list(sessions)

        data[key] = record
        self.save(data)
        return record

    def record_toggle(
        self,
        now: datetime,
        ssid: str = "NFC",
        debounce_seconds: int = 30,
    ) -> tuple[str, dict[str, Any]]:
        """Toggle check-in/check-out with debounce protection against double NFC scans."""
        target_date = now.date()
        key = target_date.isoformat()
        now_clean = now.replace(microsecond=0)
        data = self.load()
        record = data.get(key)
        if not isinstance(record, dict):
            record = _default_day_record(target_date)

        last_toggle_raw = record.get("last_toggle_at")
        if debounce_seconds > 0 and last_toggle_raw:
            try:
                last_toggle_dt = _parse_iso(str(last_toggle_raw))
                if abs((now_clean - last_toggle_dt).total_seconds()) < debounce_seconds:
                    return "debounced", record
            except ValueError:
                pass

        is_open = isinstance(record.get("open_checkin"), dict) and bool(record["open_checkin"].get("start"))
        if is_open:
            updated = self.record_checkout(now_clean, ssid=ssid)
            action = "checkout"
        else:
            updated = self.record_checkin(now_clean, ssid=ssid)
            action = "checkin"

        data2 = self.load()
        rec2 = data2.get(key) if isinstance(data2.get(key), dict) else updated
        rec2["last_toggle_at"] = _format_iso(now_clean)
        data2[key] = rec2
        self.save(data2)
        return action, rec2

    def update_last_sync(
        self,
        target_date: date,
        hours: float | int,
        excel_row: int | None = None,
        calendar_event_id: str | None = None,
    ) -> dict[str, Any]:
        data = self.load()
        key = target_date.isoformat()
        record = data.get(key)
        if not isinstance(record, dict):
            record = _default_day_record(target_date)

        prev_sync = record.get("last_sync") if isinstance(record.get("last_sync"), dict) else {}
        record["last_sync"] = {
            "synced_at": _format_iso(datetime.now()),
            "hours": clean_hours_number(hours),
            "excel_row": excel_row if excel_row is not None else prev_sync.get("excel_row"),
            "calendar_event_id": (
                calendar_event_id if calendar_event_id is not None else prev_sync.get("calendar_event_id")
            ),
        }
        data[key] = record
        self.save(data)
        return record


def _effective_sessions(day_record: dict[str, Any], now: datetime | None = None) -> list[dict[str, str]]:
    raw_sessions = day_record.get("sessions", [])
    sessions: list[dict[str, str]] = list(raw_sessions) if isinstance(raw_sessions, list) else []

    open_ci = day_record.get("open_checkin")
    if isinstance(open_ci, dict) and open_ci.get("start"):
        start_dt = _parse_iso(str(open_ci["start"]))
        ref_now = now.replace(microsecond=0) if now is not None else datetime.now().replace(microsecond=0)
        end_of_day = datetime.combine(start_dt.date(), time(23, 59, 59))
        cap_end = min(ref_now, end_of_day) if ref_now.date() == start_dt.date() else end_of_day
        if cap_end > start_dt:
            sessions.append(
                {
                    "start": _format_iso(start_dt),
                    "end": _format_iso(cap_end),
                    "ssid": str(open_ci.get("ssid", "Work-WiFi")),
                }
            )
    return _merge_session_list(sessions)


def total_connected_minutes(
    day_record: dict[str, Any],
    poll_interval_minutes: int = 1,
    now: datetime | None = None,
) -> float:
    merged = _effective_sessions(day_record, now=now)
    if not merged:
        return 0.0
    total = 0.0
    for item in merged:
        start = _parse_iso(item["start"])
        end = _parse_iso(item["end"])
        duration_min = (end - start).total_seconds() / 60.0
        total += max(duration_min, float(poll_interval_minutes))
    return total


def get_first_seen(day_record: dict[str, Any], now: datetime | None = None) -> datetime | None:
    merged = _effective_sessions(day_record, now=now)
    return _parse_iso(merged[0]["start"]) if merged else None


def get_primary_ssid(day_record: dict[str, Any], fallback: str = "work-wifi") -> str:
    merged = _effective_sessions(day_record)
    if not merged:
        return fallback
    for item in merged:
        ssid = str(item.get("ssid", "")).strip()
        if ssid:
            return ssid
    return fallback


def get_session_tuples(
    day_record: dict[str, Any],
    now: datetime | None = None,
) -> list[tuple[datetime, datetime, str]]:
    merged = _effective_sessions(day_record, now=now)
    if not merged:
        return []
    result: list[tuple[datetime, datetime, str]] = []
    for item in merged:
        start = _parse_iso(item["start"])
        end = _parse_iso(item["end"])
        if end > start:
            result.append((start, end, str(item.get("ssid", ""))))
    return result


def compute_earned_hours(
    connected_minutes: float,
    target_date: date,
    bonus_hours: float = 3.0,
    min_wifi_minutes: int = 15,
    rounding_mode: str = "round",
    bonus_on_non_working_days: bool = True,
    rounding_step: float = 0.5,
) -> float:
    if connected_minutes < min_wifi_minutes or connected_minutes <= 0:
        return 0.0

    step = 0.5 if float(rounding_step) <= 0.5 else 1.0
    working = is_cz_working_day(target_date)
    effective_bonus = bonus_hours if (working or bonus_on_non_working_days) else 0.0
    raw = connected_minutes / 60.0 + effective_bonus
    rounded = round_hours_step(raw, step=step, mode=rounding_mode)
    return round(max(step, rounded), 2)


def allocate_excel_day(
    target_date: date,
    connected_minutes: float,
    carryover_in: float = 0.0,
    bonus_hours: float = 3.0,
    max_hours_per_day: int = 12,
    min_wifi_minutes: int = 15,
    rounding_mode: str = "round",
    skip_weekends_and_holidays: bool = True,
    bonus_on_non_working_days: bool = True,
    rounding_step: float = 0.5,
) -> DailyExcelAllocation:
    h_name = cz_holiday_name(target_date)
    working = True if not skip_weekends_and_holidays else is_cz_working_day(target_date)
    earned = compute_earned_hours(
        connected_minutes=connected_minutes,
        target_date=target_date,
        bonus_hours=bonus_hours,
        min_wifi_minutes=min_wifi_minutes,
        rounding_mode=rounding_mode,
        bonus_on_non_working_days=bonus_on_non_working_days,
        rounding_step=rounding_step,
    )
    safe_carry_in = max(0.0, round(float(carryover_in), 2))
    if not working:
        return DailyExcelAllocation(
            target_date=target_date,
            is_working_day=False,
            holiday_name=h_name,
            physical_minutes=connected_minutes,
            earned_hours=earned,
            carryover_in=safe_carry_in,
            excel_hours=0.0,
            carryover_out=round(safe_carry_in + earned, 2),
        )

    available = round(safe_carry_in + earned, 2)
    excel_hours = round(min(float(max_hours_per_day), available), 2)
    carryover_out = round(max(0.0, available - excel_hours), 2)
    return DailyExcelAllocation(
        target_date=target_date,
        is_working_day=True,
        holiday_name=h_name,
        physical_minutes=connected_minutes,
        earned_hours=earned,
        carryover_in=safe_carry_in,
        excel_hours=excel_hours,
        carryover_out=carryover_out,
    )


def compute_billable_hours(
    connected_minutes: float,
    bonus_hours: float = 2.0,
    max_hours: int = 12,
    min_wifi_minutes: int = 15,
    rounding_mode: str = "round",
    rounding_step: float = 1.0,
) -> int | float:
    if connected_minutes < min_wifi_minutes or connected_minutes <= 0:
        return 0

    step = 0.5 if float(rounding_step) <= 0.5 else 1.0
    raw = connected_minutes / 60.0 + bonus_hours
    rounded = round_hours_step(raw, step=step, mode=rounding_mode)
    return clean_hours_number(min(float(max_hours), max(step, rounded)))


def compute_event_window(
    target_date: date,
    first_seen: datetime | None,
    total_hours: float | int,
    default_start_hour: int = 8,
    round_start_minutes: int = 15,
) -> tuple[datetime, datetime]:
    if first_seen is not None and first_seen.date() == target_date:
        minute_bucket = (first_seen.minute // round_start_minutes) * round_start_minutes
        start = datetime(target_date.year, target_date.month, target_date.day, first_seen.hour, minute_bucket)
    else:
        start = datetime(target_date.year, target_date.month, target_date.day, default_start_hour, 0)

    end = start + timedelta(hours=total_hours)
    latest_end = datetime(target_date.year, target_date.month, target_date.day, 23, 0)
    if end > datetime(target_date.year, target_date.month, target_date.day, 23, 59):
        end = latest_end
        start = end - timedelta(hours=total_hours)
        earliest_start = datetime(target_date.year, target_date.month, target_date.day, 0, 0)
        if start < earliest_start:
            start = earliest_start

    return start, end
