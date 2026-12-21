from __future__ import annotations

import base64
import io
import json
import socket
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
SRC = SERVER / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from dochazka.cli import main as cli_main, sync_team_for_date  # noqa: E402
from dochazka.ideal_week import (  # noqa: E402
    list_employee_sheets,
    list_workbook_sheets,
    parse_ideal_week_xlsx_bytes,
    sync_users_from_shared_plan,
    validate_ideal_week,
)
from dochazka.web_auth import (  # noqa: E402
    AuthAccount,
    SessionManager,
    WebAuthStore,
    parse_bookstack_tsv,
    verify_bcrypt_password,
)
from dochazka.mqtt_client import (  # noqa: E402
    MqttPresenceListener,
    build_connect_packet,
    build_subscribe_packet,
    handle_mqtt_message,
    parse_publish_packet,
)
from dochazka.presence import (  # noqa: E402
    LanPresencePoller,
    dispatch_nfc_scan,
    merge_presence_intervals,
    normalize_mac,
    normalize_tag_id,
    parse_dnsmasq_leases,
    parse_isc_dhcp_leases,
    read_proc_net_arp,
)
from dochazka.reconcile import (  # noqa: E402
    apply_monthly_topup,
    backfill_calendar_from_excel,
    compute_monthly_shortfall,
    dedupe_calendar_events,
    extract_timesheet_rows,
    find_duplicate_calendar_events,
    log_manual_work_entry,
)
from dochazka.config import CalendarConfig, ExcelConfig, HomeAssistantConfig, load_config  # noqa: E402
from dochazka.daemon import next_sync_datetime  # noqa: E402
from dochazka.graph_client import (  # noqa: E402
    EXCEL_EPOCH,
    GraphApiError,
    GraphClient,
    col_letter_to_index,
    encode_sharepoint_url,
    excel_serial_to_date,
    find_date_row,
    index_to_col_letter,
    sync_marker,
)
from dochazka.holidays_cz import (  # noqa: E402
    czech_public_holidays,
    easter_sunday,
    is_czech_holiday,
    is_working_day,
    next_working_day,
)
from dochazka.home_assistant import (  # noqa: E402
    HomeAssistantClient,
    extract_matching_intervals_from_history,
)
from dochazka.tracker import (  # noqa: E402
    AttendanceStore,
    DailyExcelAllocation,
    allocate_excel_day,
    compute_billable_hours,
    compute_earned_hours,
    compute_event_window,
    get_session_tuples,
    total_connected_minutes,
)
from dochazka.users import UserProfile, UserRegistry, build_user_config, validate_user_id  # noqa: E402
from dochazka.web import create_server  # noqa: E402
from dochazka.wifi import (  # noqa: E402
    find_matching_ssid,
    matches_target_wifi,
    parse_netsh_wlan_output,
    parse_wlan_eventlog_entries,
)


# --- Wi-Fi parsing & matching tests ---

def test_parse_netsh_english_excludes_bssid() -> None:
    sample = """
There is 1 interface on the system:

    Name                   : WiFi
    Description            : RZ616 Wi-Fi 6E 160MHz
    State                  : connected
    SSID                   : Office-WiFi-5G
    AP BSSID               : 80:23:95:8b:a3:7b
    Signal                 : 76%
"""
    ifaces = parse_netsh_wlan_output(sample)
    assert len(ifaces) == 1
    assert ifaces[0].name == "WiFi"
    assert ifaces[0].is_connected is True
    assert ifaces[0].ssid == "Office-WiFi-5G"


def test_parse_netsh_czech_and_disconnected() -> None:
    sample = """
    Název                  : Wi-Fi
    Stav                   : připojeno
    SSID                   : Office
    BSSID                  : aa:bb:cc:dd:ee:ff

    Název                  : Wi-Fi 2
    Stav                   : odpojeno
    SSID                   : OldNet
"""
    ifaces = parse_netsh_wlan_output(sample)
    assert len(ifaces) == 2
    assert ifaces[0].is_connected is True
    assert ifaces[0].ssid == "Office"
    assert ifaces[1].is_connected is False


def test_matches_target_wifi() -> None:
    assert matches_target_wifi("Office-WiFi-5G", ["office"], match_mode="substring") is True
    assert matches_target_wifi("Office-WiFi-5G", ["office"], match_mode="exact") is False
    assert matches_target_wifi("office", ["Office"], match_mode="exact") is True
    assert matches_target_wifi("HomeWiFi", ["office"], match_mode="substring") is False
    assert find_matching_ssid(["HomeWiFi", "Lab_Office"], ["office"], "substring") == "Lab_Office"


def test_parse_wlan_eventlog_entries() -> None:
    target_date = date(2026, 12, 20)
    entries = [
        {"TimeCreated": "2026-12-20T09:00:00", "Id": 8001, "Message": "SSID: Office-5G\nStatus: OK"},
        {"TimeCreated": "2026-12-20T10:30:00", "Id": 8003, "Message": "SSID: Office-5G\nReason: Left"},
        {"TimeCreated": "2026-12-20T11:00:00", "Id": 8001, "Message": "SSID: OtherNet\nStatus: OK"},
        {"TimeCreated": "2026-12-20T13:00:00", "Id": 8001, "Message": "SSID: Office-5G\nStatus: OK"},
    ]
    intervals = parse_wlan_eventlog_entries(
        entries,
        target_date=target_date,
        targets=["office"],
        match_mode="substring",
        now=datetime(2026, 12, 20, 15, 0, 0),
    )
    assert len(intervals) == 2
    assert intervals[0] == (datetime(2026, 12, 20, 9, 0), datetime(2026, 12, 20, 10, 30), "Office-5G")
    assert intervals[1] == (datetime(2026, 12, 20, 13, 0), datetime(2026, 12, 20, 15, 0), "Office-5G")


# --- Tracker & calculation tests ---

def test_compute_billable_hours_rules() -> None:
    # Below threshold -> 0 (no +2h on days off)
    assert compute_billable_hours(0, bonus_hours=2, max_hours=12, min_wifi_minutes=15) == 0
    assert compute_billable_hours(14, bonus_hours=2, max_hours=12, min_wifi_minutes=15) == 0
    # Exact +2h
    assert compute_billable_hours(180, bonus_hours=2, max_hours=12, min_wifi_minutes=15) == 5
    # Half-up rounding
    assert compute_billable_hours(210, bonus_hours=2, max_hours=12, rounding_mode="round") == 6  # 5.5 -> 6
    assert compute_billable_hours(209, bonus_hours=2, max_hours=12, rounding_mode="round") == 5  # 5.483 -> 5
    # Ceil & floor
    assert compute_billable_hours(181, bonus_hours=2, max_hours=12, rounding_mode="ceil") == 6
    assert compute_billable_hours(239, bonus_hours=2, max_hours=12, rounding_mode="floor") == 5
    # Max 12h cap
    assert compute_billable_hours(700, bonus_hours=2, max_hours=12, rounding_mode="round") == 12
    assert compute_billable_hours(1200, bonus_hours=2, max_hours=12, rounding_mode="ceil") == 12


def test_compute_event_window_normal_and_midnight_clamp() -> None:
    d = date(2026, 12, 20)
    start, end = compute_event_window(d, datetime(2026, 12, 20, 9, 23), total_hours=6, round_start_minutes=15)
    assert start == datetime(2026, 12, 20, 9, 15)
    assert end == datetime(2026, 12, 20, 15, 15)

    start_late, end_late = compute_event_window(d, datetime(2026, 12, 20, 19, 30), total_hours=8)
    assert end_late == datetime(2026, 12, 20, 23, 0)
    assert start_late == datetime(2026, 12, 20, 15, 0)

    start_default, end_default = compute_event_window(d, None, total_hours=5, default_start_hour=8)
    assert start_default == datetime(2026, 12, 20, 8, 0)
    assert end_default == datetime(2026, 12, 20, 13, 0)


def test_attendance_store_poll_merging_and_gap_split(tmp_path: Path) -> None:
    store = AttendanceStore(tmp_path / "log.json")
    base = datetime(2026, 12, 20, 9, 0, 0)
    store.record_poll(base, "Office", poll_interval_minutes=1, gap_split_minutes=10)
    store.record_poll(base + timedelta(minutes=1), "Office", poll_interval_minutes=1, gap_split_minutes=10)
    store.record_poll(base + timedelta(minutes=5), "Office", poll_interval_minutes=1, gap_split_minutes=10)
    # Gap > 10 min creates a new session
    store.record_poll(base + timedelta(minutes=30), "Office", poll_interval_minutes=1, gap_split_minutes=10)

    rec = store.get_day(date(2026, 12, 20))
    assert rec["poll_count"] == 4
    assert len(rec["sessions"]) == 2
    assert total_connected_minutes(rec) == pytest.approx(7.0)  # 6 min + 1 min

    # Backfill overlapping interval should merge cleanly
    store.merge_intervals(
        date(2026, 12, 20),
        [(datetime(2026, 12, 20, 9, 3), datetime(2026, 12, 20, 9, 40), "Office")],
    )
    rec2 = store.get_day(date(2026, 12, 20))
    assert len(rec2["sessions"]) == 1
    assert total_connected_minutes(rec2) == pytest.approx(40.0)


# --- Graph helpers & mocked client tests ---

def test_encode_sharepoint_url() -> None:
    url = "https://contoso.sharepoint.com/:x:/s/zamestnanci/EXAMPLE_SHARE_TOKEN"
    encoded = encode_sharepoint_url(url)
    assert encoded.startswith("u!")
    assert "=" not in encoded
    padded = encoded[2:] + "=" * ((4 - len(encoded[2:]) % 4) % 4)
    assert base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8") == url


def test_column_helpers() -> None:
    assert col_letter_to_index("A") == 0
    assert col_letter_to_index("Z") == 25
    assert col_letter_to_index("AA") == 26
    assert index_to_col_letter(0) == "A"
    assert index_to_col_letter(25) == "Z"
    assert index_to_col_letter(26) == "AA"


def test_find_date_row_variants() -> None:
    target = date(2026, 9, 14)
    serial = (target - EXCEL_EPOCH).days
    assert excel_serial_to_date(serial) == target

    # Excel serial date
    assert find_date_row([["Datum"], [serial - 1], [serial]], target, date_col_index=0, row_offset=1) == 3

    # Czech date string
    assert find_date_row([["Datum"], ["13.09.2026"], ["14. 9. 2026"]], target, date_col_index=0, row_offset=1) == 3

    # Vertical Czech month-header + day-number layout
    rows = [
        ["Srpen 2026", ""],
        [14, ""],
        ["Září 2026", ""],
        [1, "Po"],
        [14, "Po"],
    ]
    assert find_date_row(rows, target, date_col_index=0, row_offset=1) == 5


def _make_response(status_code: int = 200, json_data: dict[str, Any] | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.headers = {}
    resp.content = b"{}" if json_data is not None else b""
    resp.text = ""
    resp.reason = "OK" if resp.ok else "ERROR"
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


def test_formula_protection_blocks_overwrite() -> None:
    session = MagicMock()
    session.request.return_value = _make_response(200, {"formulas": [["=SUM(B2:B5)"]]})
    client = GraphClient("fake-token", session=session)
    with pytest.raises(GraphApiError, match="vzorec"):
        client.patch_cell_value("d1", "i1", "Prijmeni", "E10", 8, protect_formulas=True)
    # Only GET was called, never PATCH
    assert session.request.call_count == 1
    assert session.request.call_args.kwargs["method"] == "GET"


def test_update_attendance_row_patches_cells() -> None:
    session = MagicMock()
    session.request.side_effect = [
        _make_response(200, {"formulas": [[""]]}),  # GET check E10
        _make_response(200, {}),  # PATCH E10
        _make_response(200, {"formulas": [[""]]}),  # GET check F10
        _make_response(200, {}),  # PATCH F10
    ]
    client = GraphClient("fake-token", session=session)
    excel_cfg = ExcelConfig(
        sharepoint_url="https://example.com",
        worksheet_name="Prijmeni",
        date_col="A",
        hours_col="E",
        start_col="",
        end_col="",
        note_col="F",
        protect_formulas=True,
        time_format="%H:%M",
    )
    results = client.update_attendance_row(
        "d1",
        "i1",
        "Prijmeni",
        10,
        datetime(2026, 12, 20, 9, 0),
        datetime(2026, 12, 20, 15, 0),
        6,
        excel_cfg,
        note_text="Office",
    )
    assert len(results) == 2
    assert results[0] == {"address": "Prijmeni!E10", "value": 6, "dry_run": False}
    assert results[1] == {"address": "Prijmeni!F10", "value": "Office", "dry_run": False}
    patch_call = session.request.call_args_list[1].kwargs
    assert patch_call["method"] == "PATCH"
    assert patch_call["json"] == {"values": [[6]]}


def test_update_attendance_row_requires_column_config() -> None:
    client = GraphClient("fake-token", session=MagicMock())
    excel_cfg = ExcelConfig(
        sharepoint_url="https://example.com",
        worksheet_name="Prijmeni",
        date_col="A",
        hours_col="",
        start_col="",
        end_col="",
        note_col="",
        protect_formulas=True,
        time_format="%H:%M",
    )
    with pytest.raises(GraphApiError, match="inspect"):
        client.update_attendance_row(
            "d1",
            "i1",
            "Prijmeni",
            10,
            datetime(2026, 12, 20, 9, 0),
            datetime(2026, 12, 20, 15, 0),
            6,
            excel_cfg,
        )


def test_upsert_calendar_event_create_and_idempotent_update() -> None:
    cal_cfg = CalendarConfig(
        enabled=True,
        subject="Práce – Kancelář",
        timezone="Europe/Prague",
        show_as="busy",
        location="Office",
    )
    target = date(2026, 12, 20)
    marker = sync_marker(target)

    # Case 1: no existing event -> GET calendarView returns empty -> POST /me/events
    session_create = MagicMock()
    session_create.request.side_effect = [
        _make_response(200, {"value": []}),
        _make_response(201, {"id": "evt-123"}),
    ]
    client_create = GraphClient("fake-token", session=session_create)
    res1 = client_create.upsert_calendar_event(
        target,
        datetime(2026, 12, 20, 9, 0),
        datetime(2026, 12, 20, 15, 0),
        6,
        240.0,
        "Office",
        cal_cfg,
    )
    assert res1["action"] == "created"
    assert res1["id"] == "evt-123"
    post_body = session_create.request.call_args_list[1].kwargs["json"]
    assert marker in post_body["body"]["content"]

    # Case 2: existing marked event found via calendarView -> PATCH /me/events/evt-123
    session_update = MagicMock()
    session_update.request.side_effect = [
        _make_response(200, {"value": [{"id": "evt-123", "body": {"content": f"test {marker}"}}]}),
        _make_response(200, {"id": "evt-123"}),
    ]
    client_update = GraphClient("fake-token", session=session_update)
    res2 = client_update.upsert_calendar_event(
        target,
        datetime(2026, 12, 20, 9, 0),
        datetime(2026, 12, 20, 16, 0),
        7,
        300.0,
        "Office",
        cal_cfg,
    )
    assert res2["action"] == "updated"
    assert res2["id"] == "evt-123"
    assert session_update.request.call_args_list[1].kwargs["method"] == "PATCH"


def test_config_loads_and_strips_reserved_scopes() -> None:
    cfg = load_config(SERVER / "config.example.json")
    assert cfg.source == "home_assistant"
    assert cfg.excel.worksheet_name == "Prijmeni"
    assert cfg.hours.bonus_hours == 3.0
    assert cfg.hours.max_hours_per_day == 12
    assert cfg.hours.skip_weekends_and_holidays is True
    assert cfg.hours.bonus_on_non_working_days is True
    assert "offline_access" not in cfg.auth.scopes
    assert "openid" not in cfg.auth.scopes
    assert "profile" not in cfg.auth.scopes


def test_config_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCHAZKA_SOURCE", "windows_wifi")
    monkeypatch.setenv("HA_URL", "http://192.0.2.50:8123/")
    monkeypatch.setenv("HA_TOKEN", "secret-token")
    monkeypatch.setenv("HA_ENTITY_ID", "sensor.phone_wifi_connection")
    monkeypatch.setenv("HA_VERIFY_SSL", "false")
    monkeypatch.setenv("SYNC_TIME", "21:30")

    cfg = load_config(SERVER / "config.example.json")
    assert cfg.source == "windows_wifi"
    assert cfg.home_assistant.url == "http://192.0.2.50:8123"
    assert cfg.home_assistant.token == "secret-token"
    assert cfg.home_assistant.entity_id == "sensor.phone_wifi_connection"
    assert cfg.home_assistant.verify_ssl is False
    assert cfg.scheduler.sync_time == "21:30"


def test_ha_extract_intervals_utc_clamp_and_dropout_merge() -> None:
    tz = ZoneInfo("Europe/Prague")  # UTC+1 in December
    target = date(2026, 12, 20)
    history = [
        # Started previous day at 23:00 UTC (= 2026-12-20 00:00? actually 22:30 UTC = 2026-12-19 23:30 local)
        {"state": "Office-WiFi-5G", "last_changed": "2026-12-19T22:30:00+00:00"},
        # 1-minute Wi-Fi blip at 01:00 local (00:00 UTC) -> should merge when max_dropout_minutes=2
        {"state": "<not connected>", "last_changed": "2026-12-20T00:00:00Z"},
        {"state": "Office-WiFi-5G", "last_changed": "2026-12-20T00:01:30Z"},
        # Disconnect at 02:00 local (01:00 UTC)
        {"state": "HomeWiFi", "last_changed": "2026-12-20T01:00:00Z"},
        # Unavailable ignored
        {"state": "unavailable", "last_changed": "2026-12-20T05:00:00Z"},
        # Reconnect at 10:00 local (09:00 UTC), stays open
        {"state": "Office", "last_changed": "2026-12-20T09:00:00Z"},
    ]

    # For "today" at 12:30 local, open interval caps at 12:30
    intervals_today = extract_matching_intervals_from_history(
        history,
        target_date=target,
        targets=["office"],
        match_mode="substring",
        tz=tz,
        max_dropout_minutes=2,
        now_local=datetime(2026, 12, 20, 12, 30, 0),
    )
    assert len(intervals_today) == 2
    assert intervals_today[0] == (datetime(2026, 12, 20, 0, 0, 0), datetime(2026, 12, 20, 2, 0, 0), "Office-WiFi-5G")
    assert intervals_today[1] == (datetime(2026, 12, 20, 10, 0, 0), datetime(2026, 12, 20, 12, 30, 0), "Office")

    # For a past date, open interval caps at 23:59:59
    intervals_past = extract_matching_intervals_from_history(
        history,
        target_date=target,
        targets=["office"],
        match_mode="substring",
        tz=tz,
        max_dropout_minutes=2,
        now_local=datetime(2026, 12, 21, 9, 0, 0),
    )
    assert intervals_past[1][1] == datetime(2026, 12, 20, 23, 59, 59)


def test_ha_discover_and_empty_history_fallback() -> None:
    ha_cfg = HomeAssistantConfig(
        url="http://ha.local:8123",
        token="tok",
        entity_id="sensor.pixel_wifi_connection",
        verify_ssl=True,
        max_dropout_minutes=2,
    )

    session = MagicMock()
    session.get.return_value = _make_response(
        200,
        [
            {"entity_id": "light.kitchen", "state": "on", "attributes": {"friendly_name": "Kitchen"}},
            {"entity_id": "person.jan", "state": "home", "attributes": {"friendly_name": "Jan"}},
            {"entity_id": "sensor.pixel_wifi_connection", "state": "Office", "attributes": {"friendly_name": "Pixel Wi-Fi"}},
            {"entity_id": "sensor.laptop_wifi_ssid", "state": "Home", "attributes": {"friendly_name": "Laptop Wi-Fi"}},
        ],
    )
    # _make_response sets json.return_value to a dict; override with list here
    session.get.return_value.json.return_value = [
        {"entity_id": "light.kitchen", "state": "on", "attributes": {"friendly_name": "Kitchen"}},
        {"entity_id": "person.jan", "state": "home", "attributes": {"friendly_name": "Jan"}},
        {"entity_id": "sensor.pixel_wifi_connection", "state": "Office", "attributes": {"friendly_name": "Pixel Wi-Fi"}},
        {"entity_id": "sensor.laptop_wifi_ssid", "state": "Home", "attributes": {"friendly_name": "Laptop Wi-Fi"}},
    ]
    client = HomeAssistantClient(ha_cfg, session=session)
    found = client.discover_wifi_entities()
    assert [e["entity_id"] for e in found] == [
        "sensor.pixel_wifi_connection",
        "sensor.laptop_wifi_ssid",
        "person.jan",
    ]

    # Empty history for today falls back to live /api/states/{entity_id}
    empty_hist_resp = _make_response(200, {})
    empty_hist_resp.json.return_value = []
    live_resp = _make_response(200, {"entity_id": "sensor.pixel_wifi_connection", "state": "Office-WiFi"})
    session2 = MagicMock()
    session2.get.side_effect = [empty_hist_resp, live_resp]
    client2 = HomeAssistantClient(ha_cfg, session=session2)
    intervals = client2.get_matching_intervals(
        target_date=date(2026, 12, 20),
        targets=["office"],
        match_mode="substring",
        timezone_name="Europe/Prague",
        now_local=datetime(2026, 12, 20, 14, 0, 0),
    )
    assert intervals == [(datetime(2026, 12, 20, 0, 0, 0), datetime(2026, 12, 20, 14, 0, 0), "Office-WiFi")]


def test_attendance_store_set_sessions_preserves_last_sync(tmp_path: Path) -> None:
    store = AttendanceStore(tmp_path / "log.json")
    d = date(2026, 12, 20)
    store.update_last_sync(d, hours=6, excel_row=24, calendar_event_id="evt-1")
    rec = store.set_sessions(
        d,
        [(datetime(2026, 12, 20, 9, 0), datetime(2026, 12, 20, 13, 0), "Office")],
    )
    assert len(rec["sessions"]) == 1
    assert rec["last_sync"]["calendar_event_id"] == "evt-1"
    assert total_connected_minutes(rec) == pytest.approx(240.0)


def test_next_sync_datetime() -> None:
    tz = ZoneInfo("Europe/Prague")
    before = datetime(2026, 12, 20, 18, 0, 0, tzinfo=tz)
    assert next_sync_datetime(before, "22:00") == datetime(2026, 12, 20, 22, 0, 0, tzinfo=tz)

    after = datetime(2026, 12, 20, 22, 0, 0, tzinfo=tz)
    assert next_sync_datetime(after, "22:00") == datetime(2026, 12, 21, 22, 0, 0, tzinfo=tz)


# --- Czech holidays, carryover ledger & physical Outlook sessions ---

def test_czech_holidays_2026_and_next_working_day() -> None:
    holidays_2026 = czech_public_holidays(2026)
    assert len(holidays_2026) == 13
    assert easter_sunday(2026) == date(2026, 4, 5)
    assert is_czech_holiday(date(2026, 4, 3)) is True   # Velký pátek
    assert is_czech_holiday(date(2026, 4, 6)) is True   # Velikonoční pondělí
    assert is_czech_holiday(date(2026, 9, 28)) is True  # Den české státnosti (Monday)
    assert is_czech_holiday(date(2026, 12, 24)) is True
    assert is_czech_holiday(date(2026, 12, 25)) is True
    assert is_czech_holiday(date(2026, 12, 26)) is True

    # Friday 2026-09-25 -> skips Sat 26, Sun 27, Mon 28 (svátek) -> Tuesday 2026-09-29
    assert is_working_day(date(2026, 9, 25)) is True
    assert is_working_day(date(2026, 9, 26)) is False
    assert is_working_day(date(2026, 9, 28)) is False
    assert next_working_day(date(2026, 9, 25)) == date(2026, 9, 29)


def test_multiday_carryover_chain_and_idempotency(tmp_path: Path) -> None:
    store = AttendanceStore(tmp_path / "ledger.json")

    plan_days = [
        # (date, physical_minutes, exp_earned, exp_in, exp_excel, exp_out)
        (date(2026, 9, 25), 600.0, 13, 0, 12, 1),   # Fri: 10h + 3h = 13h -> Excel 12h, carry 1h
        (date(2026, 9, 26), 240.0, 7, 1, 0, 8),     # Sat: 4h + 3h = 7h -> Excel 0h, carry 8h
        (date(2026, 9, 27), 0.0, 0, 8, 0, 8),       # Sun: 0h -> Excel 0h, carry 8h
        (date(2026, 9, 28), 0.0, 0, 8, 0, 8),       # Mon (svátek): Excel 0h, carry 8h
        (date(2026, 9, 29), 360.0, 9, 8, 12, 5),    # Tue: 6h + 3h = 9h + 8h = 17h -> Excel 12h, carry 5h
        (date(2026, 9, 30), 0.0, 0, 5, 5, 0),       # Wed (stayed home): pure carryover -> Excel 5h, carry 0h
    ]

    for day, phys_min, exp_earned, exp_in, exp_excel, exp_out in plan_days:
        carry_in = store.get_carryover_in(day)
        alloc = allocate_excel_day(
            target_date=day,
            connected_minutes=phys_min,
            carryover_in=carry_in,
            bonus_hours=3.0,
            max_hours_per_day=12,
            min_wifi_minutes=15,
            rounding_mode="round",
            skip_weekends_and_holidays=True,
            bonus_on_non_working_days=True,
        )
        assert alloc.carryover_in == exp_in
        assert alloc.earned_hours == exp_earned
        assert alloc.excel_hours == exp_excel
        assert alloc.carryover_out == exp_out
        store.save_ledger(day, alloc)

    # Re-running Tuesday must NOT read Tuesday's own carryover_out
    assert store.get_carryover_in(date(2026, 9, 29)) == 8
    assert store.get_latest_ledger_date_before(date(2026, 9, 30)) == date(2026, 9, 29)
    # Without bonus on non-working days, Saturday 4h earns 4h instead of 7h
    assert compute_earned_hours(240.0, date(2026, 9, 26), bonus_hours=3.0, bonus_on_non_working_days=False) == 4


def test_sync_physical_calendar_sessions_create_update_delete() -> None:
    cal_cfg = CalendarConfig(
        enabled=True,
        subject="Práce – Kancelář",
        timezone="Europe/Prague",
        show_as="busy",
        location="Office",
    )
    target = date(2026, 9, 26)  # Saturday — still recorded truthfully in Outlook!
    marker = sync_marker(target)

    # 1. Create two exact physical sessions
    s1 = (datetime(2026, 9, 26, 9, 12), datetime(2026, 9, 26, 12, 47), "Office")
    s2 = (datetime(2026, 9, 26, 13, 30), datetime(2026, 9, 26, 16, 15), "Office-5G")
    session_create = MagicMock()
    session_create.request.side_effect = [
        _make_response(200, {"value": []}),
        _make_response(201, {"id": "ev-1"}),
        _make_response(201, {"id": "ev-2"}),
    ]
    client = GraphClient("fake-token", session=session_create)
    res = client.sync_physical_calendar_sessions(target, [s1, s2], cal_cfg)
    assert [r["action"] for r in res] == ["created", "created"]
    first_post = session_create.request.call_args_list[1].kwargs["json"]
    assert first_post["start"]["dateTime"] == "2026-09-26T09:12:00"
    assert first_post["end"]["dateTime"] == "2026-09-26T12:47:00"
    assert marker in first_post["body"]["content"]

    # 2. Re-sync with only 1 session -> updates ev-1 and deletes stale ev-2
    session_shrink = MagicMock()
    session_shrink.request.side_effect = [
        _make_response(
            200,
            {
                "value": [
                    {"id": "ev-1", "start": {"dateTime": "2026-09-26T09:12:00"}, "body": {"content": marker}},
                    {"id": "ev-2", "start": {"dateTime": "2026-09-26T13:30:00"}, "body": {"content": marker}},
                ]
            },
        ),
        _make_response(200, {"id": "ev-1"}),
        _make_response(204, None),
    ]
    client2 = GraphClient("fake-token", session=session_shrink)
    res2 = client2.sync_physical_calendar_sessions(target, [s1], cal_cfg)
    assert [r["action"] for r in res2] == ["updated", "deleted"]
    assert res2[1]["id"] == "ev-2"
    assert session_shrink.request.call_args_list[1].kwargs["method"] == "PATCH"
    assert session_shrink.request.call_args_list[2].kwargs["method"] == "DELETE"


# --- Multi-user team registry, webhooks, web enrollment & fault isolation ---

def test_user_registry_validation_and_isolation(tmp_path: Path) -> None:
    for bad in ("", "A", "../admin", "jan novak", "jan/novak", "a" * 40):
        with pytest.raises(ValueError):
            validate_user_id(bad)

    base_cfg = load_config(SERVER / "config.example.json")
    registry = UserRegistry(tmp_path / "users")
    p1 = registry.save_user(
        UserProfile(
            user_id="alice",
            display_name="Alice Test",
            worksheet_name="Alice",
            source="home_assistant",
            ha_entity_id="sensor.alice_wifi",
            bonus_hours=3.0,
        )
    )
    p2 = registry.save_user(
        UserProfile(
            user_id="bob",
            display_name="Bob Test",
            worksheet_name="Bob",
            source="webhook",
            enabled=False,
        )
    )
    assert len(registry.list_users()) == 2
    assert [u.user_id for u in registry.list_users(enabled_only=True)] == ["alice"]

    u1_cfg = build_user_config(base_cfg, p1, registry)
    u2_cfg = build_user_config(base_cfg, p2, registry)
    assert u1_cfg.excel.worksheet_name == "Alice"
    assert u2_cfg.excel.worksheet_name == "Bob"
    assert u1_cfg.auth.token_cache_path != u2_cfg.auth.token_cache_path
    assert u1_cfg.storage.log_path != u2_cfg.storage.log_path

    registry.set_enabled("bob", True)
    assert len(registry.list_users(enabled_only=True)) == 2
    assert registry.delete_user("bob") is True
    assert registry.get_user("bob") is None


def test_webhook_checkin_checkout_sessions(tmp_path: Path) -> None:
    store = AttendanceStore(tmp_path / "wh.json")
    store.record_checkin(datetime(2026, 9, 25, 9, 0), ssid="Office")
    rec_open = store.get_day(date(2026, 9, 25))
    assert total_connected_minutes(rec_open, now=datetime(2026, 9, 25, 11, 30)) == pytest.approx(150.0)

    store.record_checkout(datetime(2026, 9, 25, 13, 0), ssid="Office")
    rec_closed = store.get_day(date(2026, 9, 25))
    assert "open_checkin" not in rec_closed
    assert total_connected_minutes(rec_closed) == pytest.approx(240.0)
    assert get_session_tuples(rec_closed) == [
        (datetime(2026, 9, 25, 9, 0), datetime(2026, 9, 25, 13, 0), "Office")
    ]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def test_web_enrollment_portal_and_webhook_auth(tmp_path: Path) -> None:
    base_cfg = load_config(SERVER / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(base_cfg.team, users_dir=tmp_path / "users", enroll_code="tajny-kod-123"),
    )
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(_NoRedirectHandler())

    try:
        # 1. Health endpoint
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz") as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"status": "ok", "users": 0}

        # 2. Wrong enroll code -> 403 Forbidden
        bad_data = urllib.parse.urlencode(
            {
                "enroll_code": "spatny",
                "user_id": "jan_test",
                "worksheet_name": "Test",
                "source": "webhook",
            }
        ).encode("utf-8")
        req_bad = urllib.request.Request(f"http://127.0.0.1:{port}/enroll", data=bad_data, method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            opener.open(req_bad)
        assert exc_info.value.code == 403

        # 3. Valid enroll with XSS attempt in display_name -> 303 redirect & HTML escaped on dashboard
        good_data = urllib.parse.urlencode(
            {
                "enroll_code": "tajny-kod-123",
                "user_id": "jan_test",
                "display_name": "<script>alert(1)</script>",
                "worksheet_name": "Test",
                "source": "webhook",
                "wifi_ssids": "office",
                "bonus_hours": "3",
                "max_hours_per_day": "12",
            }
        ).encode("utf-8")
        req_good = urllib.request.Request(f"http://127.0.0.1:{port}/enroll", data=good_data, method="POST")
        with pytest.raises(urllib.error.HTTPError) as redirect_info:
            opener.open(req_good)
        assert redirect_info.value.code == 303
        assert "/enroll/jan_test" in redirect_info.value.headers.get("Location", "")

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as dash_resp:
            dash_html = dash_resp.read().decode("utf-8")
            assert "<script>alert(1)</script>" not in dash_html
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in dash_html

        # 4. Status API never exposes webhook_token
        registry = UserRegistry(cfg.team.users_dir)
        profile = registry.get_user("jan_test")
        assert profile is not None
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/enroll/jan_test/status") as st_resp:
            st_text = st_resp.read().decode("utf-8")
            assert profile.webhook_token not in st_text

        # 5. Webhook rejects invalid bearer token -> 401
        req_unauth = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/webhook/jan_test/checkin",
            data=b'{"ssid":"Office"}',
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as wh_err:
            urllib.request.urlopen(req_unauth)
        assert wh_err.value.code == 401

        # 6. Webhook accepts valid bearer token -> 200
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/webhook/jan_test/checkin",
            data=b'{"ssid":"Office"}',
            headers={"Authorization": f"Bearer {profile.webhook_token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_ok) as wh_ok:
            assert wh_ok.status == 200
            body = json.loads(wh_ok.read().decode("utf-8"))
            assert body["ok"] is True
            assert body["action"] == "checkin"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_sync_team_isolates_user_failures_and_skips_disabled(tmp_path: Path) -> None:
    base_cfg = load_config(SERVER / "config.example.json")
    cfg = replace(base_cfg, team=replace(base_cfg.team, users_dir=tmp_path / "users"))
    registry = UserRegistry(cfg.team.users_dir)
    registry.save_user(UserProfile(user_id="alice", worksheet_name="Alice", enabled=True))
    registry.save_user(UserProfile(user_id="bob", worksheet_name="Bob", enabled=True))
    registry.save_user(UserProfile(user_id="carol", worksheet_name="Carol", enabled=False))

    called: list[str] = []

    def fake_run(user_cfg: Any, target_date: date, **kwargs: Any) -> int:
        called.append(user_cfg.excel.worksheet_name)
        if user_cfg.excel.worksheet_name == "Alice":
            raise RuntimeError("expired token")
        return 0

    with patch("dochazka.cli._run_sync_for_date", side_effect=fake_run):
        rc = sync_team_for_date(cfg, date(2026, 9, 25))

    assert rc == 1
    assert called == ["Alice", "Bob"]  # Bob still ran; Carol (disabled) was skipped


def test_graph_client_retries_on_423_locked() -> None:
    session = MagicMock()
    session.request.side_effect = [
        _make_response(423, None),
        _make_response(200, {"id": "ok"}),
    ]
    client = GraphClient("fake-token", session=session)
    with patch("dochazka.graph_client.time.sleep") as mock_sleep:
        data = client.get_me()
    assert data == {"id": "ok"}
    assert session.request.call_count == 2
    mock_sleep.assert_called_once()


# --- DDM P6 'Pracovní doba' (ideal week) .xlsx parser, CLI & web upload ---

def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _make_synthetic_xlsx(
    sheets: list[tuple[str, str, list[tuple[int, dict[str, tuple[str | None, str | None]]]]]],
) -> bytes:
    """Build a minimal valid OOXML .xlsx zip in memory (100% synthetic data)."""
    shared_strings: list[str] = []
    ss_index: dict[str, int] = {}

    def _intern(val: str) -> int:
        if val not in ss_index:
            ss_index[val] = len(shared_strings)
            shared_strings.append(val)
        return ss_index[val]

    sheet_xml_parts: list[tuple[str, bytes]] = []
    wb_sheets_xml: list[str] = []
    rels_xml: list[str] = []

    for idx, (name, state, rows) in enumerate(sheets, start=1):
        rid = f"rId{idx}"
        state_attr = f' state="{_xml_escape(state)}"' if state != "visible" else ""
        wb_sheets_xml.append(f'<sheet name="{_xml_escape(name)}" sheetId="{idx}"{state_attr} r:id="{rid}"/>')
        rels_xml.append(
            f'<Relationship Id="{rid}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        row_chunks: list[str] = []
        for rnum, cols in rows:
            cell_chunks: list[str] = []
            for col, (val, formula) in cols.items():
                ref = f"{col}{rnum}"
                f_xml = f"<f>{_xml_escape(formula)}</f>" if formula else ""
                if val is None:
                    cell_chunks.append(f'<c r="{ref}">{f_xml}</c>')
                else:
                    try:
                        float(val)
                        is_num = True
                    except ValueError:
                        is_num = False
                    if is_num:
                        cell_chunks.append(f'<c r="{ref}">{f_xml}<v>{_xml_escape(val)}</v></c>')
                    else:
                        sidx = _intern(val)
                        cell_chunks.append(f'<c r="{ref}" t="s">{f_xml}<v>{sidx}</v></c>')
            row_chunks.append(f'<row r="{rnum}">{"".join(cell_chunks)}</row>')
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_chunks)}</sheetData>'
            "</worksheet>"
        )
        sheet_xml_parts.append((f"xl/worksheets/sheet{idx}.xml", sheet_xml.encode("utf-8")))

    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(wb_sheets_xml)}</sheets>'
        "</workbook>"
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(rels_xml)}'
        "</Relationships>"
    )
    sst_items = "".join(f"<si><t xml:space=\"preserve\">{_xml_escape(s)}</t></si>" for s in shared_strings)
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{sst_items}"
        "</sst>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml.encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", sst_xml.encode("utf-8"))
        for fname, payload in sheet_xml_parts:
            zf.writestr(fname, payload)
    return buf.getvalue()


def _sample_ideal_week_workbook() -> bytes:
    pg_rows = [
        (2, {"A": ("Pracovní doba září 2026", None)}),
        (6, {"C": ("Pondělí", None), "D": ("Úterý", None), "E": ("Středa", None), "F": ("Čtvrtek", None), "G": ("Pátek", None), "H": ("Sobota", None), "I": ("Neděle", None)}),
        (7, {"A": ("h/týdně", None), "B": ("VzorPG", None), "C": ("8:00-16:30", None), "D": ("8:00-16:30", None), "E": ("8:00-16:30", None), "F": ("8:00-16:30", None), "G": ("8:00-16:30", None)}),
        (8, {"A": ("40", "SUM(C8:I8)"), "B": ("1", "A8/40"), "C": ("8", "C11+C19+C25"), "D": ("8", None), "E": ("8", None), "F": ("8", None), "G": ("8", None), "H": ("0", None), "I": ("0", None)}),
        (9, {"B": ("PŘÍMÁ VZDĚLÁVACÍ ČINNOST", None), "C": ("14:00-16:00", None), "D": ("14:00-16:00", None), "E": ("14:00-16:00", None)}),
        (10, {"C": ("Kroužek A", None), "D": ("Kroužek B", None), "E": ("Kroužek C", None)}),
        (11, {"C": ("2", None), "D": ("2", None), "E": ("2", None)}),
        (18, {"B": ("DALŠÍ \nČINNOST", None), "C": ("8:00-12:00", None), "D": ("8:00-12:00", None), "E": ("8:00-12:00", None), "F": ("8:00-14:00", None), "G": ("8:00-14:00", None)}),
        (19, {"C": ("4", None), "D": ("4", None), "E": ("4", None), "F": ("6", None), "G": ("6", None)}),
        (24, {"B": ("PŘÍPRAVA", None), "C": ("12:00-14:00", None), "D": ("12:00-14:00", None), "E": ("12:00-14:00", None), "F": ("14:00-16:00", None), "G": ("14:00-16:00", None)}),
        (25, {"C": ("2", None), "D": ("2", None), "E": ("2", None), "F": ("2", None), "G": ("2", None)}),
        (28, {"B": ("SLUŽBA", None), "F": ("10:00-12:00", None)}),
        (30, {"B": ("Oběd", None), "C": ("12:00-12:30", None), "D": ("12:00-12:30", None)}),
        (31, {"B": ("PVČ", None), "C": ("6", "SUM(C11:I11)")}),
        (32, {"B": ("DČ", None), "C": ("24", "SUM(C19:I19)")}),
        (33, {"B": ("Příprava", None), "C": ("10", "SUM(C25:I25)")}),
        (34, {"B": ("Celkem", None), "C": ("40", "SUM(C31:C33)")}),
    ]

    reordered_rows = [
        (2, {"A": ("Pracovní doba září 2026", None)}),
        (3, {"C": ("Pondělí", None), "D": ("Úterý", None), "E": ("Středa", None), "F": ("Čtvrtek", None), "G": ("Pátek", None)}),
        (4, {"A": ("h/týdně", None), "B": ("VzorReordered", None), "C": ("8:00-16:00", None), "D": ("8:00-16:00", None)}),
        (5, {"C": ("18:00-20:00", None)}),
        (6, {"A": ("16", "SUM(C6:I6)"), "B": ("0.4", "A6/40"), "C": ("8", None), "D": ("8", None)}),
        (7, {"B": ("PŘÍPRAVA", None), "C": ("18:00-20:00", None), "D": ("18:00-20:00", None)}),
        (8, {"C": ("2", None), "D": ("5", None)}),
        (9, {"B": ("DALŠÍ ČINNOST", None), "C": ("8:00-14:00", None), "D": ("8:00-11:00", None)}),
        (10, {"C": ("6", None), "D": ("3", None)}),
        (16, {"B": ("Oběd", None)}),
        (17, {"B": ("PVČ", None), "C": ("0", "SUM(C11:I11)")}),
        (18, {"B": ("DČ", None), "C": ("9", "SUM(C10:I10)")}),
        (19, {"B": ("Příprava", None), "C": ("7", "SUM(C8:I8)")}),
        (20, {"B": ("Celkem", None), "C": ("16", "SUM(C17:C19)")}),
        (21, {"B": ("Pozn.: Služba je započítaná do DČ.", None)}),
        # Historical table below MUST be ignored!
        (29, {"A": ("Pracovní doba únor 2026", None)}),
        (33, {"A": ("#REF!", "SUM(C33:G33)"), "B": ("1", None)}),
    ]

    nepg_rows = [
        (2, {"A": ("Pracovní doba září 2026", None)}),
        (5, {"A": ("h/týdně", None), "C": ("8:00-12:00", None), "D": ("8:00-12:00", None), "E": ("8:00-12:00", None), "F": ("8:00-12:00", None), "G": ("8:00-12:00", None)}),
        (6, {"A": ("20", None), "B": ("VzorNePG", None)}),
        (7, {"A": ("hotovo", None), "B": ("0.5", None), "C": ("4", None), "D": ("4", None), "E": ("4", None), "F": ("4", None), "G": ("4", None), "H": ("20", "SUM(C7:G7)")}),
        (8, {"B": ("admin. prac.", None)}),
    ]

    return _make_synthetic_xlsx(
        [
            ("Archiv", "hidden", [(1, {"A": ("old", None)})]),
            ("VzorPG", "visible", pg_rows),
            ("VzorReordered", "visible", reordered_rows),
            ("VzorNePG", "visible", nepg_rows),
        ]
    )


def test_ideal_week_xlsx_list_and_parse_all_layouts() -> None:
    data = _sample_ideal_week_workbook()
    sheets = list_workbook_sheets(data)
    assert sheets == [
        {"name": "Archiv", "state": "hidden"},
        {"name": "VzorPG", "state": "visible"},
        {"name": "VzorReordered", "state": "visible"},
        {"name": "VzorNePG", "state": "visible"},
    ]

    # 1. Standard pedagogical template (26-27 vzor pg)
    pg = parse_ideal_week_xlsx_bytes(data, "vzorpg")  # case-insensitive lookup
    assert pg["template_type"] == "pedagogical"
    assert pg["period"] == "2026-09"
    assert pg["fte"] == pytest.approx(1.0)
    assert pg["weekly_hours_target"] == pytest.approx(40.0)
    assert pg["totals"] == {"pvc": 6.0, "dc": 24.0, "priprava": 10.0, "total_net_hours": 40.0}
    assert pg["days"]["mon"]["pvc"] == [{"span": "14:00-16:00", "hours": 2.0, "activity": "Kroužek A"}]
    assert pg["days"]["thu"]["sluzba"] == [{"span": "10:00-12:00"}]
    assert pg["days"]["mon"]["lunch"] == "12:00-12:30"
    assert validate_ideal_week(pg, role="vedouci_oddeleni") == []
    ostatni_warnings = validate_ideal_week(pg, role="ostatni")
    assert any("PVČ" in w and "8 h" in w for w in ostatni_warnings)

    # 2. Reordered layout + extra span row + ignored historical table below
    reord = parse_ideal_week_xlsx_bytes(data, "VzorReordered")
    assert reord["template_type"] == "pedagogical"
    assert reord["fte"] == pytest.approx(0.4)
    assert reord["weekly_hours_target"] == pytest.approx(16.0)
    assert reord["days"]["mon"]["presence_span"] == "8:00-16:00, 18:00-20:00"
    assert reord["totals"]["priprava"] == pytest.approx(7.0)
    assert reord["totals"]["dc"] == pytest.approx(9.0)
    reord_warnings = validate_ideal_week(reord)
    assert any("Úterý" in w and "4 h" in w for w in reord_warnings)

    # 3. Non-pedagogical template (vzor nepg.)
    nepg = parse_ideal_week_xlsx_bytes(data, "VzorNePG")
    assert nepg["template_type"] == "non_pedagogical"
    assert nepg["fte"] == pytest.approx(0.5)
    assert nepg["weekly_hours_target"] == pytest.approx(20.0)
    assert nepg["role_label"] == "admin. prac."
    assert nepg["totals"]["total_net_hours"] == pytest.approx(20.0)
    assert validate_ideal_week(nepg) == []


def test_validate_ideal_week_flags_sum_and_weekly_priprava() -> None:
    plan = {
        "template_type": "pedagogical",
        "fte": 0.5,
        "weekly_hours_target": 25.0,
        "days": {
            "mon": {"planned_hours": 10.0, "priprava": [{"span": "", "hours": 4.0}]},
            "tue": {"planned_hours": 10.0, "priprava": [{"span": "", "hours": 4.0}]},
            "wed": {"planned_hours": 0.0, "priprava": [{"span": "", "hours": 3.0}]},
        },
        "totals": {"pvc": 2.0, "dc": 7.0, "priprava": 11.0, "total_net_hours": 20.0},
    }
    warnings = validate_ideal_week(plan, role="ostatni")
    assert any("neodpovídá týdennímu fondu" in w for w in warnings)
    assert any("Úvazek" in w for w in warnings)
    assert any("týdenní limit 10 h" in w for w in warnings)
    assert any("8 h" in w for w in warnings)


def test_cli_import_plan_list_out_and_user(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    xlsx_path = tmp_path / "plan.xlsx"
    xlsx_path.write_bytes(_sample_ideal_week_workbook())

    cfg_data = json.loads((SERVER / "config.example.json").read_text(encoding="utf-8"))
    cfg_data["team"]["users_dir"] = str(tmp_path / "users")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")

    # --list-sheets
    rc = cli_main(["--config", str(cfg_path), "import-plan", str(xlsx_path), "--list-sheets"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[skrytý] Archiv" in out
    assert "[viditelný] VzorPG" in out

    # --out ideal_week.json
    out_json = tmp_path / "out_plan.json"
    rc = cli_main(["--config", str(cfg_path), "import-plan", str(xlsx_path), "--sheet", "VzorPG", "--out", str(out_json)])
    assert rc == 0
    saved_plan = json.loads(out_json.read_text(encoding="utf-8"))
    assert saved_plan["weekly_hours_target"] == pytest.approx(40.0)

    # --user
    registry = UserRegistry(tmp_path / "users")
    registry.save_user(UserProfile(user_id="petra", worksheet_name="VzorNePG"))
    rc = cli_main(["--config", str(cfg_path), "import-plan", str(xlsx_path), "--user", "petra"])
    assert rc == 0
    updated = registry.get_user("petra")
    assert updated is not None
    assert updated.ideal_week is not None
    assert updated.ideal_week["template_type"] == "non_pedagogical"
    assert updated.ideal_week["fte"] == pytest.approx(0.5)


def test_web_enroll_multipart_xlsx_upload(tmp_path: Path) -> None:
    base_cfg = load_config(SERVER / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(base_cfg.team, users_dir=tmp_path / "users", enroll_code="kod-xlsx"),
    )
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(_NoRedirectHandler())

    try:
        boundary = "----DochazkaBoundary7MA4YWxkTrZu0gW"
        parts: list[bytes] = []

        def _add_field(name: str, value: str) -> None:
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )

        _add_field("enroll_code", "kod-xlsx")
        _add_field("user_id", "vzor_user")
        _add_field("worksheet_name", "VzorPG")
        _add_field("source", "webhook")
        _add_field("wifi_ssids", "office")
        _add_field("bonus_hours", "3")
        _add_field("max_hours_per_day", "12")
        parts.append(
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="ideal_week_xlsx"; filename="plan.xlsx"\r\n'
                "Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n"
            ).encode("utf-8")
            + _sample_ideal_week_workbook()
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/enroll",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as redir:
            opener.open(req)
        assert redir.value.code == 303

        # Raw .xlsx must never be written into data/users
        assert list((tmp_path / "users").rglob("*.xlsx")) == []

        profile = UserRegistry(cfg.team.users_dir).get_user("vzor_user")
        assert profile is not None
        assert profile.ideal_week is not None
        assert profile.ideal_week["weekly_hours_target"] == pytest.approx(40.0)

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as dash_resp:
            dash_html = dash_resp.read().decode("utf-8")
            assert "40 h/týdně (1.00)" in dash_html

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/enroll/vzor_user") as detail_resp:
            detail_html = detail_resp.read().decode("utf-8")
            assert "Plán pracovní doby (ideální týden)" in detail_html
            assert "PVČ <strong>6 h</strong>" in detail_html
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


# --- Multi-method physical presence (ARP/DHCP MAC, NFC, MQTT, ha_tracker, multi fusion) ---

def test_presence_normalizers_arp_and_dhcp_parsers(tmp_path: Path) -> None:
    assert normalize_mac("AA-BB-CC-DD-EE-01") == "aa:bb:cc:dd:ee:01"
    assert normalize_mac("aabb.ccdd.ee02") == "aa:bb:cc:dd:ee:02"
    assert normalize_mac("aabbccddee03") == "aa:bb:cc:dd:ee:03"
    with pytest.raises(ValueError):
        normalize_mac("not-a-mac")

    assert normalize_tag_id("04:a1:b2-c3 d4") == "04A1B2C3D4"
    with pytest.raises(ValueError):
        normalize_tag_id("  ")

    arp_file = tmp_path / "arp"
    arp_file.write_text(
        "IP address       HW type     Flags       HW address            Mask     Device\n"
        "192.0.2.51        0x1         0x2         aa:bb:cc:dd:ee:01     *        eth0\n"
        "192.0.2.52        0x1         0x0         aa:bb:cc:dd:ee:02     *        eth0\n"
        "192.0.2.53        0x1         0x2         00:00:00:00:00:00     *        eth0\n"
        "192.0.2.54        0x1         0x2         aa:bb:cc:dd:ee:04     *        wlan0\n",
        encoding="utf-8",
    )
    arp_entries = read_proc_net_arp(arp_file, interface="eth0")
    assert len(arp_entries) == 1
    assert arp_entries[0]["mac"] == "aa:bb:cc:dd:ee:01"
    assert arp_entries[0]["ip"] == "192.0.2.51"

    dnsmasq_text = (
        "1800000100 aa:bb:cc:dd:ee:01 192.0.2.51 telefon-a *\n"
        "1700000000 aa:bb:cc:dd:ee:99 192.0.2.99 expired-dev *\n"
        "0 aa:bb:cc:dd:ee:05 192.0.2.55 * *\n"
    )
    leases = parse_dnsmasq_leases(dnsmasq_text, now_epoch=1750000000)
    assert [l["mac"] for l in leases] == ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:05"]
    assert leases[0]["hostname"] == "telefon-a"
    assert leases[1]["hostname"] == ""

    isc_text = """
lease 192.0.2.60 {
  binding state active;
  hardware ethernet aa:bb:cc:dd:ee:10;
  client-hostname "laptop-test";
}
lease 192.0.2.61 {
  binding state active;
  hardware ethernet aa:bb:cc:dd:ee:11;
}
lease 192.0.2.61 {
  binding state free;
  hardware ethernet aa:bb:cc:dd:ee:11;
}
"""
    isc_leases = parse_isc_dhcp_leases(isc_text)
    assert len(isc_leases) == 1
    assert isc_leases[0]["mac"] == "aa:bb:cc:dd:ee:10"
    assert isc_leases[0]["hostname"] == "laptop-test"


def test_record_toggle_debounce_and_nfc_endpoint(tmp_path: Path) -> None:
    store = AttendanceStore(tmp_path / "toggle.json")
    a1, _ = store.record_toggle(datetime(2026, 9, 25, 9, 0, 0), ssid="NFC:vchod", debounce_seconds=30)
    a2, _ = store.record_toggle(datetime(2026, 9, 25, 9, 0, 10), ssid="NFC:vchod", debounce_seconds=30)
    a3, rec = store.record_toggle(datetime(2026, 9, 25, 17, 0, 0), ssid="NFC:vchod", debounce_seconds=30)
    assert (a1, a2, a3) == ("checkin", "debounced", "checkout")
    assert len(rec["sessions"]) == 1

    base_cfg = load_config(SERVER / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(base_cfg.team, users_dir=tmp_path / "users", enroll_code="tajny-nfc"),
        presence=replace(base_cfg.presence, nfc_secret="nfc-secret-xyz", nfc_debounce_seconds=30),
    )
    registry = UserRegistry(cfg.team.users_dir)
    registry.save_user(
        UserProfile(
            user_id="karta_user",
            worksheet_name="Test",
            source="nfc",
            nfc_tags=["04:a1:b2:c3:d4:e5:f6"],
        )
    )
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. Missing/invalid auth -> 401
        req_bad = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/nfc/scan",
            data=b'{"tag_id":"04:a1:b2:c3:d4:e5:f6"}',
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as e1:
            urllib.request.urlopen(req_bad)
        assert e1.value.code == 401

        # 2. Unknown tag -> 404 with normalized UID for easy enrollment
        req_unk = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/nfc/scan",
            data=b'{"tag_id":"de:ad:be:ef"}',
            headers={"X-NFC-Secret": "nfc-secret-xyz", "Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as e2:
            urllib.request.urlopen(req_unk)
        assert e2.value.code == 404
        assert json.loads(e2.value.read().decode("utf-8"))["tag_id"] == "DEADBEEF"

        # 3. Valid tag -> checkin then debounced
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/nfc/scan",
            data=b'{"tag_id":"04:a1:b2:c3:d4:e5:f6","reader":"vchod"}',
            headers={"Authorization": "Bearer nfc-secret-xyz", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_ok) as r1:
            d1 = json.loads(r1.read().decode("utf-8"))
            assert r1.status == 200
            assert d1["user_id"] == "karta_user"
            assert d1["action"] == "checkin"

        with urllib.request.urlopen(req_ok) as r2:
            d2 = json.loads(r2.read().decode("utf-8"))
            assert r2.status == 200
            assert d2["action"] == "debounced"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_mqtt_packets_handler_and_live_listener(tmp_path: Path) -> None:
    conn = build_connect_packet("test-client", keepalive=60, username="u", password="p")
    assert conn[0] == 0x10
    sub = build_subscribe_packet(7, ["dochazka/nfc/scan"])
    assert sub[0] == 0x82

    # PUBLISH packet QoS 1 (skip 2-byte packet id)
    topic_b = b"dochazka/nfc/scan"
    msg_b = b'{"tag_id":"04:aa:bb"}'
    pub_payload = len(topic_b).to_bytes(2, "big") + topic_b + (42).to_bytes(2, "big") + msg_b
    parsed_topic, parsed_msg = parse_publish_packet(0x02, pub_payload)
    assert parsed_topic == "dochazka/nfc/scan"
    assert parsed_msg == msg_b

    base_cfg = load_config(SERVER / "config.example.json")
    registry = UserRegistry(tmp_path / "users")
    registry.save_user(
        UserProfile(
            user_id="mqtt_user",
            worksheet_name="Test",
            source="multi",
            nfc_tags=["04:aa:bb"],
            mac_addresses=["aa:bb:cc:dd:ee:44"],
        )
    )

    res_nfc = handle_mqtt_message(
        "esphome/vchod/tag_scanned",
        b"04:aa:bb",
        "dochazka",
        registry,
        datetime(2026, 9, 25, 8, 30),
    )
    assert res_nfc is not None and res_nfc["action"] == "checkin"

    res_mac = handle_mqtt_message(
        "dochazka/mac/seen",
        b"aa:bb:cc:dd:ee:44",
        "dochazka",
        registry,
        datetime(2026, 9, 25, 10, 0),
    )
    assert res_mac is not None and res_mac["matched_users"] == ["mqtt_user"]

    # Live loopback fake MQTT broker test
    broker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    broker.bind(("127.0.0.1", 0))
    broker.listen(1)
    broker_port = broker.getsockname()[1]
    stop_event = threading.Event()
    received_publish = threading.Event()

    def _fake_broker() -> None:
        conn_sock, _ = broker.accept()
        with conn_sock:
            conn_sock.recv(1024)  # CONNECT
            conn_sock.sendall(b"\x20\x02\x00\x00")  # CONNACK OK
            conn_sock.recv(1024)  # SUBSCRIBE
            conn_sock.sendall(b"\x90\x03\x00\x01\x00")  # SUBACK
            t = b"dochazka/presence/mqtt_user"
            p = b"checkin"
            body = len(t).to_bytes(2, "big") + t + p
            conn_sock.sendall(bytes([0x30, len(body)]) + body)
            received_publish.set()
            stop_event.wait(2.0)

    bt = threading.Thread(target=_fake_broker, daemon=True)
    bt.start()

    cfg = replace(
        base_cfg,
        team=replace(base_cfg.team, users_dir=tmp_path / "users"),
        presence=replace(base_cfg.presence, mqtt_host="127.0.0.1", mqtt_port=broker_port, mqtt_topic_prefix="dochazka"),
    )
    listener = MqttPresenceListener(cfg, registry)
    lt = threading.Thread(target=listener.run, args=(stop_event,), daemon=True)
    lt.start()

    try:
        assert received_publish.wait(3.0)
        deadline = datetime.now() + timedelta(seconds=3)
        store = AttendanceStore(registry.user_log_path("mqtt_user"))
        found_checkin = False
        while datetime.now() < deadline:
            rec = store.get_day(date.today())
            if isinstance(rec.get("open_checkin"), dict):
                found_checkin = True
                break
            threading.Event().wait(0.05)
        assert found_checkin is True
    finally:
        stop_event.set()
        lt.join(timeout=3.0)
        bt.join(timeout=2.0)
        broker.close()


def test_lan_poller_and_multi_interval_fusion(tmp_path: Path) -> None:
    arp_file = tmp_path / "arp"
    arp_file.write_text(
        "IP address       HW type     Flags       HW address            Mask     Device\n"
        "192.0.2.77        0x1         0x2         aa:bb:cc:dd:ee:77     *        eth0\n",
        encoding="utf-8",
    )
    base_cfg = load_config(SERVER / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(base_cfg.team, users_dir=tmp_path / "users"),
        presence=replace(base_cfg.presence, lan_poll_interval_seconds=60, dhcp_leases_paths=[]),
    )
    registry = UserRegistry(cfg.team.users_dir)
    registry.save_user(
        UserProfile(
            user_id="mac_user",
            worksheet_name="Test",
            source="lan_mac",
            mac_addresses=["AA-BB-CC-DD-EE-77"],
        )
    )
    poller = LanPresencePoller(cfg, registry, arp_path=arp_file)
    hits = poller.poll_once(now_local=datetime(2026, 9, 25, 9, 15), probe=False)
    assert hits == {"mac_user": ["aa:bb:cc:dd:ee:77"]}

    # Multi-source interval fusion merges overlapping and <=5 min dropout intervals
    fused = merge_presence_intervals(
        [
            (datetime(2026, 9, 25, 8, 0), datetime(2026, 9, 25, 10, 0), "MAC"),
            (datetime(2026, 9, 25, 10, 3), datetime(2026, 9, 25, 12, 0), "NFC"),
            (datetime(2026, 9, 25, 13, 0), datetime(2026, 9, 25, 15, 0), "HA"),
        ],
        max_dropout_minutes=5,
    )
    assert len(fused) == 2
    assert fused[0] == (datetime(2026, 9, 25, 8, 0), datetime(2026, 9, 25, 12, 0), "MAC+NFC")
    assert fused[1] == (datetime(2026, 9, 25, 13, 0), datetime(2026, 9, 25, 15, 0), "HA")

    # ha_tracker exact state matching
    tz = ZoneInfo("Europe/Prague")
    tracker_intervals = extract_matching_intervals_from_history(
        history_states=[
            {"state": "home", "last_changed": "2026-09-25T07:00:00+00:00"},
            {"state": "not_home", "last_changed": "2026-09-25T11:00:00+00:00"},
        ],
        target_date=date(2026, 9, 25),
        targets=["home", "on", "office"],
        match_mode="exact",
        tz=tz,
        max_dropout_minutes=5,
    )
    assert len(tracker_intervals) == 1
    assert tracker_intervals[0][0] == datetime(2026, 9, 25, 9, 0)
    assert tracker_intervals[0][1] == datetime(2026, 9, 25, 13, 0)


# --- Retroactive calendar backfill, dedupe, monthly shortfall & one-click top-up ---

def _sample_ideal_week_dict() -> dict[str, Any]:
    return {
        "template_type": "pedagogical",
        "fte": 0.8,
        "weekly_hours_target": 32.0,
        "days": {
            "mon": {"presence_span": "8:00-13:00", "planned_hours": 5.0},
            "tue": {"presence_span": "10:00-20:00", "planned_hours": 10.0},
            "wed": {"presence_span": "14:00-20:00", "planned_hours": 6.0},
            "thu": {"presence_span": "14:00-20:00", "planned_hours": 6.0},
            "fri": {"presence_span": "10:00-15:00", "planned_hours": 5.0},
            "sat": {"presence_span": "", "planned_hours": 0.0},
            "sun": {"presence_span": "", "planned_hours": 0.0},
        },
    }


def test_extract_timesheet_rows_and_backfill_calendar_with_dedupe() -> None:
    excel_cfg = ExcelConfig(
        sharepoint_url="https://example.invalid/sheet",
        worksheet_name="Test",
        date_col="A",
        hours_col="B",
        start_col="",
        end_col="",
        note_col="C",
        protect_formulas=True,
        time_format="%H:%M",
    )
    cal_cfg = CalendarConfig(
        enabled=True,
        subject="Práce – Kancelář",
        timezone="Europe/Prague",
        show_as="busy",
        location="Office",
    )
    used_range = {
        "row_index": 0,
        "column_index": 0,
        "values": [
            ["Datum", "Hodiny", "Poznámka"],
            [46290, 5, "pondělí"],         # 2026-09-25 (Fri -> 10:00-15:00 from ideal week)
            ["2026-09-29", 10, "úterý"],   # 2026-09-29 (Tue -> 10:00-20:00)
            ["2026-09-30", 6, "středa"],   # 2026-09-30 (Wed -> 14:00-20:00)
            ["2026-10-01", 0, "volno"],    # skipped (0 h)
        ],
    }
    rows = extract_timesheet_rows(
        used_range,
        excel_cfg,
        ideal_week=_sample_ideal_week_dict(),
        date_from=date(2026, 9, 1),
        date_to=date(2026, 9, 30),
    )
    assert [r.target_date.isoformat() for r in rows] == ["2026-09-25", "2026-09-29", "2026-09-30"]
    assert rows[1].start_dt.strftime("%H:%M") == "10:00"
    assert rows[1].end_dt.strftime("%H:%M") == "20:00"

    # Existing events: 2026-09-25 has manual overlap, 2026-09-29 has marked different duration, 2026-09-30 missing
    mock_client = MagicMock()
    mock_client.resolve_sharepoint_file.return_value = {"drive_id": "d1", "item_id": "i1"}
    mock_client.get_worksheet_used_range.return_value = used_range
    mock_client.list_calendar_events_range.return_value = [
        {
            "id": "ev-manual-dup",
            "subject": "Práce – Kancelář",
            "start": {"dateTime": "2026-09-25T10:00:00"},
            "end": {"dateTime": "2026-09-25T15:00:00"},
            "body": {"content": "ruční záznam"},
        },
        {
            "id": "ev-marked-old",
            "subject": "Práce – Kancelář",
            "start": {"dateTime": "2026-09-29T10:00:00"},
            "end": {"dateTime": "2026-09-29T16:00:00"},
            "body": {"content": "[dochazka-sync:2026-09-29]"},
        },
    ]

    res = backfill_calendar_from_excel(
        client=mock_client,
        excel_cfg=excel_cfg,
        calendar_cfg=cal_cfg,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 30),
        ideal_week=_sample_ideal_week_dict(),
        update_existing=True,
        dry_run=False,
    )
    assert res["created"] == 1
    assert res["updated"] == 1
    assert res["skipped_duplicate"] == 1
    assert res["skipped_existing"] == 0
    mock_client.create_calendar_event_from_window.assert_called_once()
    mock_client.update_calendar_event_from_window.assert_called_once()


def test_find_and_dedupe_calendar_events() -> None:
    events = [
        {
            "id": "ev-keep-marked",
            "subject": "Práce – Kancelář",
            "start": {"dateTime": "2026-09-25T10:00:00"},
            "end": {"dateTime": "2026-09-25T15:00:00"},
            "body": {"content": "[dochazka-sync:2026-09-25]"},
        },
        {
            "id": "ev-dup-manual",
            "subject": "Práce – Kancelář",
            "start": {"dateTime": "2026-09-25T10:00:00"},
            "end": {"dateTime": "2026-09-25T15:00:00"},
            "body": {"content": "kopie"},
        },
        {
            "id": "ev-non-work",
            "subject": "Zubař",
            "start": {"dateTime": "2026-09-25T10:00:00"},
            "end": {"dateTime": "2026-09-25T11:00:00"},
            "body": {"content": "soukromé"},
        },
    ]
    groups = find_duplicate_calendar_events(events, subject_expected="Práce – Kancelář")
    assert len(groups) == 1
    assert groups[0]["keep"]["id"] == "ev-keep-marked"
    assert [r["id"] for r in groups[0]["remove"]] == ["ev-dup-manual"]

    mock_client = MagicMock()
    mock_client.list_calendar_events_range.return_value = events
    cal_cfg = CalendarConfig(enabled=True, subject="Práce – Kancelář", timezone="Europe/Prague", show_as="busy", location="Office")

    dry = dedupe_calendar_events(mock_client, date(2026, 9, 1), date(2026, 9, 30), cal_cfg, apply=False)
    assert dry["duplicate_count"] == 1
    assert dry["removed_ids"] == []
    mock_client.delete_calendar_event.assert_not_called()

    applied = dedupe_calendar_events(mock_client, date(2026, 9, 1), date(2026, 9, 30), cal_cfg, apply=True)
    assert applied["removed_ids"] == ["ev-dup-manual"]
    mock_client.delete_calendar_event.assert_called_once_with("ev-dup-manual")


def test_monthly_shortfall_and_web_one_click_topup(tmp_path: Path) -> None:
    base_cfg = load_config(ROOT / "server" / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(base_cfg.team, users_dir=tmp_path / "users", enroll_code="kod-topup"),
    )
    registry = UserRegistry(cfg.team.users_dir)
    profile = registry.save_user(
        UserProfile(
            user_id="topup_user",
            display_name="Test User",
            worksheet_name="Test",
            source="multi",
            ideal_week=_sample_ideal_week_dict(),
        )
    )
    store = AttendanceStore(registry.user_log_path("topup_user"))
    # Seed 2026-09-01 (Tuesday, planned 10h) with only 4h synced -> 6h deficit
    store.save_ledger(
        date(2026, 9, 1),
        DailyExcelAllocation(
            target_date=date(2026, 9, 1),
            is_working_day=True,
            holiday_name=None,
            physical_minutes=60.0,
            earned_hours=4,
            carryover_in=0,
            excel_hours=4,
            carryover_out=0,
        ),
    )

    rep = compute_monthly_shortfall(
        cfg=build_user_config(cfg, profile, registry),
        store=store,
        ideal_week=profile.ideal_week,
        year=2026,
        month=9,
        today=date(2026, 9, 3),  # Tue 10h + Wed 6h + Thu 6h = 22h expected; 4h actual -> 18h missing
    )
    assert rep["expected_to_date_hours"] == pytest.approx(22.0)
    assert rep["actual_to_date_hours"] == pytest.approx(4.0)
    assert rep["topup_total_hours"] == pytest.approx(18.0)
    assert [d["date"] for d in rep["deficient_days"]] == ["2026-09-01", "2026-09-02", "2026-09-03"]

    # Test apply_monthly_topup locally + mocked Graph calendar without duplicates
    mock_client = MagicMock()
    mock_client.list_calendar_events_range.return_value = []
    res_top = apply_monthly_topup(
        cfg=build_user_config(cfg, profile, registry),
        store=store,
        ideal_week=profile.ideal_week,
        year=2026,
        month=9,
        today=date(2026, 9, 3),
        dry_run=False,
        skip_excel=True,
        skip_calendar=False,
        client=mock_client,
    )
    assert res_top["topped_up_days"] == 3
    assert res_top["total_added_hours"] == pytest.approx(18.0)
    assert res_top["calendar_updated"] == 3

    after = compute_monthly_shortfall(
        cfg=build_user_config(cfg, profile, registry),
        store=store,
        ideal_week=profile.ideal_week,
        year=2026,
        month=9,
        today=date(2026, 9, 3),
    )
    assert after["has_shortfall"] is False
    assert after["actual_to_date_hours"] == pytest.approx(22.0)

    # Live HTTP test for /api/users/<id>/shortfall, /topup auth & dashboard notification UI
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cur_month = date.today().strftime("%Y-%m")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/users/topup_user/shortfall?month={cur_month}") as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert data["month"] == cur_month

        # Unauthorized POST /topup -> 401
        req_unauth = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/topup_user/topup",
            data=json.dumps({"month": cur_month, "dry_run": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req_unauth)
        assert err.value.code == 401

        # Authorized dry-run POST /topup -> 200
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/topup_user/topup",
            data=json.dumps({"month": cur_month, "dry_run": True}).encode("utf-8"),
            headers={"Authorization": "Bearer kod-topup", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_ok) as r_ok:
            assert r_ok.status == 200
            assert json.loads(r_ok.read().decode("utf-8"))["dry_run"] is True

        # Dashboard renders browser Notification script + alert banner
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as dash:
            html_body = dash.read().decode("utf-8")
            assert "Notification" in html_body
            assert "/enroll/topup_user#topup" in html_body
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_manual_web_log_hours_auto_exact_and_weekend(tmp_path: Path) -> None:
    base_cfg = load_config(ROOT / "server" / "config.example.json")
    cfg = replace(
        base_cfg,
        excel=replace(base_cfg.excel, hours_col="D", date_col="A"),
        team=replace(base_cfg.team, users_dir=tmp_path / "users", enroll_code="kod-log"),
    )
    registry = UserRegistry(cfg.team.users_dir)
    profile = registry.save_user(
        UserProfile(
            user_id="manual_user",
            display_name="Manual User",
            worksheet_name="Test",
            source="multi",
            ideal_week=_sample_ideal_week_dict(),
        )
    )
    user_cfg = build_user_config(cfg, profile, registry)
    store = AttendanceStore(registry.user_log_path("manual_user"))

    mock_client = MagicMock()
    mock_client.sync_physical_calendar_sessions.return_value = [{"action": "created", "id": "ev-1"}]
    mock_client.resolve_sharepoint_file.return_value = {"drive_id": "d1", "item_id": "i1"}
    mock_client.get_worksheet_used_range.return_value = {
        "row_index": 0,
        "column_index": 0,
        "values": [["Datum", "", "", "Hodiny"], ["2026-09-25", "", "", ""]],
    }
    mock_client.update_attendance_row.return_value = [{"address": "Test!D2", "value": 9, "dry_run": False}]

    # 1. Working day in "auto" mode: 6 h physical + 3 h bonus = 9 h Excel, both Outlook + Excel updated
    res_auto = log_manual_work_entry(
        cfg=user_cfg,
        store=store,
        target_date=date(2026, 9, 25),
        start_time="09:00",
        end_time="15:00",
        excel_mode="auto",
        note="kroužek",
        ideal_week=profile.ideal_week,
        client=mock_client,
    )
    assert res_auto["physical_hours"] == pytest.approx(6.0)
    assert res_auto["excel_hours"] == 9
    assert res_auto["calendar_status"] == "updated"
    assert res_auto["excel_status"] == "updated"
    mock_client.sync_physical_calendar_sessions.assert_called_once()
    mock_client.update_attendance_row.assert_called_once()

    # 2. Weekend in "exact" mode: 4 h physical -> 0 h Excel on Sat, +4 h carryover
    res_wknd = log_manual_work_entry(
        cfg=user_cfg,
        store=store,
        target_date=date(2026, 9, 26),
        start_time="10:00",
        hours=4.0,
        excel_mode="exact",
        ideal_week=profile.ideal_week,
        write_calendar=False,
        write_excel=True,
        client=mock_client,
    )
    assert res_wknd["excel_hours"] == 0
    assert res_wknd["carryover_out"] == 4
    assert res_wknd["excel_status"] == "carried_over"

    # 3. Live HTTP POST /api/users/<id>/log-hours & streamlined UI checks
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req_unauth = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/manual_user/log-hours",
            data=b'{"date":"2026-09-29","hours":6}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as e_unauth:
            urllib.request.urlopen(req_unauth)
        assert e_unauth.value.code == 401

        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/manual_user/log-hours",
            data=json.dumps({"date": "2026-09-29", "start_time": "10:00", "hours": 6, "excel_mode": "exact"}).encode("utf-8"),
            headers={"Authorization": "Bearer kod-log", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_ok) as resp:
            d = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert d["ok"] is True
            assert d["start"] == "10:00"
            assert d["end"] == "16:00"

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as dash:
            dash_html = dash.read().decode("utf-8")
            assert "id='quick-log'" in dash_html

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/enroll") as enr:
            enr_html = enr.read().decode("utf-8")
            assert "<details class='adv'>" in enr_html
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


# --- BookStack bcrypt login, shared M365 auth, shared .xlsx plan & ALLOWED_SOURCES ---

def test_bookstack_bcrypt_login_gate_shared_auth_and_shared_plan(tmp_path: Path) -> None:
    import bcrypt as _bcrypt

    # 1. Verify BOTH $2b$ and PHP/BookStack $2y$ bcrypt prefixes
    pw = "SuperTajneHeslo!42"
    hash_2b = _bcrypt.hashpw(pw.encode("utf-8"), _bcrypt.gensalt(rounds=4)).decode("utf-8")
    hash_2y = "$2y$" + hash_2b[4:]
    assert verify_bcrypt_password(pw, hash_2b) is True
    assert verify_bcrypt_password(pw, hash_2y) is True
    assert verify_bcrypt_password("wrong", hash_2y) is False

    tsv = (
        f"admin@example.invalid\tAdmin User\t{hash_2y}\t1\n"
        f"member@example.invalid\tMember User\t{hash_2b}\t0\n"
        "bad@example.invalid\tEmpty\t\t0\n"
    )
    accounts = parse_bookstack_tsv(tsv)
    assert len(accounts) == 2
    assert accounts[0].is_admin is True
    assert accounts[1].is_admin is False

    auth_file = tmp_path / "auth_users.json"
    auth_store = WebAuthStore(auth_file)
    assert auth_store.import_accounts(accounts) == 2
    assert auth_store.authenticate("admin@example.invalid", pw) is not None
    assert auth_store.authenticate("Member User", pw) is not None
    assert auth_store.authenticate("admin@example.invalid", "nope") is None

    # 2. Session manager round-trip & tamper rejection
    sm = SessionManager("test-session-secret-123")
    tok = sm.create_token(accounts[0])
    verified = sm.verify_token(tok)
    assert verified is not None and verified["is_admin"] is True
    assert sm.verify_token(tok + "x") is None

    # 3. Shared auth mode routes token cache to admin AND disables admin's Outlook calendar
    base_cfg = load_config(ROOT / "server" / "config.example.json")
    shared_plan = tmp_path / "shared_ideal_week.xlsx"
    pg_rows = [
        (2, {"A": ("Pracovní doba září 2026", None)}),
        (6, {"C": ("Pondělí", None), "D": ("Úterý", None), "E": ("Středa", None), "F": ("Čtvrtek", None), "G": ("Pátek", None)}),
        (7, {"A": ("h/týdně", None), "B": ("NovakA", None), "C": ("8:00-16:00", None), "D": ("8:00-16:00", None), "E": ("8:00-16:00", None), "F": ("8:00-16:00", None), "G": ("8:00-16:00", None)}),
        (8, {"A": ("40", "SUM(C8:I8)"), "B": ("1", "A8/40"), "C": ("8", None), "D": ("8", None), "E": ("8", None), "F": ("8", None), "G": ("8", None)}),
        (18, {"B": ("DALŠÍ ČINNOST", None), "C": ("8:00-16:00", None), "D": ("8:00-16:00", None), "E": ("8:00-16:00", None), "F": ("8:00-16:00", None), "G": ("8:00-16:00", None)}),
        (19, {"C": ("8", None), "D": ("8", None), "E": ("8", None), "F": ("8", None), "G": ("8", None)}),
        (31, {"B": ("PVČ", None), "C": ("0", None)}),
        (32, {"B": ("DČ", None), "C": ("40", None)}),
        (33, {"B": ("Příprava", None), "C": ("0", None)}),
        (34, {"B": ("Celkem", None), "C": ("40", None)}),
    ]
    shared_plan.write_bytes(
        _make_synthetic_xlsx(
            [
                ("26-27 vzor pg", "visible", pg_rows),
                ("NovakA", "visible", pg_rows),
            ]
        )
    )
    assert list_employee_sheets(shared_plan) == ["NovakA"]

    cfg = replace(
        base_cfg,
        team=replace(
            base_cfg.team,
            users_dir=tmp_path / "users",
            enroll_code="kod-team",
            shared_auth_user_id="admin_uid",
            shared_auth_label="Správci",
            allowed_sources=["home_assistant", "ha_tracker"],
            login_required=True,
            session_secret="test-session-secret-123",
            auth_users_path=auth_file,
            shared_plan_path=shared_plan,
        ),
    )
    registry = UserRegistry(cfg.team.users_dir)
    admin_prof = registry.save_user(UserProfile(user_id="admin_uid", worksheet_name="AdminTab", auth_mode="own"))
    registry.user_token_cache_path("admin_uid").write_text("fake-cache", encoding="utf-8")

    sync_res = sync_users_from_shared_plan(shared_plan, registry)
    assert sync_res["matched_users"] == []

    member_prof = registry.save_user(UserProfile(user_id="member_uid", worksheet_name="MemberTab", auth_mode="shared"))
    member_cfg = build_user_config(cfg, member_prof, registry)
    assert member_cfg.auth.token_cache_path == registry.user_token_cache_path("admin_uid")
    assert member_cfg.calendar.enabled is False
    assert registry.has_effective_token(member_prof, cfg) is True
    assert admin_prof.auth_mode == "own"

    # 4. Live HTTP login gate + ALLOWED_SOURCES + shared auth enrollment + session API auth
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        # Unauthenticated GET / -> 303 /login
        with pytest.raises(urllib.error.HTTPError) as redir:
            opener.open(f"http://127.0.0.1:{port}/")
        assert redir.value.code == 303
        assert "/login" in redir.value.headers.get("Location", "")

        # Wrong password -> 401
        bad_login = urllib.parse.urlencode({"identifier": "member@example.invalid", "password": "wrong"}).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_bad:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/login", data=bad_login, method="POST"))
        assert e_bad.value.code == 401

        # Valid login -> 303 + HttpOnly cookie
        ok_login = urllib.parse.urlencode({"identifier": "member@example.invalid", "password": pw, "next": "/"}).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_ok:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/login", data=ok_login, method="POST"))
        assert e_ok.value.code == 303
        set_cookie = e_ok.value.headers.get("Set-Cookie", "")
        assert "dochazka_session=" in set_cookie and "HttpOnly" in set_cookie
        cookie_pair = set_cookie.split(";", 1)[0]

        # Authenticated GET /enroll -> HA-only sources + shared auth label + shared plan dropdown
        req_enr = urllib.request.Request(f"http://127.0.0.1:{port}/enroll", headers={"Cookie": cookie_pair})
        with urllib.request.urlopen(req_enr) as r_enr:
            enr_html = r_enr.read().decode("utf-8")
            assert "Svěřuji zápis Správci" in enr_html
            assert "value='home_assistant'" in enr_html
            assert "value='lan_mac'" not in enr_html
            assert "value='nfc'" not in enr_html
            assert "value='NovakA'" in enr_html

        # Enroll new user with shared auth mode & NO personal xlsx -> auto-imports from shared plan!
        enr_post = urllib.parse.urlencode(
            {
                "user_id": "new_colleague",
                "display_name": "New Colleague",
                "worksheet_select": "NovakA",
                "auth_mode": "shared",
                "source": "home_assistant",
            }
        ).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_enr_ok:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/enroll",
                    data=enr_post,
                    headers={"Cookie": cookie_pair},
                    method="POST",
                )
            )
        assert e_enr_ok.value.code == 303
        created = registry.get_user("new_colleague")
        assert created is not None
        assert created.auth_mode == "shared"
        assert created.calendar_enabled is False
        assert created.ideal_week is not None
        assert created.ideal_week["weekly_hours_target"] == pytest.approx(40.0)

        # Authenticated POST /api/users/<id>/log-hours works with session cookie (no Bearer token!)
        req_lh = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/new_colleague/log-hours",
            data=json.dumps({"date": "2026-09-25", "start_time": "09:00", "hours": 5, "dry_run": True}).encode("utf-8"),
            headers={"Cookie": cookie_pair, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_lh) as r_lh:
            assert r_lh.status == 200
            assert json.loads(r_lh.read().decode("utf-8"))["excel_hours"] == 8

        # Non-admin member gets 403 on /admin/plan
        with pytest.raises(urllib.error.HTTPError) as e_forb:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/admin/plan", headers={"Cookie": cookie_pair}))
        assert e_forb.value.code == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


# --- SiteConfig / WireGuard VPN card, config-file enroll & setup bundle ---

def test_site_config_vpn_card_config_file_enroll_and_bundle(tmp_path: Path) -> None:
    import bcrypt
    from dochazka.bundle import apply_setup_bundle, save_site_config_file
    from dochazka.cli import main as cli_main
    from dochazka.config import load_site_config
    from dochazka.web_auth import WebAuthStore, parse_bookstack_tsv

    # 1. apply_setup_bundle bootstraps config.json, .env, site_config.json & users (enforcing shared->no calendar)
    cfg_path = tmp_path / "config.json"
    env_path = tmp_path / ".env"
    site_path = tmp_path / "data" / "site_config.json"
    bundle = {
        "config": {
            "source": "home_assistant",
            "wifi": {"ssids": ["Office-WiFi"]},
            "calendar": {"enabled": True, "subject": "Práce", "location": "Kancelář"},
            "team": {
                "users_dir": str(tmp_path / "data" / "users"),
                "auth_users_path": str(tmp_path / "data" / "auth_users.json"),
                "shared_plan_path": str(tmp_path / "data" / "shared_ideal_week.xlsx"),
                "site_config_path": str(site_path),
                "shared_auth_user_id": "boss",
                "shared_auth_label": "Správci",
                "allowed_sources": ["home_assistant", "ha_tracker"],
                "login_required": True,
                "session_secret": "s3cr3t-test-session",
            },
        },
        "env": {
            "HA_URL": "http://127.0.0.1:8123",
            "TEAM_ENROLL_CODE": "invite-xyz",
            "SHARED_AUTH_USER_ID": "boss",
            "ALLOWED_SOURCES": "home_assistant,ha_tracker",
        },
        "site": {
            "org_name": "Demo Org",
            "portal_url": "https://portal.example.local",
            "cert_url": "http://cert.example.local",
            "wiki_name": "Demo Wiki",
            "local_network_label": "Kancelář LAN",
            "vpn": {
                "enabled": True,
                "protocol": "WireGuard",
                "title": "VPN přístup z domova",
                "summary": "Split-tunnel WireGuard.",
                "contact": "Kontaktujte správce.",
                "wiki_url": "javascript:alert(1)",  # must be stripped by _safe_http_url!
                "download_url": "https://www.wireguard.com/install/",
                "split_tunnel": True,
                "steps_windows": ["Stáhni WireGuard", "Importuj .conf"],
            },
        },
        "users": [
            {
                "user_id": "jan_test",
                "display_name": "Jan Test",
                "worksheet_name": "TestJ",
                "source": "lan_mac",  # restricted by allowed_sources -> coerced to home_assistant
                "ha_entity_id": "sensor.jan_wifi",
                "auth_mode": "shared",
            }
        ],
    }
    summary = apply_setup_bundle(bundle, config_path=cfg_path, site_config_path=site_path, env_path=env_path)
    assert summary["config_updated"] is True
    assert summary["site_updated"] is True
    assert "HA_URL" in summary["env_keys"]
    assert summary["enrolled_users"] == ["jan_test"]
    assert "TEAM_ENROLL_CODE=invite-xyz" in env_path.read_text(encoding="utf-8")

    cfg = load_config(cfg_path)
    registry = UserRegistry(cfg.team.users_dir)
    jan = registry.get_user("jan_test")
    assert jan is not None
    assert jan.source == "home_assistant"
    assert jan.auth_mode == "shared"
    assert jan.calendar_enabled is False

    # Seed auth accounts (admin + regular member)
    pw_hash = bcrypt.hashpw(b"secret-pw", bcrypt.gensalt(rounds=4)).decode("ascii")
    WebAuthStore(cfg.team.auth_users_path).import_accounts(
        parse_bookstack_tsv(
            f"admin@example.invalid\tAdmin\t{pw_hash}\t1\n"
            f"user@example.invalid\tUser\t{pw_hash}\t0\n"
        )
    )

    # 2. Verify live HTTP rendering of VPN card, XSS guard, template.json, /enroll/import, /api/enroll/import & /admin/site
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        # /login displays org name, wiki name, VPN card & cert link, and strips javascript: URL
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/login") as r_login:
            login_html = r_login.read().decode("utf-8")
            assert "Demo Org Docházka" in login_html
            assert "Demo Wiki" in login_html
            assert "WireGuard" in login_html
            assert "http://cert.example.local" in login_html
            assert "javascript:" not in login_html

        # Log in as non-admin user
        form_u = urllib.parse.urlencode({"identifier": "user@example.invalid", "password": "secret-pw"}).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_u:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/login", data=form_u, method="POST"))
        user_cookie = e_u.value.headers.get("Set-Cookie", "").split(";", 1)[0]

        # GET /enroll/template.json returns valid template
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/enroll/template.json", headers={"Cookie": user_cookie})) as r_tpl:
            tpl = json.loads(r_tpl.read().decode("utf-8"))
            assert tpl["source"] == "home_assistant"
            assert tpl["auth_mode"] == "shared"

        # Non-admin POST /api/enroll/import with batch users -> 403
        with pytest.raises(urllib.error.HTTPError) as e_batch:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/enroll/import",
                    data=json.dumps({"users": [{"user_id": "x1", "worksheet_name": "X1"}]}).encode("utf-8"),
                    headers={"Cookie": user_cookie, "Content-Type": "application/json"},
                    method="POST",
                )
            )
        assert e_batch.value.code == 403

        # Non-admin POST /enroll/import single user via multipart -> 303 & saved
        boundary = "----EnrollBoundary77"
        enroll_json = json.dumps(
            {
                "user_id": "eva_file",
                "display_name": "Eva File",
                "worksheet_name": "FileE",
                "source": "home_assistant",
                "auth_mode": "shared",
            }
        ).encode("utf-8")
        mp_body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="enroll_file"; filename="enroll.json"\r\n'
            "Content-Type: application/json\r\n\r\n"
        ).encode("utf-8") + enroll_json + f"\r\n--{boundary}--\r\n".encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_imp:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/enroll/import",
                    data=mp_body,
                    headers={"Cookie": user_cookie, "Content-Type": f"multipart/form-data; boundary={boundary}"},
                    method="POST",
                )
            )
        assert e_imp.value.code == 303
        assert registry.get_user("eva_file") is not None

        # Non-admin POST /admin/site -> 403
        with pytest.raises(urllib.error.HTTPError) as e_adm_forb:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/admin/site",
                    data=json.dumps({"org_name": "Hacked"}).encode("utf-8"),
                    headers={"Cookie": user_cookie, "Content-Type": "application/json"},
                    method="POST",
                )
            )
        assert e_adm_forb.value.code == 403

        # Log in as admin and update site_config.json via POST /admin/site
        form_a = urllib.parse.urlencode({"identifier": "admin@example.invalid", "password": "secret-pw"}).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_a:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/login", data=form_a, method="POST"))
        admin_cookie = e_a.value.headers.get("Set-Cookie", "").split(";", 1)[0]

        new_site = {"org_name": "Updated Org", "portal_url": "https://new.example.local", "vpn": {"enabled": False}}
        with urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/admin/site",
                data=json.dumps(new_site).encode("utf-8"),
                headers={"Cookie": admin_cookie, "Content-Type": "application/json"},
                method="POST",
            )
        ) as r_site:
            assert r_site.status == 200
        assert load_site_config(site_path).org_name == "Updated Org"
        assert load_site_config(site_path).vpn.enabled is False

        # Save again with valid wiki_url and test CLI apply-config + enroll-file
        save_site_config_file(bundle["site"], site_path)
        enroll_cli_file = tmp_path / "enroll_cli.json"
        enroll_cli_file.write_text(
            json.dumps({"user_id": "petr_cli", "worksheet_name": "CliP", "auth_mode": "shared"}),
            encoding="utf-8",
        )
        assert cli_main(["--config", str(cfg_path), "enroll-file", str(enroll_cli_file), "--no-login"]) == 0
        assert registry.get_user("petr_cli") is not None

        bundle_file = tmp_path / "setup.bundle.json"
        bundle_file.write_text(json.dumps(bundle), encoding="utf-8")
        assert cli_main(["--config", str(cfg_path), "apply-config", str(bundle_file), "--no-users", "--env-out", str(env_path), "--site-out", str(site_path)]) == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_calendar_backfill_and_dedupe_default_to_full_year(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dochazka.reconcile import parse_year_bounds

    # 1. parse_year_bounds helper
    assert parse_year_bounds(None, today=date(2026, 12, 20)) == (2026, date(2026, 1, 1), date(2026, 12, 31))
    assert parse_year_bounds("2025") == (2025, date(2025, 1, 1), date(2025, 12, 31))
    with pytest.raises(ValueError):
        parse_year_bounds("26-12")

    # 2. Web /enroll/<id> HTML shows full year instead of month input, and API defaults to full year
    base_cfg = load_config(ROOT / "server" / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(base_cfg.team, users_dir=tmp_path / "users", enroll_code="tok-year"),
    )
    registry = UserRegistry(cfg.team.users_dir)
    registry.save_user(UserProfile(user_id="year_user", worksheet_name="YearU", source="home_assistant"))
    # Create dummy token cache file so API proceeds past precondition check
    tok_file = registry.user_token_cache_path("year_user")
    tok_file.parent.mkdir(parents=True, exist_ok=True)
    tok_file.write_text("{}", encoding="utf-8")

    captured: dict[str, tuple[date, date]] = {}

    class _FakeGraphAuth:
        def __init__(self, _auth_cfg: Any) -> None:
            pass

        def acquire_token(self, interactive_ok: bool = False) -> str:
            return "fake-token"

    def _fake_backfill(**kwargs: Any) -> dict[str, Any]:
        captured["backfill"] = (kwargs["start_date"], kwargs["end_date"])
        return {"from": kwargs["start_date"].isoformat(), "to": kwargs["end_date"].isoformat(), "created": 0}

    def _fake_dedupe(**kwargs: Any) -> dict[str, Any]:
        captured["dedupe"] = (kwargs["start_date"], kwargs["end_date"])
        return {"from": kwargs["start_date"].isoformat(), "to": kwargs["end_date"].isoformat(), "duplicate_groups": []}

    import dochazka.web as web_mod

    monkeypatch.setattr(web_mod, "GraphAuth", _FakeGraphAuth)
    monkeypatch.setattr(web_mod, "backfill_calendar_from_excel", _fake_backfill)
    monkeypatch.setattr(web_mod, "dedupe_calendar_events", _fake_dedupe)

    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/enroll/year_user") as r_page:
            page_html = r_page.read().decode("utf-8")
            assert "cal-month" not in page_html
            assert "Měsíc (YYYY-MM)" not in page_html
            assert "-01-01" in page_html
            assert "-12-31" in page_html
            assert "{year:YEAR" in page_html

        headers = {"Authorization": "Bearer tok-year", "Content-Type": "application/json"}
        req_bf = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/year_user/backfill-calendar",
            data=b"{}",
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_bf) as r_bf:
            assert r_bf.status == 200
            bf_data = json.loads(r_bf.read().decode("utf-8"))

        req_ded = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/year_user/dedupe-calendar",
            data=b"{}",
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_ded) as r_ded:
            assert r_ded.status == 200
            ded_data = json.loads(r_ded.read().decode("utf-8"))

        this_year = datetime.now(ZoneInfo(cfg.scheduler.timezone)).date().year
        assert captured["backfill"] == (date(this_year, 1, 1), date(this_year, 12, 31))
        assert captured["dedupe"] == (date(this_year, 1, 1), date(this_year, 12, 31))
        assert bf_data["from"] == f"{this_year}-01-01" and bf_data["to"] == f"{this_year}-12-31"
        assert ded_data["from"] == f"{this_year}-01-01" and ded_data["to"] == f"{this_year}-12-31"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_admin_generate_enroll_config_and_start_login(tmp_path: Path) -> None:
    import bcrypt
    from dochazka.bundle import save_site_config_file
    from dochazka.web_auth import WebAuthStore, parse_bookstack_tsv

    base_cfg = load_config(ROOT / "server" / "config.example.json")
    site_path = tmp_path / "data" / "site_config.json"
    auth_path = tmp_path / "data" / "auth_users.json"
    cfg = replace(
        base_cfg,
        auth=replace(base_cfg.auth, client_id="11111111-1111-1111-1111-111111111111", tenant_id="22222222-2222-2222-2222-222222222222"),
        home_assistant=replace(base_cfg.home_assistant, token="super-secret-ha-token"),
        team=replace(
            base_cfg.team,
            users_dir=tmp_path / "data" / "users",
            auth_users_path=auth_path,
            site_config_path=site_path,
            enroll_code="team-secret-123",
            login_required=True,
            session_secret="super-secret-session-key",
            allowed_sources=["home_assistant", "ha_tracker"],
        ),
    )
    save_site_config_file(
        {
            "org_name": "Demo",
            "portal_url": "https://portal.example.local",
            "cert_url": "http://cert.example.local",
            "cert_crt_url": "http://cert.example.local/ca.crt",
            "local_wifi_name": "Office-Test-WiFi",
            "local_wifi_password": "very-secret-wifi-pass",
            "vpn": {"enabled": True, "protocol": "WireGuard", "contact": "Správce"},
        },
        site_path,
    )
    pw_hash = bcrypt.hashpw(b"pw123", bcrypt.gensalt(rounds=4)).decode("ascii")
    WebAuthStore(auth_path).import_accounts(
        parse_bookstack_tsv(
            f"admin@example.invalid\tAdmin\t{pw_hash}\t1\n"
            f"user@example.invalid\tUser\t{pw_hash}\t0\n"
        )
    )

    started_for: list[str] = []

    class _FakeFlowMgr:
        def get_status(self, _uid: str) -> dict[str, Any]:
            return {"status": "idle"}

        def start_flow(self, profile: UserProfile) -> dict[str, Any]:
            started_for.append(profile.user_id)
            return {
                "status": "pending",
                "verification_uri": "https://microsoft.com/devicelogin",
                "user_code": "ABCD1234",
                "message": "Sign in",
                "error": "",
            }

    server = create_server(cfg, host="127.0.0.1", port=0, flow_manager=_FakeFlowMgr())  # type: ignore[arg-type]
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        # Login as non-admin -> 403 on /admin/generate-config
        with pytest.raises(urllib.error.HTTPError) as e_u:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/login",
                    data=urllib.parse.urlencode({"identifier": "user@example.invalid", "password": "pw123"}).encode("utf-8"),
                    method="POST",
                )
            )
        user_cookie = e_u.value.headers.get("Set-Cookie", "").split(";", 1)[0]
        form_gen = urllib.parse.urlencode(
            {
                "user_id": "novy_clen",
                "display_name": "Nový Člen",
                "worksheet_name": "NovyC",
                "auth_mode": "own",
                "source": "home_assistant",
                "ha_entity_id": "sensor.phone_wifi",
                "include_site": "1",
                "include_enroll_code": "1",
                "include_wifi_password": "1",
            }
        ).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_forb:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/admin/generate-config", data=form_gen, headers={"Cookie": user_cookie}, method="POST"))
        assert e_forb.value.code == 403

        # Login HTML must NEVER expose local_wifi_password
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/login") as r_login:
            assert "very-secret-wifi-pass" not in r_login.read().decode("utf-8")

        # Login as admin -> generates downloadable enroll JSON without server secrets
        with pytest.raises(urllib.error.HTTPError) as e_a:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/login",
                    data=urllib.parse.urlencode({"identifier": "admin@example.invalid", "password": "pw123"}).encode("utf-8"),
                    method="POST",
                )
            )
        admin_cookie = e_a.value.headers.get("Set-Cookie", "").split(";", 1)[0]
        with urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/admin/generate-config", data=form_gen, headers={"Cookie": admin_cookie}, method="POST")
        ) as r_gen:
            assert r_gen.status == 200
            assert 'filename="novy_clen.enroll.json"' in r_gen.headers.get("Content-Disposition", "")
            raw_text = r_gen.read().decode("utf-8")
            assert "super-secret-ha-token" not in raw_text
            assert "super-secret-session-key" not in raw_text
            pkg = json.loads(raw_text)

        assert pkg["schema"] == "ddmp6-dochazka-enroll/v1"
        assert pkg["portal_url"] == "https://portal.example.local"
        assert pkg["cert_crt_url"] == "http://cert.example.local/ca.crt"
        assert pkg["local_wifi_name"] == "Office-Test-WiFi"
        assert pkg["local_wifi_password"] == "very-secret-wifi-pass"
        assert pkg["vpn"]["enabled"] is True
        assert pkg["enroll_code"] == "team-secret-123"
        assert pkg["user"]["auth_mode"] == "own"

        # Without include_wifi_password, Wi-Fi password must be omitted
        form_gen_nopw = urllib.parse.urlencode(
            {
                "user_id": "novy_clen",
                "worksheet_name": "NovyC",
                "auth_mode": "own",
                "source": "home_assistant",
                "include_site": "1",
            }
        ).encode("utf-8")
        with urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/admin/generate-config", data=form_gen_nopw, headers={"Cookie": admin_cookie}, method="POST")
        ) as r_nopw:
            nopw_pkg = json.loads(r_nopw.read().decode("utf-8"))
        assert "local_wifi_password" not in nopw_pkg

        # Round-trip generated file into POST /api/enroll/import with start_login=true (no session cookie!)
        pkg["start_login"] = True
        req_imp = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/enroll/import",
            data=json.dumps(pkg).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_imp) as r_imp:
            assert r_imp.status == 200
            imp_data = json.loads(r_imp.read().decode("utf-8"))
        assert imp_data["ok"] is True
        assert imp_data["enrolled"] == ["novy_clen"]
        assert imp_data["device_flow"]["status"] == "pending"
        assert imp_data["device_flow"]["user_code"] == "ABCD1234"
        assert started_for == ["novy_clen"]
        reg = UserRegistry(cfg.team.users_dir)
        saved = reg.get_user("novy_clen")
        assert saved is not None and saved.calendar_enabled is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_web_pkce_auth_code_flow_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base_cfg = load_config(ROOT / "server" / "config.example.json")
    cfg = replace(
        base_cfg,
        auth=replace(
            base_cfg.auth,
            client_id="11111111-1111-1111-1111-111111111111",
            tenant_id="22222222-2222-2222-2222-222222222222",
        ),
        team=replace(base_cfg.team, users_dir=tmp_path / "users"),
    )
    registry = UserRegistry(cfg.team.users_dir)
    registry.save_user(UserProfile(user_id="pkce_user", worksheet_name="PkceU", source="home_assistant", auth_mode="own"))

    class _FakeApp:
        def initiate_auth_code_flow(self, scopes: list[str], redirect_uri: str) -> dict[str, Any]:
            assert redirect_uri == "http://localhost"
            return {"state": "xyz", "auth_uri": "https://login.microsoftonline.com/tenant/oauth2/v2.0/authorize?state=xyz"}

        def acquire_token_by_auth_code_flow(self, flow: dict[str, Any], auth_response: dict[str, str]) -> dict[str, Any]:
            assert flow["state"] == "xyz"
            assert auth_response["code"] == "abc123"
            return {
                "access_token": "fake-access-token",
                "id_token_claims": {"name": "PKCE User", "preferred_username": "pkce@example.invalid"},
            }

    class _FakeGraphAuth:
        def __init__(self, auth_cfg: Any) -> None:
            self.auth_cfg = auth_cfg

        def _get_app(self) -> _FakeApp:
            return _FakeApp()

        def _extract_token(self, result: dict[str, Any]) -> str:
            self.auth_cfg.token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.auth_cfg.token_cache_path.write_text('{"AccessToken":{}}', encoding="utf-8")
            return str(result["access_token"])

    class _FakeGraphClient:
        def __init__(self, _token: str) -> None:
            pass

        def get_me(self) -> dict[str, str]:
            return {"displayName": "PKCE User", "userPrincipalName": "pkce@example.invalid"}

    import dochazka.web as web_mod

    monkeypatch.setattr(web_mod, "GraphAuth", _FakeGraphAuth)
    monkeypatch.setattr(web_mod, "GraphClient", _FakeGraphClient)

    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        # Start PKCE flow
        with pytest.raises(urllib.error.HTTPError) as e_start:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/enroll/pkce_user/pkce-start", data=b"", method="POST"))
        assert e_start.value.code == 303

        # Detail page displays auth_uri + callback_url form
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/enroll/pkce_user") as r_det:
            html_body = r_det.read().decode("utf-8")
            assert "login.microsoftonline.com/tenant/oauth2/v2.0/authorize" in html_body
            assert "name='callback_url'" in html_body

        # Complete PKCE flow by pasting redirected localhost URL
        cb_data = urllib.parse.urlencode({"callback_url": "http://localhost/?code=abc123&state=xyz"}).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_done:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/enroll/pkce_user/pkce-complete", data=cb_data, method="POST"))
        assert e_done.value.code == 303

        assert registry.has_token_cache("pkce_user") is True
        updated = registry.get_user("pkce_user")
        assert updated is not None and updated.email == "pkce@example.invalid"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_wireguard_store_matching_and_me_self_service_isolation(tmp_path: Path) -> None:
    import bcrypt
    from dochazka.bundle import save_site_config_file
    from dochazka.web_auth import WebAuthStore, parse_bookstack_tsv
    from dochazka.wireguard import WireGuardProfile, WireGuardStore, sanitize_tunnel_name

    assert sanitize_tunnel_name("Úřad VPN 2026!") == "Urad-VPN-2026"
    assert sanitize_tunnel_name("") == "work-vpn"

    wg_path = tmp_path / "data" / "wireguard_profiles.json"
    wg_store = WireGuardStore(wg_path)
    wg_store.save_profiles(
        [
            WireGuardProfile(
                client_id="c1",
                name="Karel",
                email="karel@example.invalid",
                address="198.51.100.2",
                enabled=True,
                tunnel_name="demo-vpn",
                conf_text="[Interface]\nPrivateKey = FAKE_KEY_KAREL\nAddress = 198.51.100.2/24\n",
            ),
            WireGuardProfile(
                client_id="c2",
                name="Lucie",
                email="lucie@example.invalid",
                address="198.51.100.3",
                enabled=True,
                tunnel_name="demo-vpn",
                conf_text="[Interface]\nPrivateKey = FAKE_KEY_LUCIE\nAddress = 198.51.100.3/24\n",
            ),
        ]
    )
    assert wg_store.find_for_user(email="KAREL@example.invalid").client_id == "c1"
    assert wg_store.find_for_user(display_name="Lucie Nováková").client_id == "c2"

    base_cfg = load_config(ROOT / "server" / "config.example.json")
    site_path = tmp_path / "data" / "site_config.json"
    auth_path = tmp_path / "data" / "auth_users.json"
    cfg = replace(
        base_cfg,
        team=replace(
            base_cfg.team,
            users_dir=tmp_path / "data" / "users",
            auth_users_path=auth_path,
            site_config_path=site_path,
            wireguard_profiles_path=wg_path,
            enroll_code="invite-vpn",
            login_required=True,
            session_secret="sess-secret-vpn",
        ),
    )
    save_site_config_file(
        {
            "org_name": "Demo",
            "portal_url": "https://portal.example.local",
            "local_wifi_name": "Demo-WiFi",
            "local_wifi_password": "demo-wifi-password",
            "vpn": {"enabled": True, "protocol": "WireGuard", "tunnel_name": "demo-vpn"},
        },
        site_path,
    )
    pw_hash = bcrypt.hashpw(b"pw123", bcrypt.gensalt(rounds=4)).decode("ascii")
    WebAuthStore(auth_path).import_accounts(
        parse_bookstack_tsv(
            f"karel@example.invalid\tKarel\t{pw_hash}\t0\n"
            f"lucie@example.invalid\tLucie\t{pw_hash}\t1\n"
        )
    )

    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        # Unauthenticated /api/me/vpn.conf and /api/me/enroll.json -> 401
        for ep in ("/api/me/vpn.conf", "/api/me/enroll.json"):
            with pytest.raises(urllib.error.HTTPError) as e_unauth:
                opener.open(f"http://127.0.0.1:{port}{ep}")
            assert e_unauth.value.code == 401

        # Log in as Karel
        with pytest.raises(urllib.error.HTTPError) as e_k:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/login",
                    data=urllib.parse.urlencode({"identifier": "karel@example.invalid", "password": "pw123"}).encode("utf-8"),
                    method="POST",
                )
            )
        k_cookie = e_k.value.headers.get("Set-Cookie", "").split(";", 1)[0]

        # Dashboard shows download card WITHOUT leaking PrivateKey or Wi-Fi password into HTML
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Cookie": k_cookie})) as r_dash:
            dash_html = r_dash.read().decode("utf-8")
            assert "/api/me/enroll.json" in dash_html
            assert "/api/me/vpn.conf" in dash_html
            assert "FAKE_KEY_KAREL" not in dash_html
            assert "FAKE_KEY_LUCIE" not in dash_html
            assert "demo-wifi-password" not in dash_html

        # Karel downloads strictly his own vpn.conf and enroll.json
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/me/vpn.conf", headers={"Cookie": k_cookie})) as r_conf:
            conf_text = r_conf.read().decode("utf-8")
            assert "FAKE_KEY_KAREL" in conf_text
            assert "FAKE_KEY_LUCIE" not in conf_text
            assert 'filename="demo-vpn.conf"' in r_conf.headers.get("Content-Disposition", "")

        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/me/enroll.json", headers={"Cookie": k_cookie})) as r_enr:
            pkg = json.loads(r_enr.read().decode("utf-8"))
            assert pkg["vpn_tunnel_name"] == "demo-vpn"
            assert pkg["vpn_auto_switch"] is True
            assert "FAKE_KEY_KAREL" in pkg["vpn_client_conf"]
            assert "FAKE_KEY_LUCIE" not in pkg["vpn_client_conf"]
            assert pkg["local_wifi_name"] == "Demo-WiFi"
            assert pkg["local_wifi_password"] == "demo-wifi-password"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_infranet_cert_portal_and_accounts_matrix(tmp_path: Path) -> None:
    import bcrypt
    from dochazka.accounts import build_accounts_matrix
    from dochazka.bundle import save_site_config_file
    from dochazka.web_auth import WebAuthStore, parse_bookstack_tsv
    from dochazka.wireguard import WireGuardProfile, WireGuardStore

    cert_dir = tmp_path / "cert_assets"
    cert_dir.mkdir(parents=True)
    (cert_dir / "ca.crt").write_text("-----BEGIN CERTIFICATE-----\nDEMO\n-----END CERTIFICATE-----\n", encoding="utf-8")
    (cert_dir / "install-ca.cmd").write_text("@echo off\r\n", encoding="utf-8")
    (cert_dir / "qr-cert.svg").write_text("<svg></svg>", encoding="utf-8")
    (cert_dir / "secret.txt").write_text("MUST_NOT_BE_SERVED", encoding="utf-8")

    site_path = tmp_path / "data" / "site_config.json"
    auth_path = tmp_path / "data" / "auth_users.json"
    wg_path = tmp_path / "data" / "wireguard_profiles.json"
    users_dir = tmp_path / "data" / "users"

    save_site_config_file(
        {
            "portal_name": "Infranet",
            "org_name": "Demo Org",
            "portal_url": "https://infranet.example.local",
            "cert_url": "http://cert.example.local",
            "cert": {
                "enabled": True,
                "title": "Demo Certifikát",
                "ca_name": "Demo Local Root CA",
                "sha256": "AA:BB:CC:DD",
                "crt_filename": "ca.crt",
                "pem_filename": "ca.pem",
                "mobileconfig_filename": "ca.mobileconfig",
                "cmd_filename": "install-ca.cmd",
                "ps1_filename": "install-ca.ps1",
                "qr_filename": "qr-cert.svg",
                "assets_base_url": "/cert",
            },
            "services": [
                {"name": "Wiki", "url": "https://wiki.example.local/", "description": "Docs"},
                {"name": "Bad", "url": "javascript:alert(1)", "description": "Must be stripped"},
            ],
        },
        site_path,
    )

    pw_hash = bcrypt.hashpw(b"pw123", bcrypt.gensalt(rounds=4)).decode("ascii")
    auth_store = WebAuthStore(auth_path)
    auth_store.import_accounts(
        parse_bookstack_tsv(
            f"admin@example.invalid\tAdmin User\t{pw_hash}\t1\n"
            f"novak@example.invalid\tTomas Novak\t{pw_hash}\t0\n"
        )
    )
    wg_store = WireGuardStore(wg_path)
    wg_store.save_profiles(
        [
            WireGuardProfile(
                client_id="w1",
                name="Tomas Novak",
                email="novak@example.invalid",
                address="198.51.100.10",
                enabled=True,
                tunnel_name="demo-vpn",
                conf_text="[Interface]\nPrivateKey = SUPER_SECRET_WG_KEY\n",
            ),
            WireGuardProfile(
                client_id="w_svc",
                name="Service tunnel",
                email="",
                address="198.51.100.99",
                enabled=True,
                tunnel_name="demo-vpn",
                conf_text="[Interface]\nPrivateKey = SVC_KEY\n",
            ),
        ]
    )
    registry = UserRegistry(users_dir)
    registry.save_user(
        UserProfile(
            user_id="novak",
            display_name="Tomas Novak",
            email="novak@example.invalid",
            worksheet_name="Novak",
            source="home_assistant",
            enabled=True,
        )
    )

    base_cfg = load_config(ROOT / "server" / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(
            base_cfg.team,
            users_dir=users_dir,
            auth_users_path=auth_path,
            site_config_path=site_path,
            wireguard_profiles_path=wg_path,
            cert_assets_dir=cert_dir,
            login_required=True,
            session_secret="infranet-test-secret",
        ),
    )

    matrix = build_accounts_matrix(auth_store, wg_store, registry, cfg)
    assert matrix["summary"]["bookstack_total"] == 2
    assert matrix["summary"]["bookstack_admins"] == 1
    assert matrix["summary"]["wg_paired"] == 1
    assert matrix["summary"]["wg_total"] == 2
    assert matrix["summary"]["dochazka_enrolled"] == 1
    assert len(matrix["orphan_wg"]) == 1 and matrix["orphan_wg"][0]["name"] == "Service tunnel"

    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        # 1. /cert, /cert/health and whitelisted assets work WITHOUT login
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/cert") as r_cert:
            cert_html = r_cert.read().decode("utf-8")
            assert "Infranet" in cert_html
            assert "Demo Certifikát" in cert_html
            assert "AA:BB:CC:DD" in cert_html
            assert "install-ca.cmd" in cert_html
            assert "javascript:" not in cert_html
            assert "https://wiki.example.local/" in cert_html

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/cert/health") as r_h:
            assert json.loads(r_h.read().decode("utf-8")) == {"ok": True}

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/cert/ca.crt") as r_crt:
            assert b"BEGIN CERTIFICATE" in r_crt.read()

        # Non-whitelisted file and path traversal -> 404
        for bad in ("/cert/secret.txt", "/cert/..%2fsecret.txt"):
            with pytest.raises(urllib.error.HTTPError) as e_404:
                opener.open(f"http://127.0.0.1:{port}{bad}")
            assert e_404.value.code == 404

        # 2. /accounts requires login (303) and admin role (403 for member)
        with pytest.raises(urllib.error.HTTPError) as e_redir:
            opener.open(f"http://127.0.0.1:{port}/accounts")
        assert e_redir.value.code == 303

        with pytest.raises(urllib.error.HTTPError) as e_u:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/login",
                    data=urllib.parse.urlencode({"identifier": "novak@example.invalid", "password": "pw123"}).encode("utf-8"),
                    method="POST",
                )
            )
        user_cookie = e_u.value.headers.get("Set-Cookie", "").split(";", 1)[0]
        with pytest.raises(urllib.error.HTTPError) as e_forb:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/accounts", headers={"Cookie": user_cookie}))
        assert e_forb.value.code == 403

        # 3. Admin views /accounts (no key leak!), downloads vpn-conf, and toggles user enabled flag
        with pytest.raises(urllib.error.HTTPError) as e_a:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/login",
                    data=urllib.parse.urlencode({"identifier": "admin@example.invalid", "password": "pw123"}).encode("utf-8"),
                    method="POST",
                )
            )
        admin_cookie = e_a.value.headers.get("Set-Cookie", "").split(";", 1)[0]

        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/accounts", headers={"Cookie": admin_cookie})) as r_acc:
            acc_html = r_acc.read().decode("utf-8")
            assert "Správa účtů" in acc_html
            assert "198.51.100.10" in acc_html
            assert "Service tunnel" in acc_html
            assert "SUPER_SECRET_WG_KEY" not in acc_html

        with urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/admin/accounts/vpn-conf?email=novak@example.invalid", headers={"Cookie": admin_cookie})
        ) as r_wc:
            assert b"SUPER_SECRET_WG_KEY" in r_wc.read()

        with pytest.raises(urllib.error.HTTPError) as e_tog:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/admin/accounts/toggle",
                    data=urllib.parse.urlencode({"user_id": "novak"}).encode("utf-8"),
                    headers={"Cookie": admin_cookie},
                    method="POST",
                )
            )
        assert e_tog.value.code == 303
        assert registry.get_user("novak").enabled is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_bonus_items_config_profile_notes_and_bundle(tmp_path: Path) -> None:
    from dochazka.bundle import enroll_users_from_payload
    from dochazka.cli import _build_excel_note, build_parser, cmd_users
    from dochazka.config import format_bonus_detail, normalize_bonus_items, resolve_bonus_hours

    items = normalize_bonus_items(
        [
            {"label": "Práce z domova", "hours": 1.5},
            {"label": "Dojíždění", "hours": 0.5},
            {"label": "Ignorováno", "hours": 0},
        ]
    )
    assert items == [
        {"label": "Práce z domova", "hours": 1.5},
        {"label": "Dojíždění", "hours": 0.5},
    ]
    assert resolve_bonus_hours(99.0, items) == 2.0
    assert format_bonus_detail(2.0, items) == "+2 h (Práce z domova 1.5 h + Dojíždění 0.5 h)"
    assert format_bonus_detail(0.0, []) == "0 h"

    with pytest.raises(ValueError):
        normalize_bonus_items([{"label": "Bad", "hours": -1}])
    with pytest.raises(ValueError):
        normalize_bonus_items([{"label": "Bad", "hours": 13}])

    cfg_path = tmp_path / "config.json"
    cfg_data = {
        "auth": {"tenant_id": "t", "client_id": "c"},
        "hours": {
            "bonus_hours": 3,
            "bonus_items": [
                {"label": "Práce z domova", "hours": 1},
                {"label": "Dojíždění", "hours": 1.5},
            ],
            "max_hours_per_day": 12,
            "bonus_on_non_working_days": False,
        },
        "excel": {"sharepoint_url": "https://example.invalid/x.xlsx", "worksheet_name": "Test"},
        "team": {"users_dir": str(tmp_path / "users"), "enroll_code": "kod-bonus"},
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.hours.bonus_hours == pytest.approx(2.5)
    assert len(cfg.hours.bonus_items) == 2
    assert cfg.hours.bonus_on_non_working_days is False

    # Note helper: working day includes breakdown; non-working day with flag false omits bonus
    alloc_work = allocate_excel_day(
        date(2026, 9, 25),
        360.0,
        bonus_hours=cfg.hours.bonus_hours,
        bonus_on_non_working_days=False,
    )
    note_work = _build_excel_note(cfg, alloc_work)
    assert "Práce z domova 1 h" in note_work
    assert "Dojíždění 1.5 h" in note_work

    alloc_wknd = allocate_excel_day(
        date(2026, 9, 26),
        240.0,
        bonus_hours=cfg.hours.bonus_hours,
        bonus_on_non_working_days=False,
    )
    note_wknd = _build_excel_note(cfg, alloc_wknd)
    assert note_wknd.split(",")[0] == "Práce 4.0 h"

    # Bundle enroll preserves bonus_items and supports explicit bonus_hours=0 override
    registry = UserRegistry(cfg.team.users_dir)
    enrolled = enroll_users_from_payload(
        {
            "users": [
                {
                    "user_id": "bon_items",
                    "worksheet_name": "Items",
                    "bonus_items": [{"label": "Dojíždění", "hours": 1.0}, {"label": "Práce mimo pracoviště", "hours": 0.5}],
                },
                {
                    "user_id": "bon_zero",
                    "worksheet_name": "Zero",
                    "bonus_hours": 0,
                },
            ]
        },
        cfg,
        registry,
    )
    by_id = {u.user_id: u for u in enrolled}
    assert by_id["bon_items"].bonus_hours == pytest.approx(1.5)
    assert len(by_id["bon_items"].bonus_items) == 2
    assert by_id["bon_zero"].bonus_hours == 0.0
    assert by_id["bon_zero"].bonus_items == []

    # Round-trip build_user_config
    ucfg = build_user_config(cfg, by_id["bon_items"], registry)
    assert ucfg.hours.bonus_hours == pytest.approx(1.5)
    assert ucfg.hours.bonus_items == by_id["bon_items"].bonus_items

    # CLI users set-hours
    parser = build_parser()
    args = parser.parse_args(
        [
            "users",
            "set-hours",
            "bon_zero",
            "--bonus-item",
            "Dojíždění=1",
            "--bonus-item",
            "Práce z domova=2",
            "--bonus-on-non-working-days",
            "true",
            "--max-hours",
            "10",
        ]
    )
    assert cmd_users(cfg, args) == 0
    reloaded = registry.get_user("bon_zero")
    assert reloaded is not None
    assert reloaded.bonus_hours == pytest.approx(3.0)
    assert reloaded.bonus_on_non_working_days is True
    assert reloaded.max_hours_per_day == 10

    args_zero = parser.parse_args(["users", "set-hours", "bon_zero", "--bonus-hours", "0"])
    assert cmd_users(cfg, args_zero) == 0
    reloaded_zero = registry.get_user("bon_zero")
    assert reloaded_zero is not None
    assert reloaded_zero.bonus_hours == 0.0
    assert reloaded_zero.bonus_items == []


def test_configurable_bonus_manual_override_api_and_web_ui(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "auth": {"tenant_id": "t", "client_id": "c"},
                "hours": {"bonus_hours": 3, "max_hours_per_day": 12},
                "excel": {"sharepoint_url": "https://example.invalid/x.xlsx", "worksheet_name": "Test", "hours_col": "D"},
                "team": {"users_dir": str(tmp_path / "users"), "enroll_code": "kod-b"},
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    registry = UserRegistry(cfg.team.users_dir)
    profile = registry.save_user(
        UserProfile(
            user_id="buser",
            display_name="Bonus User",
            worksheet_name="Test",
            source="home_assistant",
        )
    )
    user_cfg = build_user_config(cfg, profile, registry)
    store = AttendanceStore(registry.user_log_path("buser"))

    # Per-entry bonus override: 0 h and 1.5 h
    res0 = log_manual_work_entry(
        cfg=user_cfg,
        store=store,
        target_date=date(2026, 9, 25),
        start_time="08:00",
        hours=6.0,
        excel_mode="auto",
        bonus_hours_override=0.0,
        write_calendar=False,
        write_excel=False,
        dry_run=True,
    )
    assert res0["bonus_hours_applied"] == 0.0
    assert res0["excel_hours"] == 6

    res15 = log_manual_work_entry(
        cfg=user_cfg,
        store=store,
        target_date=date(2026, 9, 25),
        start_time="08:00",
        hours=6.0,
        excel_mode="auto",
        bonus_hours_override=1.5,
        write_calendar=False,
        write_excel=False,
        dry_run=True,
    )
    assert res15["bonus_hours_applied"] == pytest.approx(1.5)
    assert res15["excel_hours"] == 7.5  # 6.0 + 1.5 -> 7.5 (0.5 h step)

    with pytest.raises(ValueError):
        log_manual_work_entry(
            cfg=user_cfg,
            store=store,
            target_date=date(2026, 9, 25),
            start_time="08:00",
            hours=6.0,
            bonus_hours_override=-0.5,
            write_calendar=False,
            write_excel=False,
            dry_run=True,
        )

    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect())
    try:
        # Unauth GET/POST settings -> 401
        with pytest.raises(urllib.error.HTTPError) as e_g:
            opener.open(f"http://127.0.0.1:{port}/api/users/buser/settings")
        assert e_g.value.code == 401

        with pytest.raises(urllib.error.HTTPError) as e_p:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/users/buser/settings",
                    data=b'{"bonus_hours":0}',
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
            )
        assert e_p.value.code == 401

        # Auth POST settings with breakdown items
        req_set = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/buser/settings",
            data=json.dumps(
                {
                    "bonus_items": [
                        {"label": "Práce z domova", "hours": 1.0},
                        {"label": "Dojíždění", "hours": 0.5},
                    ],
                    "bonus_on_non_working_days": False,
                    "max_hours_per_day": 10,
                }
            ).encode("utf-8"),
            headers={"Authorization": "Bearer kod-b", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_set) as r_set:
            d_set = json.loads(r_set.read().decode("utf-8"))
        assert d_set["ok"] is True
        assert d_set["bonus_hours"] == pytest.approx(1.5)
        assert d_set["bonus_on_non_working_days"] is False
        assert d_set["max_hours_per_day"] == 10

        # GET settings reflects update
        req_get = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/buser/settings",
            headers={"Authorization": "Bearer kod-b"},
        )
        with urllib.request.urlopen(req_get) as r_get:
            d_get = json.loads(r_get.read().decode("utf-8"))
        assert "Dojíždění 0.5 h" in d_get["bonus_summary"]

        # Profile HTML renders simplified 1-click attendance fields (no raw JSON log or dry-run button)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/enroll/buser") as r_prof:
            prof_html = r_prof.read().decode("utf-8")
        assert "id='bonus-settings'" in prof_html
        assert "id='lh-wfh'" in prof_html
        assert "id='lh-commute'" in prof_html
        assert "id='lh-ooo'" in prof_html
        assert "id='lh-save-btn'" in prof_html
        assert "id='lh-dry-btn'" not in prof_html
        assert "<pre id='lh-out'" not in prof_html
        assert "<pre id='topup-out'" not in prof_html
        assert "JSON.stringify(d,null,2)" not in prof_html
        assert "Dojíždění" in prof_html

        # Form POST /enroll/buser/settings sets custom label + clears non-working bonus flag
        form_data = urllib.parse.urlencode(
            {
                "enroll_code": "kod-b",
                "bonus_flags_present": "1",
                "bonus_wfh": "0",
                "bonus_commute": "1",
                "bonus_ooo": "0",
                "bonus_custom_label": "Pohotovost",
                "bonus_custom_hours": "0.5",
                "skip_weekends_and_holidays": "1",
                "max_hours_per_day": "11",
            }
        ).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_form:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/enroll/buser/settings",
                    data=form_data,
                    method="POST",
                )
            )
        assert e_form.value.code == 303
        assert e_form.value.headers.get("Location") == "/enroll/buser?saved=hours"
        upd_prof = registry.get_user("buser")
        assert upd_prof is not None
        assert upd_prof.bonus_hours == pytest.approx(1.5)
        assert any(it["label"] == "Pohotovost" for it in upd_prof.bonus_items)
        assert upd_prof.bonus_on_non_working_days is False
        assert upd_prof.max_hours_per_day == 11

        # POST log-hours with explicit bonus_hours=0 override
        req_lh = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/buser/log-hours",
            data=json.dumps(
                {
                    "date": "2026-09-25",
                    "start_time": "09:00",
                    "hours": 5,
                    "excel_mode": "auto",
                    "bonus_hours": 0,
                    "write_calendar": False,
                    "write_excel": False,
                    "dry_run": True,
                }
            ).encode("utf-8"),
            headers={"Authorization": "Bearer kod-b", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_lh) as r_lh:
            d_lh = json.loads(r_lh.read().decode("utf-8"))
        assert d_lh["bonus_hours_applied"] == 0.0
        assert d_lh["excel_hours"] == 5

        # Admin generate-config includes custom bonus_hours=0 and bonus_on_non_working_days=False
        gen_form = urllib.parse.urlencode(
            {
                "enroll_code": "kod-b",
                "user_id": "gen_u",
                "display_name": "Gen User",
                "worksheet_name": "Gen",
                "source": "home_assistant",
                "auth_mode": "own",
                "bonus_hours": "0",
                "max_hours_per_day": "9",
            }
        ).encode("utf-8")
        with urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/admin/generate-config", data=gen_form, method="POST")
        ) as r_gen:
            gen_pkg = json.loads(r_gen.read().decode("utf-8"))
        assert gen_pkg["user"]["bonus_hours"] == 0.0
        assert gen_pkg["user"]["bonus_on_non_working_days"] is False
        assert gen_pkg["user"]["max_hours_per_day"] == 9
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_half_hour_rounding_end_to_end(tmp_path: Path) -> None:
    from dochazka.graph_client import GraphClient

    # 0.5 h rounding rules (half-up)
    assert compute_earned_hours(375.0, date(2026, 9, 25), bonus_hours=0.0, rounding_step=0.5) == 6.5  # 6h15m -> 6.5
    assert compute_earned_hours(374.0, date(2026, 9, 25), bonus_hours=0.0, rounding_step=0.5) == 6.0  # 6h14m -> 6.0
    assert compute_earned_hours(405.0, date(2026, 9, 25), bonus_hours=0.0, rounding_step=0.5) == 7.0  # 6h45m -> 7.0
    assert compute_earned_hours(375.0, date(2026, 9, 25), bonus_hours=0.0, rounding_step=1.0) == 6.0

    # Carryover with 0.5 h precision & 12 h cap
    alloc1 = allocate_excel_day(
        date(2026, 9, 25),
        600.0,  # 10 h
        carryover_in=0.0,
        bonus_hours=2.5,
        max_hours_per_day=12,
        rounding_step=0.5,
    )
    assert alloc1.earned_hours == 12.5
    assert alloc1.excel_hours == 12.0
    assert alloc1.carryover_out == 0.5

    alloc2 = allocate_excel_day(
        date(2026, 9, 29),
        180.0,  # 3 h
        carryover_in=alloc1.carryover_out,
        bonus_hours=0.0,
        max_hours_per_day=12,
        rounding_step=0.5,
    )
    assert alloc2.excel_hours == 3.5
    assert alloc2.carryover_out == 0.0

    # GraphClient.update_attendance_row keeps 7.5 float and normalizes 8.0 -> 8 int
    gc = GraphClient("dummy-token")
    ecfg = ExcelConfig(
        sharepoint_url="https://example.invalid/x.xlsx",
        worksheet_name="Test",
        date_col="A",
        hours_col="C",
        start_col="",
        end_col="",
        note_col="",
        protect_formulas=True,
        time_format="%H:%M",
    )
    r_half = gc.update_attendance_row("d", "i", "Test", 5, datetime(2026, 9, 25, 8, 0), datetime(2026, 9, 25, 15, 30), 7.5, ecfg, dry_run=True)
    assert r_half[0]["value"] == 7.5
    r_whole = gc.update_attendance_row("d", "i", "Test", 5, datetime(2026, 9, 25, 8, 0), datetime(2026, 9, 25, 16, 0), 8.0, ecfg, dry_run=True)
    assert r_whole[0]["value"] == 8 and isinstance(r_whole[0]["value"], int)

    # Monthly shortfall + topup preserve 6.5 h Friday
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "auth": {"tenant_id": "t", "client_id": "c"},
                "hours": {"bonus_hours": 3, "max_hours_per_day": 12, "rounding_step": 0.5},
                "excel": {"sharepoint_url": "https://example.invalid/x.xlsx", "worksheet_name": "Test", "hours_col": "C"},
                "team": {"users_dir": str(tmp_path / "users")},
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.hours.rounding_step == 0.5
    iw = _sample_ideal_week_dict()
    iw["days"]["fri"]["planned_hours"] = 6.5
    store = AttendanceStore(tmp_path / "att.json")
    rep = compute_monthly_shortfall(cfg, store, iw, 2026, 9, today=date(2026, 9, 4))
    fri = [d for d in rep["deficient_days"] if d["date"] == "2026-09-04"][0]
    assert fri["topup_to_hours"] == 6.5

    res_top = apply_monthly_topup(cfg, store, iw, 2026, 9, today=date(2026, 9, 4), dry_run=True, skip_excel=True, skip_calendar=True)
    fri_top = [d for d in res_top["days"] if d["date"] == "2026-09-04"][0]
    assert fri_top["new_hours"] == 6.5


def test_same_surname_collisions_and_brand_identity(tmp_path: Path) -> None:
    import bcrypt

    from dochazka.accounts import build_accounts_matrix
    from dochazka.web_auth import AuthAccount, WebAuthStore
    from dochazka.wireguard import WireGuardProfile, WireGuardStore

    # Shared plan with two colliding surname tabs (pure stdlib OOXML zip)
    plan_path = tmp_path / "data" / "shared_ideal_week.xlsx"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_bytes(
        _make_synthetic_xlsx(
            [
                ("Novak", "visible", [(1, {"A": ("Pracovní doba", None)})]),
                ("Novak Druha", "visible", [(1, {"A": ("Pracovní doba", None)})]),
            ]
        )
    )

    # BookStack accounts sharing surname Novak
    auth_path = tmp_path / "data" / "auth_users.json"
    auth_store = WebAuthStore(auth_path)
    pw_hash = bcrypt.hashpw(b"pw123", bcrypt.gensalt(rounds=4)).decode("ascii")
    auth_store.import_accounts(
        [
            AuthAccount(name="Admin", email="admin@example.invalid", password_hash=pw_hash, is_admin=True),
            AuthAccount(name="Jakub", email="jakub.novak@example.invalid", password_hash=pw_hash, is_admin=False),
            AuthAccount(name="Klara", email="klara.novak@example.invalid", password_hash=pw_hash, is_admin=False),
        ]
    )

    wg_path = tmp_path / "data" / "wireguard_profiles.json"
    wg_store = WireGuardStore(wg_path)
    wg_store.save_profiles(
        [
            WireGuardProfile(client_id="1", name="Jakub", email="jakub.novak@example.invalid", address="198.51.100.11", enabled=True, conf_text="[Interface]\n"),
            WireGuardProfile(client_id="2", name="Klara", email="klara.novak@example.invalid", address="198.51.100.12", enabled=True, conf_text="[Interface]\n"),
        ]
    )
    # Never cross-match a profile belonging to a different email
    klara_wg = wg_store.find_for_user(email="klara.novak@example.invalid", display_name="Jakub")
    assert klara_wg is not None and klara_wg.email == "klara.novak@example.invalid"
    assert wg_store.find_for_user(email="other@example.invalid", display_name="Jakub") is None

    # Brand logo asset inside cert_assets_dir
    cert_dir = tmp_path / "cert_assets"
    cert_dir.mkdir(parents=True, exist_ok=True)
    logo_bytes = b"\x89PNG\r\n\x1a\nfake-logo"
    (cert_dir / "hwlab-logo.png").write_bytes(logo_bytes)

    site_path = tmp_path / "data" / "site_config.json"
    site_path.write_text(
        json.dumps({"portal_name": "Infranet", "org_name": "HWLab", "brand_logo_filename": "hwlab-logo.png"}),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "auth": {"tenant_id": "t", "client_id": "c"},
                "excel": {"sharepoint_url": "https://example.invalid/x.xlsx", "worksheet_name": "Test"},
                "team": {
                    "users_dir": str(tmp_path / "users"),
                    "login_required": True,
                    "auth_users_path": str(auth_path),
                    "shared_plan_path": str(plan_path),
                    "site_config_path": str(site_path),
                    "wireguard_profiles_path": str(wg_path),
                    "cert_assets_dir": str(cert_dir),
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    registry = UserRegistry(cfg.team.users_dir)

    # Enroll Jakub with sheet Novak; Klara must NOT match Jakub or auto-pick Novak
    registry.save_user(UserProfile(user_id="jakub_novak", display_name="Jakub", email="jakub.novak@example.invalid", worksheet_name="Novak"))
    matrix = build_accounts_matrix(auth_store, wg_store, registry, cfg, shared_plan_path=plan_path)
    by_email = {r["email"]: r for r in matrix["rows"]}
    assert by_email["jakub.novak@example.invalid"]["suggested_user_id"] == "jakub_novak"
    assert by_email["jakub.novak@example.invalid"]["plan_sheet"] == "Novak"
    assert by_email["klara.novak@example.invalid"]["user"] is None
    assert by_email["klara.novak@example.invalid"]["suggested_user_id"] == "klara_novak"
    assert by_email["klara.novak@example.invalid"]["plan_ambiguous"] is True
    assert by_email["klara.novak@example.invalid"]["plan_candidates"] == ["Novak", "Novak Druha"]

    # Web UI checks: brand identity + public /brand/logo + /enroll duplicate guard + /accounts dropdown
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/brand/logo") as r_logo:
            assert r_logo.status == 200
            assert r_logo.headers.get("Content-Type") == "image/png"
            assert r_logo.read() == logo_bytes

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/login") as r_log:
            log_html = r_log.read().decode("utf-8")
        assert "Chakra Petch" in log_html
        assert "#EE4037" in log_html
        assert "/brand/logo" in log_html

        with pytest.raises(urllib.error.HTTPError) as e_a:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/login",
                    data=urllib.parse.urlencode({"identifier": "admin@example.invalid", "password": "pw123"}).encode("utf-8"),
                    method="POST",
                )
            )
        admin_cookie = e_a.value.headers.get("Set-Cookie", "").split(";", 1)[0]

        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/accounts", headers={"Cookie": admin_cookie})) as r_acc:
            acc_html = r_acc.read().decode("utf-8")
        assert "Kolize příjmení" in acc_html
        assert "<option value='Novak Druha'>Novak Druha</option>" in acc_html

        # Attempting to enroll Klara onto Jakub's already-taken 'Novak' sheet must return 400
        with pytest.raises(urllib.error.HTTPError) as e_dup:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/enroll",
                    data=urllib.parse.urlencode(
                        {
                            "user_id": "klara_novak",
                            "display_name": "Klara",
                            "worksheet_name": "Novak",
                            "source": "home_assistant",
                        }
                    ).encode("utf-8"),
                    headers={"Cookie": admin_cookie},
                    method="POST",
                )
            )
        assert e_dup.value.code == 400
        assert "Novak" in e_dup.value.read().decode("utf-8")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_cross_domain_pairing_dark_logo_vpn_hide_and_1click_installers(tmp_path: Path) -> None:
    import base64
    import bcrypt

    from dochazka.accounts import build_accounts_matrix
    from dochazka.web_auth import AuthAccount, WebAuthStore
    from dochazka.wireguard import WireGuardProfile, WireGuardStore

    plan_path = tmp_path / "data" / "shared_ideal_week.xlsx"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_bytes(_make_synthetic_xlsx([("Svoboda", "visible", [(1, {"A": ("Pracovní doba", None)})])]))

    auth_path = tmp_path / "data" / "auth_users.json"
    auth_store = WebAuthStore(auth_path)
    pw_hash = bcrypt.hashpw(b"pw123", bcrypt.gensalt(rounds=4)).decode("ascii")
    auth_store.import_accounts(
        [
            AuthAccount(name="Admin", email="admin@org.example.invalid", password_hash=pw_hash, is_admin=True),
            AuthAccount(name="Petr", email="petr.svoboda@org-cz.example.invalid", password_hash=pw_hash, is_admin=False),
            AuthAccount(name="Eva", email="eva.svoboda@org-cz.example.invalid", password_hash=pw_hash, is_admin=False),
        ]
    )

    wg_path = tmp_path / "data" / "wireguard_profiles.json"
    wg_store = WireGuardStore(wg_path)
    wg_conf_petr = "[Interface]\nPrivateKey = SYNTHETIC_FAKE_KEY_PETR\nAddress = 198.51.100.11/24\n"
    wg_store.save_profiles(
        [
            WireGuardProfile(
                client_id="1",
                name="Petr",
                email="petr.svoboda@org-cz.example.invalid",
                address="198.51.100.11",
                enabled=True,
                tunnel_name="lab-vpn",
                conf_text=wg_conf_petr,
            ),
        ]
    )

    cert_dir = tmp_path / "cert_assets"
    cert_dir.mkdir(parents=True, exist_ok=True)
    light_bytes = b"\x89PNG\r\n\x1a\nlight"
    dark_bytes = b"\x89PNG\r\n\x1a\ndark-white"
    (cert_dir / "logo-light.png").write_bytes(light_bytes)
    (cert_dir / "logo-dark.png").write_bytes(dark_bytes)

    site_path = tmp_path / "data" / "site_config.json"
    site_path.write_text(
        json.dumps(
            {
                "portal_name": "Infranet",
                "org_name": "Lab",
                "local_wifi_name": "Demo-Work-WiFi",
                "local_wifi_password": "DemoWifiPassword123",
                "cert_crt_url": "http://cert.example.invalid/ca.crt",
                "brand_logo_filename": "logo-light.png",
                "brand_logo_dark_filename": "logo-dark.png",
                "vpn": {"enabled": True, "protocol": "WireGuard", "tunnel_name": "lab-vpn"},
            }
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "auth": {"tenant_id": "t", "client_id": "c"},
                "excel": {"sharepoint_url": "https://example.invalid/x.xlsx", "worksheet_name": "Test"},
                "team": {
                    "users_dir": str(tmp_path / "users"),
                    "login_required": True,
                    "auth_users_path": str(auth_path),
                    "shared_plan_path": str(plan_path),
                    "site_config_path": str(site_path),
                    "wireguard_profiles_path": str(wg_path),
                    "cert_assets_dir": str(cert_dir),
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    registry = UserRegistry(cfg.team.users_dir)

    # Profile uses .eu org domain while BookStack uses .cz domain — same local-part must pair cleanly
    registry.save_user(
        UserProfile(
            user_id="svoboda",
            display_name="Petr Svoboda",
            email="petr.svoboda@org-eu.example.invalid",
            worksheet_name="Svoboda",
        )
    )
    matrix = build_accounts_matrix(auth_store, wg_store, registry, cfg, shared_plan_path=plan_path)
    assert matrix["orphan_users"] == []
    by_email = {r["email"]: r for r in matrix["rows"]}
    assert by_email["petr.svoboda@org-cz.example.invalid"]["user"]["user_id"] == "svoboda"
    assert by_email["eva.svoboda@org-cz.example.invalid"]["user"] is None

    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect())
    try:
        # 1. Public dark logo route + <picture> in /login
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/brand/logo-dark") as r_dark:
            assert r_dark.status == 200
            assert r_dark.headers.get("Content-Type") == "image/png"
            assert r_dark.read() == dark_bytes

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/login") as r_log:
            log_html = r_log.read().decode("utf-8")
        assert "<picture>" in log_html
        assert "/brand/logo-dark" in log_html
        assert "prefers-color-scheme: dark" in log_html

        # 2. Unauthenticated installer downloads -> 401
        for path in ("/api/me/install-vpn.cmd", "/api/me/install-vpn.sh"):
            with pytest.raises(urllib.error.HTTPError) as e_unauth:
                opener.open(f"http://127.0.0.1:{port}{path}")
            assert e_unauth.value.code == 401

        # 3. Login as Petr
        with pytest.raises(urllib.error.HTTPError) as e_login:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/login",
                    data=urllib.parse.urlencode({"identifier": "petr.svoboda@org-cz.example.invalid", "password": "pw123"}).encode("utf-8"),
                    method="POST",
                )
            )
        petr_cookie = e_login.value.headers.get("Set-Cookie", "").split(";", 1)[0]

        # 4. LAN IP -> streamlined VPN activation card visible (no secret keys leaked in HTML!)
        with urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/",
                headers={"Cookie": petr_cookie, "X-Real-IP": "192.0.2.50"},
            )
        ) as r_lan:
            lan_html = r_lan.read().decode("utf-8")
        assert "id='vpn-activate'" in lan_html
        assert "/api/me/install-vpn.cmd" in lan_html
        assert "/api/me/install-vpn.sh" in lan_html
        assert "SYNTHETIC_FAKE_KEY_PETR" not in lan_html
        assert "DemoWifiPassword123" not in lan_html

        # 5. VPN IP -> VPN activation card AND VPN guide hidden, shows active badge
        with urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/",
                headers={"Cookie": petr_cookie, "X-Real-IP": "198.51.100.11"},
            )
        ) as r_vpn:
            vpn_html = r_vpn.read().decode("utf-8")
        assert "id='vpn-activate'" not in vpn_html
        assert "/api/me/install-vpn.cmd" not in vpn_html
        assert "VPN aktivní" in vpn_html

        # 6. Authenticated installers embed Petr's own WG config cleanly
        with urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/api/me/install-vpn.cmd", headers={"Cookie": petr_cookie})
        ) as r_cmd:
            cmd_bytes = r_cmd.read()
        assert b"\r\n" in cmd_bytes
        cmd_text = cmd_bytes.decode("ascii")
        assert "-EncodedCommand " in cmd_text
        enc_b64 = cmd_text.split("-EncodedCommand ", 1)[1].split("'", 1)[0].split("\r\n", 1)[0].strip()
        ps_decoded = base64.b64decode(enc_b64).decode("utf-16le")
        assert "WireGuardTunnel" in ps_decoded
        assert "Infranet-VPN-AutoToggle" in ps_decoded
        assert "[IO.File]::Delete" in ps_decoded
        assert "Remove-Item" not in ps_decoded
        assert base64.b64encode(wg_conf_petr.encode("utf-8")).decode("ascii") in ps_decoded

        with urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/api/me/install-vpn.sh", headers={"Cookie": petr_cookie})
        ) as r_sh:
            sh_bytes = r_sh.read()
        assert b"\r\n" not in sh_bytes
        sh_text = sh_bytes.decode("utf-8")
        assert "/etc/NetworkManager/dispatcher.d/99-${TUNNEL}-auto" in sh_text
        assert base64.b64encode(wg_conf_petr.encode("utf-8")).decode("ascii") in sh_text
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_simple_1click_parts_outlook_physical_only_and_no_raw_logs(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "auth": {"tenant_id": "t", "client_id": "c"},
                "hours": {"bonus_hours": 3, "max_hours_per_day": 12, "rounding_step": 0.5},
                "excel": {"sharepoint_url": "https://example.invalid/x.xlsx", "worksheet_name": "Test", "hours_col": "C", "note_col": "J"},
                "team": {"users_dir": str(tmp_path / "users"), "enroll_code": "kod-1click"},
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    registry = UserRegistry(cfg.team.users_dir)
    profile = registry.save_user(UserProfile(user_id="oneclick", display_name="One Click", worksheet_name="Test", source="home_assistant"))
    user_cfg = build_user_config(cfg, profile, registry)
    store = AttendanceStore(registry.user_log_path("oneclick"))

    mock_client = MagicMock()
    mock_client.resolve_sharepoint_file.return_value = {"drive_id": "d1", "item_id": "i1"}
    mock_client.get_worksheet_used_range.return_value = {
        "row_index": 0,
        "column_index": 0,
        "values": [["Datum", "", "Hodiny"], ["2026-09-25", "", ""]],
    }
    mock_client.update_attendance_row.return_value = [{"address": "Test!C2", "value": 5, "dry_run": False}]
    mock_client.sync_physical_calendar_sessions.return_value = [{"action": "created", "id": "ev-phys"}]

    # 1. Pure WFH + commute day (0 h on-site): Outlook MUST NOT be called!
    res_wfh = log_manual_work_entry(
        cfg=user_cfg,
        store=store,
        target_date=date(2026, 9, 25),
        start_time="08:00",
        hours=0.0,
        bonus_items_override=[
            {"label": "Práce z domova", "hours": 4.0},
            {"label": "Dojíždění", "hours": 1.0},
        ],
        client=mock_client,
    )
    assert res_wfh["physical_hours"] == 0.0
    assert res_wfh["calendar_status"] == "skipped_non_physical"
    assert res_wfh["excel_hours"] == 5
    assert "Outlook beze změny" in res_wfh["summary_text"]
    assert "Výkaz 5 h" in res_wfh["summary_text"]
    mock_client.sync_physical_calendar_sessions.assert_not_called()
    assert mock_client.update_attendance_row.call_count == 1
    assert "Práce z domova 4 h" in mock_client.update_attendance_row.call_args.kwargs["note_text"]
    assert "Dojíždění 1 h" in mock_client.update_attendance_row.call_args.kwargs["note_text"]

    # 2. Mixed day (6 h on-site + 2 h WFH + 1 h commute): Outlook gets ONLY 6 h physical, Excel gets 9 h
    mock_client.reset_mock()
    res_mix = log_manual_work_entry(
        cfg=user_cfg,
        store=store,
        target_date=date(2026, 9, 25),
        start_time="08:00",
        end_time="14:00",
        bonus_items_override=[
            {"label": "Práce z domova", "hours": 2.0},
            {"label": "Dojíždění", "hours": 1.0},
        ],
        client=mock_client,
    )
    assert res_mix["physical_hours"] == 6.0
    assert res_mix["calendar_status"] == "updated"
    assert res_mix["excel_hours"] == 9
    assert "Outlook 08:00–14:00 (6 h)" in res_mix["summary_text"]
    assert "Výkaz 9 h" in res_mix["summary_text"]
    mock_client.sync_physical_calendar_sessions.assert_called_once()
    sent_sessions = mock_client.sync_physical_calendar_sessions.call_args.kwargs["sessions"]
    assert len(sent_sessions) == 1
    assert sent_sessions[0][0].strftime("%H:%M") == "08:00"
    assert sent_sessions[0][1].strftime("%H:%M") == "14:00"

    # 3. Live HTTP dashboard + API part fields
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r_dash:
            dash_html = r_dash.read().decode("utf-8")
        assert "id='ql-wfh'" in dash_html
        assert "id='ql-commute'" in dash_html
        assert "id='ql-ooo'" in dash_html
        assert "id='ql-preview'" in dash_html
        assert "id='ql-dry-btn'" not in dash_html
        assert "<pre id='ql-out'" not in dash_html
        assert "JSON.stringify(d,null,2)" not in dash_html

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/users/oneclick/log-hours",
            data=json.dumps(
                {
                    "date": "2026-09-29",
                    "hours": 0,
                    "wfh_hours": 3.5,
                    "commute_hours": 0.5,
                    "ooo_hours": 1.0,
                    "dry_run": True,
                }
            ).encode("utf-8"),
            headers={"Authorization": "Bearer kod-1click", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        assert d["calendar_status"] == "skipped_non_physical"
        assert d["excel_hours"] == 5
        assert "Výkaz 5 h" in d["summary_text"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_wireguard_status_hides_vpn_activate_and_updates_accounts(tmp_path: Path) -> None:
    import time as _time
    import bcrypt
    from dochazka.bundle import save_site_config_file
    from dochazka.web_auth import AuthAccount
    from dochazka.wireguard import WireGuardProfile, WireGuardStatusStore, WireGuardStore

    now_ts = int(_time.time())
    status_path = tmp_path / "wireguard_status.json"
    status_path.write_text(
        json.dumps(
            {
                "updated_at": "2026-12-21T08:00:00+00:00",
                "active_window_seconds": 180,
                "peers": {
                    "198.51.100.10": {
                        "latest_handshake": now_ts - 30,
                        "transfer_rx": 12000,
                        "transfer_tx": 8000,
                        "has_connected": True,
                        "connected_now": True,
                        "last_seen_at": "2026-12-21T07:59:30+00:00",
                    },
                    "198.51.100.11": {
                        "latest_handshake": now_ts - 7200,
                        "transfer_rx": 5000,
                        "transfer_tx": 2000,
                        "has_connected": True,
                        "connected_now": False,
                        "last_seen_at": "2026-12-21T06:00:00+00:00",
                    },
                    "198.51.100.12": {
                        "latest_handshake": 0,
                        "transfer_rx": 0,
                        "transfer_tx": 0,
                        "has_connected": False,
                        "connected_now": False,
                        "last_seen_at": "",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # 1. Unit tests for WireGuardStatusStore
    st_store = WireGuardStatusStore(status_path)
    assert st_store.is_available() is True
    p_now = st_store.get_for_address("198.51.100.10/32", now_ts=now_ts)
    assert p_now is not None and p_now.connected_now is True and p_now.has_connected is True
    p_prev = st_store.get_for_address("198.51.100.11", now_ts=now_ts)
    assert p_prev is not None and p_prev.connected_now is False and p_prev.has_connected is True
    p_wait = st_store.get_for_address("198.51.100.12", now_ts=now_ts)
    assert p_wait is not None and p_wait.connected_now is False and p_wait.has_connected is False

    # 2. Integration tests against /, /cert, and /accounts
    auth_path = tmp_path / "auth_users.json"
    wg_path = tmp_path / "wireguard_profiles.json"
    site_path = tmp_path / "site_config.json"
    pw_hash = bcrypt.hashpw(b"test-pw", bcrypt.gensalt()).decode("utf-8")

    auth_store = WebAuthStore(auth_path)
    auth_store.import_accounts(
        [
            AuthAccount(name="Active User", email="active@example.invalid", password_hash=pw_hash, is_admin=True),
            AuthAccount(name="Prev User", email="prev@example.invalid", password_hash=pw_hash, is_admin=False),
            AuthAccount(name="Wait User", email="wait@example.invalid", password_hash=pw_hash, is_admin=False),
        ]
    )

    wg_store = WireGuardStore(wg_path)
    wg_store.save_profiles(
        [
            WireGuardProfile(client_id="c1", name="Active", email="active@example.invalid", address="198.51.100.10", enabled=True, conf_text="[Interface]\nPrivateKey = fake1\n"),
            WireGuardProfile(client_id="c2", name="Prev", email="prev@example.invalid", address="198.51.100.11", enabled=True, conf_text="[Interface]\nPrivateKey = fake2\n"),
            WireGuardProfile(client_id="c3", name="Wait", email="wait@example.invalid", address="198.51.100.12", enabled=True, conf_text="[Interface]\nPrivateKey = fake3\n"),
        ]
    )
    save_site_config_file(
        {"org_name": "Example Org", "vpn": {"enabled": True, "protocol": "WireGuard", "subnet_cidr": "198.51.100.0/24"}},
        site_path,
    )

    base_cfg = load_config(ROOT / "server" / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(
            base_cfg.team,
            users_dir=tmp_path / "users",
            enroll_code="tok-wg-st",
            login_required=True,
            session_secret="sec-wg-st",
            auth_users_path=auth_path,
            site_config_path=site_path,
            wireguard_profiles_path=wg_path,
            wireguard_status_path=status_path,
        ),
    )

    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
            return None

    opener = urllib.request.build_opener(_NoRedirect)

    def _login(email: str) -> str:
        form = urllib.parse.urlencode({"identifier": email, "password": "test-pw"}).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as exc:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/login", data=form, method="POST"))
        assert exc.value.code == 303
        return exc.value.headers.get("Set-Cookie", "").split(";", 1)[0]

    def _get(path: str, cookie: str) -> str:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            headers={"Cookie": cookie, "X-Real-IP": "192.0.2.50"},
        )
        with opener.open(req) as resp:
            assert resp.status == 200
            return resp.read().decode("utf-8")

    try:
        # Active WG handshake from LAN IP -> card hidden, "VPN aktivní" shown
        c_active = _login("active@example.invalid")
        html_active = _get("/", c_active)
        assert "id='vpn-activate'" not in html_active
        assert "VPN aktivní" in html_active

        # Older WG handshake (has_connected=True) from LAN IP -> card hidden, "VPN nastavená" shown
        c_prev = _login("prev@example.invalid")
        html_prev = _get("/", c_prev)
        assert "id='vpn-activate'" not in html_prev
        assert "VPN nastavená" in html_prev

        # Never connected (handshake=0, rx=0, tx=0) from LAN IP -> card SHOWN, no duplicate generic VPN card
        c_wait = _login("wait@example.invalid")
        html_wait = _get("/", c_wait)
        assert "id='vpn-activate'" in html_wait
        assert "Podrobný návod VPN ve Wiki" not in html_wait
        assert "Jak získat přístup" not in html_wait

        # /cert merges personal 1-click VPN + connection info into a single collapsed card (no duplicate, no cert link button)
        html_cert = _get("/cert", c_active)
        assert "id='cert-my-vpn'" in html_cert
        assert "/api/me/install-vpn.cmd" in html_cert
        assert "Připojení z domova přes VPN (WireGuard) &amp; lokální certifikát" not in html_cert
        assert "Nainstalovat lokální HTTPS certifikát" not in html_cert

        # /accounts displays live WireGuard statuses
        html_acc = _get("/accounts", c_active)
        assert "aktivních 2 / 3" in html_acc
        assert ">Aktivní<" in html_acc
        assert ">Nastaveno<" in html_acc
        assert ">Čeká na aktivaci<" in html_acc
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_hidden_admin_and_hpp_dpp_split(tmp_path: Path) -> None:
    import bcrypt
    from dochazka.accounts import AccountMetaStore, build_accounts_matrix
    from dochazka.web_auth import AuthAccount
    from dochazka.wireguard import WireGuardProfile, WireGuardStore

    auth_path = tmp_path / "auth_users.json"
    wg_path = tmp_path / "wireguard_profiles.json"
    meta_path = tmp_path / "account_meta.json"
    plan_path = tmp_path / "shared_ideal_week.xlsx"
    users_dir = tmp_path / "users"

    # Build a synthetic shared plan xlsx with only the HPP employee tab ("Novak")
    plan_path.write_bytes(
        _make_synthetic_xlsx(
            [("Novak", "visible", [(1, {"B": ("s", "Pondělí")}), (2, {"B": ("n", "8")})])]
        )
    )

    pw_hash = bcrypt.hashpw(b"test-pw", bcrypt.gensalt(rounds=4)).decode("utf-8")
    auth_store = WebAuthStore(auth_path)
    auth_store.import_accounts(
        [
            AuthAccount(name="Admin", email="admin@admin.com", password_hash=pw_hash, is_admin=True),
            AuthAccount(name="Jan Novak", email="jan.novak@example.invalid", password_hash=pw_hash, is_admin=True),
            AuthAccount(name="Eva Externi", email="eva.externi@example.invalid", password_hash=pw_hash, is_admin=False),
        ]
    )

    wg_store = WireGuardStore(wg_path)
    wg_store.save_profiles(
        [
            WireGuardProfile(client_id="w1", name="Jan Novak", email="jan.novak@example.invalid", address="198.51.100.20", enabled=True, conf_text="[Interface]\nPrivateKey = k1\n"),
            WireGuardProfile(client_id="w2", name="Eva Externi", email="eva.externi@example.invalid", address="198.51.100.21", enabled=True, conf_text="[Interface]\nPrivateKey = k2\n"),
        ]
    )

    registry = UserRegistry(users_dir)
    registry.save_user(
        UserProfile(
            user_id="jan_novak",
            display_name="Jan Novak",
            email="jan.novak@example.invalid",
            worksheet_name="Novak",
            employment_type="hpp",
        )
    )
    registry.save_user(
        UserProfile(
            user_id="eva_dpp",
            display_name="Eva Externi",
            email="eva.externi@example.invalid",
            worksheet_name="",
            employment_type="dpp",
            calendar_enabled=False,
        )
    )

    base_cfg = load_config(ROOT / "server" / "config.example.json")
    cfg = replace(
        base_cfg,
        team=replace(
            base_cfg.team,
            users_dir=users_dir,
            auth_users_path=auth_path,
            wireguard_profiles_path=wg_path,
            shared_plan_path=plan_path,
            account_meta_path=meta_path,
            hidden_account_emails=["admin@admin.com"],
            login_required=True,
            session_secret="sec-hpp-dpp",
        ),
    )

    meta_store = AccountMetaStore(meta_path)
    matrix = build_accounts_matrix(
        auth_store,
        wg_store,
        registry,
        cfg,
        shared_plan_path=plan_path,
        account_meta_store=meta_store,
    )
    assert matrix["summary"]["hidden_accounts"] == 1
    assert matrix["summary"]["bookstack_total"] == 2
    assert matrix["summary"]["hpp_total"] == 1
    assert matrix["summary"]["dpp_total"] == 1
    assert all(r["email"] != "admin@admin.com" for r in matrix["rows"])

    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        # 1. Hidden admin@admin.com can STILL sign in and view /accounts
        form = urllib.parse.urlencode({"identifier": "admin@admin.com", "password": "test-pw"}).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_login:
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/login", data=form, method="POST"))
        assert e_login.value.code == 303
        admin_cookie = e_login.value.headers.get("Set-Cookie", "").split(";", 1)[0]

        with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/accounts", headers={"Cookie": admin_cookie})) as r_acc:
            acc_html = r_acc.read().decode("utf-8")
        assert "admin@admin.com" not in acc_html
        assert "id='accounts-hpp'" in acc_html
        assert "id='accounts-dpp'" in acc_html
        hpp_part = acc_html.split("id='accounts-hpp'", 1)[1].split("id='accounts-dpp'", 1)[0]
        dpp_part = acc_html.split("id='accounts-dpp'", 1)[1]
        assert "jan.novak@example.invalid" in hpp_part
        assert "eva.externi@example.invalid" in dpp_part
        assert "DPP · mimo HPP výkaz" in dpp_part
        assert "Chybí" not in dpp_part.split("</table>", 1)[0]

        # 2. Dashboard separates DPP into #dpp-team and excludes DPP from #quick-log and shortfall JS
        with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Cookie": admin_cookie})) as r_dash:
            dash_html = r_dash.read().decode("utf-8")
        assert "id='dpp-team'" in dash_html
        assert 'const USERS=["jan_novak"];' in dash_html
        assert "option value='eva_dpp'" not in dash_html

        # 3. DPP shortfall API always reports has_shortfall=False
        with opener.open(
            urllib.request.Request(f"http://127.0.0.1:{port}/api/users/eva_dpp/shortfall", headers={"Cookie": admin_cookie})
        ) as r_sh:
            sh = json.loads(r_sh.read().decode("utf-8"))
        assert sh["employment_type"] == "dpp"
        assert sh["has_shortfall"] is False

        # 4. DPP profile page hides HPP cards (#topup, #log-hours)
        with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/enroll/eva_dpp", headers={"Cookie": admin_cookie})) as r_prof:
            prof_html = r_prof.read().decode("utf-8")
        assert "id='dpp-profile-info'" in prof_html
        assert "id='topup'" not in prof_html
        assert "id='log-hours'" not in prof_html

        # 5. Admin toggles Eva DPP -> HPP and back HPP -> DPP (persists across BookStack re-import)
        toggle_to_hpp = urllib.parse.urlencode({"email": "eva.externi@example.invalid", "employment_type": "hpp"}).encode("utf-8")
        with pytest.raises(urllib.error.HTTPError) as e_sw1:
            opener.open(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/admin/accounts/employment",
                    data=toggle_to_hpp,
                    headers={"Cookie": admin_cookie},
                    method="POST",
                )
            )
        assert e_sw1.value.code == 303
        assert meta_store.get_employment_type("eva.externi@example.invalid") == "hpp"
        assert registry.get_user("eva_dpp").employment_type == "hpp"

        # Re-importing BookStack accounts must NOT wipe the manual override
        auth_store.import_accounts(
            [AuthAccount(name="Eva Externi", email="eva.externi@example.invalid", password_hash=pw_hash, is_admin=False)]
        )
        m2 = build_accounts_matrix(
            auth_store, wg_store, registry, cfg, shared_plan_path=plan_path, account_meta_store=meta_store
        )
        assert m2["summary"]["hpp_total"] == 2
        assert m2["summary"]["dpp_total"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
