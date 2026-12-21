from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .bundle import apply_setup_bundle, enroll_users_from_payload
from .config import (
    VALID_SOURCES,
    AppConfig,
    format_bonus_detail,
    load_config,
    normalize_bonus_items,
    resolve_bonus_hours,
)
from .daemon import run_daemon
from .graph_client import (
    GraphApiError,
    GraphAuth,
    GraphClient,
    col_letter_to_index,
    find_date_row,
    index_to_col_letter,
)
from .holidays_cz import holiday_name as cz_holiday_name
from .holidays_cz import is_working_day as is_cz_working_day
from .holidays_cz import next_working_day as cz_next_working_day
from .home_assistant import HomeAssistantClient, HomeAssistantError
from .ideal_week import (
    list_workbook_sheets,
    parse_ideal_week_xlsx,
    sync_users_from_shared_plan,
    validate_ideal_week,
)
from .web_auth import WebAuthStore, parse_bookstack_tsv
from .mqtt_client import MqttPresenceListener
from .presence import (
    LanPresencePoller,
    discover_lan_devices,
    dispatch_nfc_scan,
    merge_presence_intervals,
    parse_mac_list,
    parse_tag_list,
)
from .reconcile import (
    apply_monthly_topup,
    backfill_calendar_from_excel,
    compute_monthly_shortfall,
    dedupe_calendar_events,
    extract_timesheet_rows,
    parse_month_bounds,
    parse_year_bounds,
)
from .tracker import (
    AttendanceStore,
    DailyExcelAllocation,
    allocate_excel_day,
    compute_event_window,
    get_first_seen,
    get_session_tuples,
    total_connected_minutes,
)
from .users import UserProfile, UserRegistry, build_user_config, validate_user_id
from .web import create_server
from .wifi import (
    find_matching_ssid,
    get_connected_ssids,
    read_wlan_eventlog_intervals,
)


def _default_config_path() -> Path:
    here = Path(__file__).resolve()
    primary = here.parents[2] / "config.json"  # server/config.json or /app/config.json
    if primary.is_file() or len(here.parents) < 4:
        return primary
    repo_root_cfg = here.parents[3] / "config.json"  # repo root fallback
    return repo_root_cfg if repo_root_cfg.is_file() else primary


def _parse_date(raw: str | None) -> date:
    if not raw:
        return date.today()
    return date.fromisoformat(raw.strip())


def _describe_day_type(target_date: date) -> str:
    h_name = cz_holiday_name(target_date)
    if h_name:
        return f"státní svátek ({h_name})"
    if target_date.weekday() >= 5:
        return "víkend"
    return "pracovní den"


def _format_minutes_hm(minutes: float) -> str:
    total = max(0, int(round(minutes)))
    h, m = divmod(total, 60)
    return f"{h} h {m:02d} min"


def _resolve_target_config(cfg: AppConfig, user_id: str | None) -> tuple[AppConfig, UserProfile | None]:
    if not user_id:
        return cfg, None
    registry = UserRegistry(cfg.team.users_dir)
    profile = registry.get_user(user_id)
    if profile is None:
        raise FileNotFoundError(f"Uživatel '{user_id}' nebyl nalezen v {cfg.team.users_dir}.")
    return build_user_config(cfg, profile, registry), profile


def _resolve_day_attendance(
    cfg: AppConfig,
    store: AttendanceStore,
    target_date: date,
    source_override: str | None = None,
    profile: UserProfile | None = None,
) -> tuple[str, dict[str, Any]]:
    source = (source_override or cfg.source).strip().lower()
    active_states = profile.ha_active_states if profile is not None else cfg.presence.ha_active_states

    if source == "home_assistant":
        ha_client = HomeAssistantClient(cfg.home_assistant)
        intervals = ha_client.get_matching_intervals(
            target_date=target_date,
            targets=cfg.wifi.ssids,
            match_mode=cfg.wifi.match_mode,
            timezone_name=cfg.scheduler.timezone,
            mode="wifi",
        )
        record = store.set_sessions(target_date, intervals)
        return source, record

    if source == "ha_tracker":
        ha_client = HomeAssistantClient(cfg.home_assistant)
        intervals = ha_client.get_matching_intervals(
            target_date=target_date,
            targets=active_states,
            match_mode="exact",
            timezone_name=cfg.scheduler.timezone,
            mode="tracker",
        )
        record = store.set_sessions(target_date, intervals)
        return source, record

    if source == "multi":
        record = store.get_day(target_date)
        combined = list(get_session_tuples(record))
        if cfg.home_assistant.token and cfg.home_assistant.entity_id:
            try:
                ha_client = HomeAssistantClient(cfg.home_assistant)
                eid_low = cfg.home_assistant.entity_id.lower()
                ha_mode = "wifi" if (eid_low.startswith("sensor.") and ("wifi" in eid_low or "ssid" in eid_low)) else "tracker"
                ha_targets = cfg.wifi.ssids if ha_mode == "wifi" else active_states
                ha_intervals = ha_client.get_matching_intervals(
                    target_date=target_date,
                    targets=ha_targets,
                    match_mode=cfg.wifi.match_mode if ha_mode == "wifi" else "exact",
                    timezone_name=cfg.scheduler.timezone,
                    mode=ha_mode,
                )
                combined.extend(ha_intervals)
            except HomeAssistantError as exc:
                print(f"VAROVÁNÍ (multi/HA): {exc}", file=sys.stderr)
        merged = merge_presence_intervals(combined, max_dropout_minutes=cfg.home_assistant.max_dropout_minutes)
        if merged:
            record = store.merge_intervals(target_date, merged)
        return "multi", record

    if source in ("webhook", "lan_mac", "nfc", "mqtt"):
        return source, store.get_day(target_date)

    return "windows_wifi", store.get_day(target_date)


def _parse_bonus_item_specs(raw_specs: list[str] | None) -> list[dict[str, Any]]:
    if not raw_specs:
        return []
    parsed: list[dict[str, Any]] = []
    for spec in raw_specs:
        if "=" not in spec:
            raise ValueError(f"Neplatný formát --bonus-item '{spec}'. Použijte 'Název=hodiny' (např. 'Dojíždění=1').")
        label, hours_raw = spec.rsplit("=", 1)
        parsed.append({"label": label.strip(), "hours": float(hours_raw.strip())})
    return normalize_bonus_items(parsed)


def _build_excel_note(cfg: AppConfig, allocation: DailyExcelAllocation) -> str:
    parts: list[str] = []
    if allocation.physical_minutes >= cfg.hours.min_wifi_minutes:
        phys_h = allocation.physical_minutes / 60.0
        effective_bonus = (
            cfg.hours.bonus_hours
            if (allocation.is_working_day or cfg.hours.bonus_on_non_working_days)
            else 0.0
        )
        if effective_bonus > 0:
            parts.append(f"Práce {phys_h:.1f} h {format_bonus_detail(effective_bonus, cfg.hours.bonus_items)}")
        else:
            parts.append(f"Práce {phys_h:.1f} h")
    if allocation.carryover_in > 0:
        parts.append(f"přenos +{allocation.carryover_in:g} h")
    if allocation.carryover_out > 0:
        next_day = cz_next_working_day(allocation.target_date)
        parts.append(f"zbytek {allocation.carryover_out:g} h → {next_day.isoformat()}")
    return ", ".join(parts)


def _print_day_status(
    cfg: AppConfig,
    target_date: date,
    record: dict[str, Any],
    source: str,
    carryover_in: float,
    label: str = "",
) -> None:
    connected_min = total_connected_minutes(record, poll_interval_minutes=cfg.wifi.poll_interval_minutes)
    sessions = get_session_tuples(record)
    allocation = allocate_excel_day(
        target_date=target_date,
        connected_minutes=connected_min,
        carryover_in=carryover_in,
        bonus_hours=cfg.hours.bonus_hours,
        max_hours_per_day=cfg.hours.max_hours_per_day,
        min_wifi_minutes=cfg.hours.min_wifi_minutes,
        rounding_mode=cfg.hours.rounding_mode,
        skip_weekends_and_holidays=cfg.hours.skip_weekends_and_holidays,
        bonus_on_non_working_days=cfg.hours.bonus_on_non_working_days,
        rounding_step=cfg.hours.rounding_step,
    )

    if label:
        print(f"=== {label} ===")
    print(f"Zdroj dat:         {source}")
    print(f"Datum:             {target_date.isoformat()} ({_describe_day_type(target_date)})")
    print(
        f"Outlook (fyzicky): {_format_minutes_hm(connected_min)} ({connected_min:.1f} min), "
        f"relací: {len(sessions)}"
    )
    if sessions:
        for start_dt, end_dt, ssid in sessions:
            dur = (end_dt - start_dt).total_seconds() / 60.0
            print(f"  - {start_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M')} ({_format_minutes_hm(dur)}, SSID: {ssid})")

    bonus_label = format_bonus_detail(cfg.hours.bonus_hours, cfg.hours.bonus_items)
    print(
        f"Excel (výkaz):     list '{cfg.excel.worksheet_name}' | přenos z minula: {allocation.carryover_in:g} h | "
        f"vyděláno dnes ({bonus_label}): {allocation.earned_hours:g} h | "
        f"zápis do Excelu: {allocation.excel_hours:g} h (max {cfg.hours.max_hours_per_day} h)"
    )
    if allocation.carryover_out > 0:
        next_day = cz_next_working_day(target_date)
        print(f"Přenos dál:        {allocation.carryover_out:g} h → {next_day.isoformat()} ({_describe_day_type(next_day)})")
    else:
        print("Přenos dál:        0 h")

    last_sync = record.get("last_sync")
    if isinstance(last_sync, dict):
        print(
            f"Poslední sync:     {last_sync.get('synced_at')} | "
            f"Excel {last_sync.get('hours')} h | řádek Excel: {last_sync.get('excel_row')}"
        )


def cmd_login(cfg: AppConfig, args: argparse.Namespace) -> int:
    target_cfg, profile = _resolve_target_config(cfg, args.user)
    auth = GraphAuth(target_cfg.auth)
    claims = auth.login(use_device_code=args.device_code)
    token = auth.acquire_token(interactive_ok=False)
    client = GraphClient(token)
    me = client.get_me()
    upn = me.get("userPrincipalName") or claims.get("preferred_username") or ""
    name = me.get("displayName") or claims.get("name") or ""

    if profile is not None:
        registry = UserRegistry(cfg.team.users_dir)
        if name:
            profile.display_name = str(name)
        if upn:
            profile.email = str(upn)
        registry.save_user(profile)

    print(f"Přihlášení úspěšné: {name} ({upn})")
    print(f"Token cache uložena do: {target_cfg.auth.token_cache_path}")
    return 0


def cmd_enroll(cfg: AppConfig, args: argparse.Namespace) -> int:
    registry = UserRegistry(cfg.team.users_dir)
    user_id = validate_user_id(args.user_id)
    existing = registry.get_user(user_id)
    ideal_week_obj = existing.ideal_week if existing else None
    if args.ideal_week:
        iw_path = Path(args.ideal_week)
        if not iw_path.is_file():
            raise FileNotFoundError(f"Soubor s ideálním týdnem neexistuje: {iw_path}")
        if iw_path.suffix.lower() == ".xlsx":
            iw_sheet = args.ideal_week_sheet or args.worksheet
            ideal_week_obj = parse_ideal_week_xlsx(iw_path, iw_sheet)
        else:
            parsed_iw = json.loads(iw_path.read_text(encoding="utf-8"))
            if not isinstance(parsed_iw, dict):
                raise ValueError("Soubor JSON pro ideální týden musí obsahovat objekt.")
            ideal_week_obj = parsed_iw
        for warn in validate_ideal_week(ideal_week_obj):
            print(f"VAROVÁNÍ (ideální týden): {warn}")

    ssids = [s.strip() for s in (args.ssids or ",".join(cfg.wifi.ssids)).split(",") if s.strip()] or ["work-wifi"]
    macs = parse_mac_list(args.macs) if args.macs else (existing.mac_addresses if existing else [])
    nfc_tags = parse_tag_list(args.nfc_tags) if args.nfc_tags else (existing.nfc_tags if existing else [])
    ha_states = (
        [s.strip() for s in args.ha_states.split(",") if s.strip()]
        if args.ha_states
        else (existing.ha_active_states if existing else list(cfg.presence.ha_active_states))
    )
    auth_mode = getattr(args, "auth_mode", "own") or "own"
    cli_bonus_items = _parse_bonus_item_specs(getattr(args, "bonus_item", None))
    if cli_bonus_items:
        bonus_items = cli_bonus_items
        bonus_hours = resolve_bonus_hours(args.bonus_hours, bonus_items)
    elif args.bonus_hours is not None:
        bonus_items = []
        bonus_hours = resolve_bonus_hours(args.bonus_hours, [])
    else:
        bonus_items = list(existing.bonus_items) if existing else list(cfg.hours.bonus_items)
        bonus_hours = resolve_bonus_hours(existing.bonus_hours if existing else cfg.hours.bonus_hours, bonus_items)
    non_work_arg = getattr(args, "bonus_on_non_working_days", None)
    if non_work_arg is not None:
        bonus_on_non_working = non_work_arg == "true"
    else:
        bonus_on_non_working = existing.bonus_on_non_working_days if existing else cfg.hours.bonus_on_non_working_days
    profile = UserProfile(
        user_id=user_id,
        display_name=args.name or (existing.display_name if existing else ""),
        email=existing.email if existing else "",
        enabled=True,
        source=args.source,
        ha_entity_id=args.ha_entity or (existing.ha_entity_id if existing else ""),
        webhook_token=existing.webhook_token if existing else "",
        worksheet_name=args.worksheet,
        wifi_ssids=ssids,
        bonus_hours=bonus_hours,
        bonus_items=bonus_items,
        max_hours_per_day=cfg.hours.max_hours_per_day if args.max_hours is None else int(args.max_hours),
        skip_weekends_and_holidays=cfg.hours.skip_weekends_and_holidays,
        bonus_on_non_working_days=bonus_on_non_working,
        calendar_enabled=False if auth_mode == "shared" else cfg.calendar.enabled,
        calendar_subject=cfg.calendar.subject,
        ideal_week=ideal_week_obj,
        mac_addresses=macs,
        nfc_tags=nfc_tags,
        ha_active_states=ha_states,
        auth_mode=auth_mode,
    )
    saved = registry.save_user(profile)
    print(f"Uživatel zaregistrován: {saved.user_id} (list Excel: '{saved.worksheet_name}', zdroj: {saved.source}, auth: {saved.auth_mode})")
    if saved.source == "webhook":
        print(f"Webhook token: {saved.webhook_token}")

    if auth_mode == "own" and not args.no_login:
        user_cfg = build_user_config(cfg, saved, registry)
        auth = GraphAuth(user_cfg.auth)
        claims = auth.login(use_device_code=args.device_code)
        token = auth.acquire_token(interactive_ok=False)
        me = GraphClient(token).get_me()
        saved.display_name = str(me.get("displayName") or claims.get("name") or saved.display_name)
        saved.email = str(me.get("userPrincipalName") or claims.get("preferred_username") or saved.email)
        registry.save_user(saved)
        print(f"Microsoft 365 propojen: {saved.display_name} ({saved.email})")
    return 0


def cmd_users(cfg: AppConfig, args: argparse.Namespace) -> int:
    registry = UserRegistry(cfg.team.users_dir)
    action = args.users_action

    if action == "list":
        users = registry.list_users()
        if not users:
            print("Zatím nejsou zaregistrováni žádní členové týmu.")
            return 0
        for u in users:
            ms_ok = "MS365:OK" if registry.has_token_cache(u.user_id) else "MS365:CHYBI"
            status = "aktivní" if u.enabled else "vypnuto"
            print(
                f"  - {u.user_id:<18} | {u.display_name or '-':<20} | list: {u.worksheet_name:<12} | "
                f"zdroj: {u.source:<14} | bonus={format_bonus_detail(u.bonus_hours, u.bonus_items)} | "
                f"max={u.max_hours_per_day}h | {status:<7} | {ms_ok}"
            )
        return 0

    if action == "set-hours":
        u = registry.get_user(args.user_id)
        if u is None:
            raise FileNotFoundError(f"Uživatel '{args.user_id}' neexistuje.")
        if args.clear_bonus_items:
            u.bonus_items = []
        cli_items = _parse_bonus_item_specs(args.bonus_item)
        if cli_items:
            u.bonus_items = cli_items
            u.bonus_hours = resolve_bonus_hours(args.bonus_hours, u.bonus_items)
        elif args.bonus_hours is not None:
            if not args.clear_bonus_items and u.bonus_items:
                u.bonus_items = []
            if args.bonus_hours < 0 or args.bonus_hours > 12:
                raise ValueError("--bonus-hours musí být v rozsahu 0 až 12 h.")
            u.bonus_hours = round(float(args.bonus_hours), 2)
        elif args.clear_bonus_items:
            u.bonus_hours = 0.0
        if args.max_hours is not None:
            if args.max_hours < 1 or args.max_hours > 24:
                raise ValueError("--max-hours musí být v rozsahu 1 až 24 h.")
            u.max_hours_per_day = int(args.max_hours)
        if args.bonus_on_non_working_days is not None:
            u.bonus_on_non_working_days = args.bonus_on_non_working_days == "true"
        if args.skip_weekends_and_holidays is not None:
            u.skip_weekends_and_holidays = args.skip_weekends_and_holidays == "true"
        saved = registry.save_user(u)
        print(
            f"Nastavení hodin uloženo pro '{saved.user_id}': "
            f"bonus={format_bonus_detail(saved.bonus_hours, saved.bonus_items)}, "
            f"max={saved.max_hours_per_day} h/den, "
            f"bonus_vikendy_svatky={saved.bonus_on_non_working_days}, "
            f"presouvat_vikendy_svatky={saved.skip_weekends_and_holidays}"
        )
        return 0

    if action == "enable":
        u = registry.set_enabled(args.user_id, True)
        print(f"Uživatel '{u.user_id}' aktivován.")
        return 0

    if action == "disable":
        u = registry.set_enabled(args.user_id, False)
        print(f"Uživatel '{u.user_id}' deaktivován.")
        return 0

    if action == "remove":
        if registry.delete_user(args.user_id):
            print(f"Uživatel '{args.user_id}' odstraněn.")
            return 0
        raise FileNotFoundError(f"Uživatel '{args.user_id}' neexistuje.")

    raise ValueError(f"Neznámá akce pro 'users': {action}")


def cmd_ha_discover(cfg: AppConfig, args: argparse.Namespace) -> int:
    ha_client = HomeAssistantClient(cfg.home_assistant)
    entities = ha_client.discover_wifi_entities()
    if not entities:
        print(
            "V Home Assistantu nebyly nalezeny žádné senzory Wi-Fi (ani person/device_tracker). "
            "Zkontrolujte, že v mobilní aplikaci Home Assistant máte zapnutý senzor 'Wi-Fi connection'."
        )
        return 0
    print(f"Nalezené entity v Home Assistantu ({cfg.home_assistant.url}):")
    for item in entities:
        print(f"  - {item['entity_id']:<45} | stav: {item['state']!r:<24} | {item['friendly_name']}")
    print("\nVyberte váš senzor Wi-Fi a vložte jeho ID do .env (HA_ENTITY_ID=...) nebo do registračního formuláře /enroll.")
    return 0


def cmd_inspect(cfg: AppConfig, args: argparse.Namespace) -> int:
    target_cfg, _ = _resolve_target_config(cfg, args.user)
    auth = GraphAuth(target_cfg.auth)
    token = auth.acquire_token(interactive_ok=False)
    client = GraphClient(token)
    file_info = client.resolve_sharepoint_file(target_cfg.excel.sharepoint_url)
    print(f"Soubor: {file_info['name']} (drive={file_info['drive_id']}, item={file_info['item_id']})")
    worksheets = client.list_worksheets(file_info["drive_id"], file_info["item_id"])
    print(f"Listy:  {', '.join(worksheets)}")

    ws_name = target_cfg.excel.worksheet_name
    used = client.get_worksheet_used_range(file_info["drive_id"], file_info["item_id"], ws_name)
    values = used["values"]
    formulas = used["formulas"]
    row_offset = used["row_index"] + 1
    col_offset = used["column_index"]

    print(
        f"\nList '{ws_name}' – použitý rozsah: {used['address']} "
        f"({used['row_count']} řádků × {used['column_count']} sloupců)"
    )

    max_rows = min(len(values), int(args.rows))
    max_cols = min(used["column_count"], 20)
    col_headers = [index_to_col_letter(col_offset + c) for c in range(max_cols)]
    print("Sloupce: " + " | ".join(col_headers))

    for i in range(max_rows):
        excel_row = row_offset + i
        row_vals = values[i]
        row_forms = formulas[i] if i < len(formulas) else []
        cells: list[str] = []
        has_content = False
        for c in range(max_cols):
            val = row_vals[c] if c < len(row_vals) else ""
            form = row_forms[c] if c < len(row_forms) else ""
            if val not in ("", None) or (isinstance(form, str) and form.startswith("=")):
                has_content = True
            text = str(val)
            if isinstance(form, str) and form.startswith("="):
                text = f"{text} [FX]"
            text = text.replace("\n", " ").replace("\r", " ")
            if len(text) > 18:
                text = text[:15] + "..."
            cells.append(f"{index_to_col_letter(col_offset + c)}:{text}" if text else "")
        if has_content:
            non_empty = [cell for cell in cells if cell]
            print(f"R{excel_row:>4}: " + " | ".join(non_empty))

    target_date = _parse_date(args.date)
    date_col_idx = col_letter_to_index(target_cfg.excel.date_col) - col_offset
    found_row = find_date_row(values, target_date, date_col_index=date_col_idx, row_offset=row_offset)
    if found_row is not None:
        print(f"\nNalezený řádek pro datum {target_date.isoformat()}: R{found_row}")
    else:
        print(
            f"\nPro datum {target_date.isoformat()} nebyl ve sloupci {target_cfg.excel.date_col} nalezen žádný řádek. "
            "Zkontrolujte výše a případně upravte 'excel.date_col' v config.json."
        )
    return 0


def cmd_track(cfg: AppConfig, args: argparse.Namespace) -> int:
    connected = get_connected_ssids()
    matched = find_matching_ssid(connected, cfg.wifi.ssids, match_mode=cfg.wifi.match_mode)
    if matched is None:
        return 0
    store = AttendanceStore(cfg.storage.log_path)
    store.record_poll(
        now=datetime.now(),
        ssid=matched,
        poll_interval_minutes=cfg.wifi.poll_interval_minutes,
        gap_split_minutes=cfg.wifi.gap_split_minutes,
    )
    return 0


def cmd_backfill(cfg: AppConfig, args: argparse.Namespace) -> int:
    target_date = _parse_date(args.date)
    intervals = read_wlan_eventlog_intervals(
        target_date=target_date,
        targets=cfg.wifi.ssids,
        match_mode=cfg.wifi.match_mode,
    )
    if not intervals:
        print(f"Ve Windows WLAN Event Logu nebyly pro {target_date.isoformat()} nalezeny žádné záznamy pro {cfg.wifi.ssids}.")
        return 0
    store = AttendanceStore(cfg.storage.log_path)
    record = store.merge_intervals(target_date, intervals)
    print(f"Sloučeno {len(intervals)} intervalů z WLAN Event Logu.")
    _print_day_status(cfg, target_date, record, source="windows_wifi", carryover_in=store.get_carryover_in(target_date))
    return 0


def _show_single_status(
    target_cfg: AppConfig,
    target_date: date,
    source_override: str | None,
    label: str = "",
    profile: UserProfile | None = None,
) -> None:
    store = AttendanceStore(target_cfg.storage.log_path)
    source = (source_override or target_cfg.source).strip().lower()

    if source == "windows_wifi":
        connected = get_connected_ssids()
        matched = find_matching_ssid(connected, target_cfg.wifi.ssids, match_mode=target_cfg.wifi.match_mode)
        if not label:
            print(f"Aktuální Wi-Fi:    {', '.join(connected) if connected else '(odpojeno)'}")
            print(f"Shoda s cílem:     {matched if matched else 'ne'} (cíle: {target_cfg.wifi.ssids}, režim: {target_cfg.wifi.match_mode})")
            print("-" * 60)
        record = store.get_day(target_date)
    elif source in ("webhook", "lan_mac", "nfc", "mqtt"):
        record = store.get_day(target_date)
    else:
        source, record = _resolve_day_attendance(target_cfg, store, target_date, source_override=source, profile=profile)
        if target_cfg.home_assistant.token and target_cfg.home_assistant.entity_id:
            ha_client = HomeAssistantClient(target_cfg.home_assistant)
            try:
                live = ha_client.get_entity_state(target_cfg.home_assistant.entity_id)
                live_state = str(live.get("state", ""))
                if not label:
                    print(f"HA entita:         {target_cfg.home_assistant.entity_id}")
                    print(f"Aktuální stav HA:  {live_state!r}")
                    print("-" * 60)
            except HomeAssistantError:
                pass

    carryover_in = store.get_carryover_in(target_date)
    _print_day_status(target_cfg, target_date, record, source=source, carryover_in=carryover_in, label=label)


def cmd_status(cfg: AppConfig, args: argparse.Namespace) -> int:
    target_date = _parse_date(args.date)
    if args.all:
        registry = UserRegistry(cfg.team.users_dir)
        users = registry.list_users(enabled_only=True)
        if not users:
            print("Žádní aktivní členové týmu – zobrazuji lokální konfiguraci.")
            _show_single_status(cfg, target_date, args.source)
            return 0
        rc = 0
        for profile in users:
            user_cfg = build_user_config(cfg, profile, registry)
            try:
                _show_single_status(user_cfg, target_date, args.source, label=f"{profile.display_name or profile.user_id} ({profile.user_id})", profile=profile)
            except Exception as exc:  # noqa: BLE001
                print(f"CHYBA [{profile.user_id}]: {exc}", file=sys.stderr)
                rc = 1
        return rc

    target_cfg, profile = _resolve_target_config(cfg, args.user)
    label = f"{profile.display_name or profile.user_id} ({profile.user_id})" if profile else ""
    _show_single_status(target_cfg, target_date, args.source, label=label, profile=profile)
    return 0


def _sync_single_date(
    cfg: AppConfig,
    store: AttendanceStore,
    target_date: date,
    *,
    source_override: str | None = None,
    hours_override: float | None = None,
    carryover_in_override: float | None = None,
    dry_run: bool = False,
    skip_excel: bool = False,
    skip_calendar: bool = False,
    client_holder: dict[str, GraphClient] | None = None,
    prefix: str = "",
    profile: UserProfile | None = None,
) -> int:
    source, record = _resolve_day_attendance(cfg, store, target_date, source_override=source_override, profile=profile)
    connected_min = total_connected_minutes(record, poll_interval_minutes=cfg.wifi.poll_interval_minutes)
    sessions = get_session_tuples(record)

    carryover_in = (
        max(0.0, round(float(carryover_in_override), 2))
        if carryover_in_override is not None
        else store.get_carryover_in(target_date)
    )
    allocation = allocate_excel_day(
        target_date=target_date,
        connected_minutes=connected_min,
        carryover_in=carryover_in,
        bonus_hours=cfg.hours.bonus_hours,
        max_hours_per_day=cfg.hours.max_hours_per_day,
        min_wifi_minutes=cfg.hours.min_wifi_minutes,
        rounding_mode=cfg.hours.rounding_mode,
        skip_weekends_and_holidays=cfg.hours.skip_weekends_and_holidays,
        bonus_on_non_working_days=cfg.hours.bonus_on_non_working_days,
        rounding_step=cfg.hours.rounding_step,
    )

    if hours_override is not None:
        excel_hours_to_write = round(float(hours_override), 2)
        if excel_hours_to_write < 0 or excel_hours_to_write > cfg.hours.max_hours_per_day:
            raise ValueError(
                f"Zadaný počet hodin ({excel_hours_to_write:g}) musí být v rozsahu 0..{cfg.hours.max_hours_per_day}."
            )
    else:
        excel_hours_to_write = allocation.excel_hours

    has_physical = connected_min >= cfg.hours.min_wifi_minutes and len(sessions) > 0
    do_calendar = cfg.calendar.enabled and not skip_calendar and has_physical
    do_excel = (not skip_excel) and (excel_hours_to_write > 0)

    if (
        hours_override is not None
        and cfg.hours.skip_weekends_and_holidays
        and not is_cz_working_day(target_date)
    ):
        print(
            f"{prefix}UPOZORNĚNÍ: {target_date.isoformat()} je {_describe_day_type(target_date)}, "
            f"přesto zapisuji ručně zadaných {excel_hours_to_write:g} h."
        )

    mode_tag = "[DRY-RUN] " if dry_run else ""
    print(
        f"{mode_tag}{prefix}{target_date.isoformat()} ({_describe_day_type(target_date)}, zdroj={source}): "
        f"fyzicky {_format_minutes_hm(connected_min)} | "
        f"Excel: {excel_hours_to_write:g} h (přenos in={allocation.carryover_in:g} h, "
        f"vyděláno={allocation.earned_hours:g} h, přenos out={allocation.carryover_out:g} h)"
    )

    if not do_excel and not do_calendar:
        if not dry_run:
            store.save_ledger(target_date, allocation)
        if allocation.carryover_out > 0:
            next_day = cz_next_working_day(target_date)
            print(
                f"{prefix}  Bez zápisu dnes; {allocation.carryover_out:g} h se přenáší na "
                f"{next_day.isoformat()} ({_describe_day_type(next_day)})."
            )
        else:
            print(f"{prefix}  Žádná fyzická docházka ani hodiny k zápisu do Excelu.")
        return 0

    def _get_graph_client() -> GraphClient:
        if client_holder is not None and "client" in client_holder:
            return client_holder["client"]
        auth = GraphAuth(cfg.auth)
        token = auth.acquire_token(interactive_ok=False)
        created = GraphClient(token)
        if client_holder is not None:
            client_holder["client"] = created
        return created

    excel_row: int | None = None
    calendar_event_id: str | None = None

    if do_calendar:
        if dry_run:
            cal_results = GraphClient("").sync_physical_calendar_sessions(
                target_date=target_date,
                sessions=sessions,
                calendar_cfg=cfg.calendar,
                dry_run=True,
            )
        else:
            cal_results = _get_graph_client().sync_physical_calendar_sessions(
                target_date=target_date,
                sessions=sessions,
                calendar_cfg=cfg.calendar,
                dry_run=False,
            )
        for ev in cal_results:
            if ev["action"] == "deleted":
                print(f"{prefix}  Kalendář: deleted stará událost ({ev['id']})")
            else:
                print(
                    f"{prefix}  Kalendář (fyzicky): {ev['action']} "
                    f"('{cfg.calendar.subject}', {ev['start']}–{ev['end']}, {ev['duration_minutes']} min)"
                )
                if ev.get("id"):
                    calendar_event_id = str(ev["id"])

    if do_excel:
        first_seen = get_first_seen(record)
        start_dt, end_dt = compute_event_window(
            target_date=target_date,
            first_seen=first_seen,
            total_hours=excel_hours_to_write,
            default_start_hour=cfg.hours.default_start_hour,
            round_start_minutes=cfg.hours.round_start_minutes,
        )
        client = _get_graph_client()
        file_info = client.resolve_sharepoint_file(cfg.excel.sharepoint_url)
        used = client.get_worksheet_used_range(
            file_info["drive_id"],
            file_info["item_id"],
            cfg.excel.worksheet_name,
        )
        date_col_idx = col_letter_to_index(cfg.excel.date_col) - used["column_index"]
        excel_row = find_date_row(
            used["values"],
            target_date,
            date_col_index=date_col_idx,
            row_offset=used["row_index"] + 1,
        )
        if excel_row is None:
            raise GraphApiError(
                f"V listu '{cfg.excel.worksheet_name}' nebyl nalezen řádek pro datum {target_date.isoformat()}. "
                "Spusťte 'python dochazka.py inspect' a zkontrolujte excel.date_col."
            )
        note_text = _build_excel_note(cfg, allocation)
        updates = client.update_attendance_row(
            drive_id=file_info["drive_id"],
            item_id=file_info["item_id"],
            worksheet_name=cfg.excel.worksheet_name,
            row_num=excel_row,
            start_dt=start_dt,
            end_dt=end_dt,
            total_hours=excel_hours_to_write,
            excel_cfg=cfg.excel,
            note_text=note_text,
            dry_run=dry_run,
        )
        for upd in updates:
            print(f"{prefix}  Excel: {upd['address']} = {upd['value']!r}" + (" (dry-run)" if upd["dry_run"] else " (zapsáno)"))

    if not dry_run:
        store.save_ledger(target_date, allocation)
        store.update_last_sync(
            target_date=target_date,
            hours=excel_hours_to_write,
            excel_row=excel_row,
            calendar_event_id=calendar_event_id,
        )
    return 0


def _run_sync_for_date(
    cfg: AppConfig,
    target_date: date,
    *,
    source_override: str | None = None,
    hours_override: float | None = None,
    carryover_in_override: float | None = None,
    no_catchup: bool = False,
    dry_run: bool = False,
    skip_excel: bool = False,
    skip_calendar: bool = False,
    prefix: str = "",
    profile: UserProfile | None = None,
) -> int:
    store = AttendanceStore(cfg.storage.log_path)
    source = (source_override or cfg.source).strip().lower()
    client_holder: dict[str, GraphClient] = {}

    if (
        not no_catchup
        and not dry_run
        and hours_override is None
        and carryover_in_override is None
        and source in ("home_assistant", "ha_tracker")
    ):
        latest = store.get_latest_ledger_date_before(target_date)
        if latest is not None and (target_date - latest).days > 1:
            gap_days = (target_date - latest).days - 1
            if gap_days <= 14:
                print(
                    f"{prefix}Doplňuji vynechané dny ({(latest + timedelta(days=1)).isoformat()} .. "
                    f"{(target_date - timedelta(days=1)).isoformat()}) kvůli správnému přenosu hodin:"
                )
                day = latest + timedelta(days=1)
                while day < target_date:
                    _sync_single_date(
                        cfg,
                        store,
                        day,
                        source_override=source_override,
                        dry_run=False,
                        skip_excel=skip_excel,
                        skip_calendar=skip_calendar,
                        client_holder=client_holder,
                        prefix=prefix,
                        profile=profile,
                    )
                    day += timedelta(days=1)

    return _sync_single_date(
        cfg,
        store,
        target_date,
        source_override=source_override,
        hours_override=hours_override,
        carryover_in_override=carryover_in_override,
        dry_run=dry_run,
        skip_excel=skip_excel,
        skip_calendar=skip_calendar,
        client_holder=client_holder,
        prefix=prefix,
        profile=profile,
    )


def sync_team_for_date(
    base_cfg: AppConfig,
    target_date: date,
    *,
    source_override: str | None = None,
    no_catchup: bool = False,
    dry_run: bool = False,
    skip_excel: bool = False,
    skip_calendar: bool = False,
) -> int:
    registry = UserRegistry(base_cfg.team.users_dir)
    users = registry.list_users(enabled_only=True)
    if not users:
        return _run_sync_for_date(
            base_cfg,
            target_date,
            source_override=source_override,
            no_catchup=no_catchup,
            dry_run=dry_run,
            skip_excel=skip_excel,
            skip_calendar=skip_calendar,
        )

    failures = 0
    for profile in users:
        if profile.employment_type == "dpp":
            print(f"[{profile.user_id}] DPP účet – přeskakuji automatický HPP sync.", flush=True)
            continue
        prefix = f"[{profile.user_id}] "
        try:
            user_cfg = build_user_config(base_cfg, profile, registry)
            rc = _run_sync_for_date(
                user_cfg,
                target_date,
                source_override=source_override,
                no_catchup=no_catchup,
                dry_run=dry_run,
                skip_excel=skip_excel,
                skip_calendar=skip_calendar,
                prefix=prefix,
                profile=profile,
            )
            if rc != 0:
                failures += 1
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"{prefix}CHYBA: {exc}", file=sys.stderr, flush=True)

    return 0 if failures == 0 else 1


def cmd_sync(cfg: AppConfig, args: argparse.Namespace) -> int:
    target_date = _parse_date(args.date)
    if args.all:
        return sync_team_for_date(
            cfg,
            target_date,
            source_override=args.source,
            no_catchup=args.no_catchup,
            dry_run=args.dry_run,
            skip_excel=args.skip_excel,
            skip_calendar=args.skip_calendar,
        )

    target_cfg, profile = _resolve_target_config(cfg, args.user)
    prefix = f"[{profile.user_id}] " if profile else ""
    return _run_sync_for_date(
        target_cfg,
        target_date,
        source_override=args.source,
        hours_override=args.hours,
        carryover_in_override=args.carryover_in,
        no_catchup=args.no_catchup,
        dry_run=args.dry_run,
        skip_excel=args.skip_excel,
        skip_calendar=args.skip_calendar,
        prefix=prefix,
    )


def cmd_import_plan(cfg: AppConfig, args: argparse.Namespace) -> int:
    xlsx_path = Path(args.xlsx)
    if args.shared:
        import os
        import shutil

        if not xlsx_path.is_file():
            raise FileNotFoundError(f"Soubor neexistuje: {xlsx_path}")
        dest = cfg.team.shared_plan_path or (cfg.team.users_dir.parent / "shared_ideal_week.xlsx")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if xlsx_path.resolve() != dest.resolve():
            shutil.copy2(xlsx_path, dest)
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        registry = UserRegistry(cfg.team.users_dir)
        res = sync_users_from_shared_plan(dest, registry)
        print(
            f"Společný plán uložen ({dest}): {res['total_sheets']} listů zaměstnanců | "
            f"spárováno uživatelů: {len(res['matched_users'])} | nespárováno: {len(res['unmatched_users'])}"
        )
        return 0

    if args.list_sheets:
        if not xlsx_path.is_file():
            raise FileNotFoundError(f"Soubor neexistuje: {xlsx_path}")
        sheets = list_workbook_sheets(xlsx_path)
        print(f"Listy v souboru {xlsx_path} ({len(sheets)}):")
        for s in sheets:
            state_label = "viditelný" if s["state"] == "visible" else "skrytý"
            print(f"  - [{state_label}] {s['name']}")
        return 0

    registry = UserRegistry(cfg.team.users_dir)
    target_profile: UserProfile | None = None
    if args.user:
        target_profile = registry.get_user(args.user)
        if target_profile is None:
            raise FileNotFoundError(f"Uživatel '{args.user}' nebyl nalezen v {cfg.team.users_dir}.")

    sheet_name = args.sheet or (target_profile.worksheet_name if target_profile else "")
    if not sheet_name:
        raise ValueError("Zadejte název listu přes --sheet (nebo použijte --list-sheets / --user).")

    plan = parse_ideal_week_xlsx(xlsx_path, sheet_name)
    days = plan["days"]
    totals = plan["totals"]
    day_summary = " / ".join(
        f"{label} {days[key]['planned_hours']:g}h"
        for key, label in (
            ("mon", "Po"),
            ("tue", "Út"),
            ("wed", "St"),
            ("thu", "Čt"),
            ("fri", "Pá"),
            ("sat", "So"),
            ("sun", "Ne"),
        )
    )
    print(f"Importován plán:   {plan['sheet_name']} (šablona: {plan['template_type']})")
    if plan.get("period_label"):
        print(f"Období:            {plan['period_label']} ({plan.get('period') or '-'})")
    print(f"Úvazek:            {plan['fte']:g} ({plan['weekly_hours_target']:g} h/týdně)")
    print(f"Rozvržení dnů:     {day_summary}")
    if plan["template_type"] == "pedagogical":
        print(
            f"Součty kategorií:  PVČ {totals['pvc']:g} h | DČ {totals['dc']:g} h | "
            f"Příprava {totals['priprava']:g} h | Celkem {totals['total_net_hours']:g} h"
        )
    else:
        print(f"Celkem hodin:      {totals['total_net_hours']:g} h")

    warnings = validate_ideal_week(plan, role=args.role)
    for warn in warnings:
        print(f"VAROVÁNÍ: {warn}")

    if target_profile is not None:
        target_profile.ideal_week = plan
        registry.save_user(target_profile)
        print(f"Uloženo do profilu uživatele '{target_profile.user_id}'.")
    else:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Uloženo do: {out_path}")
    return 0


def _load_ideal_week_for_cli(cfg: AppConfig, profile: UserProfile | None) -> dict[str, Any] | None:
    if profile is not None and isinstance(profile.ideal_week, dict):
        return profile.ideal_week
    fallback = cfg.root_dir / "ideal_week.json"
    if fallback.is_file():
        try:
            data = json.loads(fallback.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return None


def _resolve_date_range(
    month_raw: str | None,
    from_raw: str | None,
    to_raw: str | None,
    year_raw: str | None = None,
) -> tuple[date, date]:
    if month_raw and month_raw.strip():
        _, _, first_d, last_d = parse_month_bounds(month_raw)
    else:
        _, first_d, last_d = parse_year_bounds(year_raw)
    if from_raw or to_raw:
        return (_parse_date(from_raw) if from_raw else first_d), (_parse_date(to_raw) if to_raw else last_d)
    return first_d, last_d


def cmd_backfill_calendar(cfg: AppConfig, args: argparse.Namespace) -> int:
    target_cfg, profile = _resolve_target_config(cfg, args.user)
    start_d, end_d = _resolve_date_range(args.month, args.date_from, args.date_to, args.year)
    ideal_week = _load_ideal_week_for_cli(cfg, profile)
    auth = GraphAuth(target_cfg.auth)
    token = auth.acquire_token(interactive_ok=False)
    client = GraphClient(token)
    res = backfill_calendar_from_excel(
        client=client,
        excel_cfg=target_cfg.excel,
        calendar_cfg=target_cfg.calendar,
        start_date=start_d,
        end_date=end_d,
        ideal_week=ideal_week,
        default_start_hour=target_cfg.hours.default_start_hour,
        update_existing=args.update_existing,
        dry_run=args.dry_run,
    )
    tag = "[DRY-RUN] " if args.dry_run else ""
    print(
        f"{tag}Zpětný zápis do Outlook kalendáře ({res['from']} .. {res['to']}): "
        f"řádků ve výkazu={res['timesheet_rows']} | vytvořeno={res['created']} | "
        f"aktualizováno={res['updated']} | přeskočeno (duplicita)={res['skipped_duplicate']} | "
        f"přeskočeno (již existuje)={res['skipped_existing']}"
    )
    for item in res["entries"]:
        print(f"  - {item['date']}: {item['action']} ({item.get('hours')} h)")
    return 0


def cmd_dedupe_calendar(cfg: AppConfig, args: argparse.Namespace) -> int:
    target_cfg, _profile = _resolve_target_config(cfg, args.user)
    start_d, end_d = _resolve_date_range(args.month, args.date_from, args.date_to, args.year)
    auth = GraphAuth(target_cfg.auth)
    token = auth.acquire_token(interactive_ok=False)
    client = GraphClient(token)
    res = dedupe_calendar_events(
        client=client,
        start_date=start_d,
        end_date=end_d,
        calendar_cfg=target_cfg.calendar,
        apply=args.apply,
    )
    tag = "" if args.apply else "[DRY-RUN] "
    print(
        f"{tag}Kontrola duplicit v Outlook kalendáři ({res['from']} .. {res['to']}): "
        f"prohledáno událostí={res['scanned_events']} | duplicitních skupin={len(res['duplicate_groups'])} | "
        f"nadbytečných záznamů={res['duplicate_count']} | smazáno={len(res['removed_ids'])}"
    )
    for grp in res["duplicate_groups"]:
        k = grp["keep"]
        print(f"  - {grp['date']}: PONECHAT {k['start']}–{k['end']} ({k['subject']}, marked={k['marked']})")
        for rm in grp["remove"]:
            print(f"      SMAZAT {rm['start']}–{rm['end']} ({rm['subject']}, id={rm['id']})")
    return 0


def _print_shortfall(label: str, report: dict[str, Any]) -> None:
    status = f"CHYBÍ {report['deficit_to_date_hours']:g} h (k dorovnání {report['topup_total_hours']:g} h)" if report["has_shortfall"] else "OK"
    print(
        f"{label}{report['month']}: {report['actual_to_date_hours']:g} / {report['expected_to_date_hours']:g} h "
        f"(fond měsíce {report['monthly_target_hours']:g} h) -> {status}"
    )
    for item in report["deficient_days"]:
        print(
            f"  - {item['date']} ({item['weekday_cz']}): {item['actual_hours']:g} h / "
            f"plán {item['planned_hours']:g} h -> dorovnat na {item['topup_to_hours']} h (+{item['delta_hours']:g} h)"
        )


def cmd_check_hours(cfg: AppConfig, args: argparse.Namespace) -> int:
    year, month, first_d, last_d = parse_month_bounds(args.month)
    registry = UserRegistry(cfg.team.users_dir)
    targets: list[tuple[AppConfig, UserProfile | None]] = []
    if args.all:
        for p in registry.list_users(enabled_only=True):
            if p.employment_type == "dpp":
                continue
            targets.append((build_user_config(cfg, p, registry), p))
    if not targets:
        targets.append(_resolve_target_config(cfg, args.user))

    has_any = False
    for target_cfg, profile in targets:
        store = AttendanceStore(target_cfg.storage.log_path)
        ideal_week = _load_ideal_week_for_cli(cfg, profile)
        excel_map: dict[date, float] = {}
        if args.include_excel and target_cfg.excel.hours_col:
            auth = GraphAuth(target_cfg.auth)
            token = auth.acquire_token(interactive_ok=False)
            client = GraphClient(token)
            info = client.resolve_sharepoint_file(target_cfg.excel.sharepoint_url)
            used = client.get_worksheet_used_range(info["drive_id"], info["item_id"], target_cfg.excel.worksheet_name)
            for row_e in extract_timesheet_rows(used, target_cfg.excel, ideal_week=ideal_week, date_from=first_d, date_to=last_d):
                excel_map[row_e.target_date] = max(excel_map.get(row_e.target_date, 0.0), row_e.hours)
        rep = compute_monthly_shortfall(
            cfg=target_cfg,
            store=store,
            ideal_week=ideal_week,
            year=year,
            month=month,
            excel_hours_by_date=excel_map,
        )
        prefix = f"[{profile.user_id}] " if profile else ""
        _print_shortfall(prefix, rep)
        if rep["has_shortfall"]:
            has_any = True
    return 2 if has_any else 0


def cmd_topup(cfg: AppConfig, args: argparse.Namespace) -> int:
    target_cfg, profile = _resolve_target_config(cfg, args.user)
    year, month, _first_d, _last_d = parse_month_bounds(args.month)
    store = AttendanceStore(target_cfg.storage.log_path)
    ideal_week = _load_ideal_week_for_cli(cfg, profile)
    client: GraphClient | None = None
    if (not args.skip_excel) or (not args.skip_calendar):
        try:
            auth = GraphAuth(target_cfg.auth)
            token = auth.acquire_token(interactive_ok=False)
            client = GraphClient(token)
        except GraphApiError:
            client = None

    res = apply_monthly_topup(
        cfg=target_cfg,
        store=store,
        ideal_week=ideal_week,
        year=year,
        month=month,
        dry_run=args.dry_run,
        skip_excel=args.skip_excel,
        skip_calendar=args.skip_calendar,
        client=client,
    )
    tag = "[DRY-RUN] " if args.dry_run else ""
    print(
        f"{tag}Dorovnání {res['month']}: dnů={res['topped_up_days']} | "
        f"přidáno celkem=+{res['total_added_hours']:g} h | "
        f"Excel={res['excel_updated']} | Outlook={res['calendar_updated']} | "
        f"přeskočené duplicity={res['skipped_duplicates']}"
    )
    for w in res["warnings"]:
        print(f"VAROVÁNÍ: {w}")
    return 0


def cmd_import_bookstack_users(cfg: AppConfig, args: argparse.Namespace) -> int:
    raw = sys.stdin.read() if args.tsv == "-" else Path(args.tsv).read_text(encoding="utf-8")
    accounts = parse_bookstack_tsv(raw)
    if not accounts:
        raise ValueError("Nebyly nalezeny žádné platné bcrypt účty (formát TSV: email\\tjméno\\thash\\tis_admin).")
    store_path = cfg.team.auth_users_path or (cfg.team.users_dir.parent / "auth_users.json")
    store = WebAuthStore(store_path)
    imported = store.import_accounts(accounts)
    admins = sum(1 for a in accounts if a.is_admin)
    print(f"Importováno účtů z BookStacku: {imported} (z toho adminů: {admins}) -> {store_path}")
    return 0


def cmd_daemon(cfg: AppConfig, args: argparse.Namespace) -> int:
    return run_daemon(
        cfg,
        sync_fn=lambda target_date: sync_team_for_date(cfg, target_date),
        sync_time_override=args.sync_time,
        once=args.once,
    )


def cmd_lan_discover(cfg: AppConfig, args: argparse.Namespace) -> int:
    probe_cidr = args.probe_cidr if args.probe_cidr is not None else cfg.presence.lan_probe_cidr
    devices = discover_lan_devices(
        dhcp_leases_paths=list(cfg.presence.dhcp_leases_paths),
        interface=cfg.presence.lan_interface,
        probe_cidr=probe_cidr,
        resolve_hostnames=not args.no_dns,
    )
    if not devices:
        print("V ARP / DHCP tabulce nebyla nalezena žádná zařízení.")
        return 0
    print(f"Nalezena zařízení v LAN ({len(devices)}):")
    for dev in devices:
        print(
            f"  - {dev['mac']}  | {dev['ip']:<15} | {dev.get('hostname') or '-':<24} | {dev['source']}"
        )
    return 0


def cmd_nfc_scan(cfg: AppConfig, args: argparse.Namespace) -> int:
    from zoneinfo import ZoneInfo

    registry = UserRegistry(cfg.team.users_dir)
    tz = ZoneInfo(cfg.scheduler.timezone)
    now_local = datetime.now(tz).replace(tzinfo=None)
    result = dispatch_nfc_scan(
        registry=registry,
        tag_id=args.tag_id,
        now_local=now_local,
        action=args.action,
        reader=args.reader,
        debounce_seconds=cfg.presence.nfc_debounce_seconds,
    )
    if not result.get("ok"):
        print(f"Neznámý NFC tag: {result.get('tag_id')}")
        return 1
    print(
        f"NFC {result['action']}: {result['user_id']} (tag {result['tag_id']}, "
        f"čas {result['timestamp']})"
    )
    return 0


def cmd_apply_config(args: argparse.Namespace) -> int:
    bundle_path = Path(args.bundle).expanduser().resolve()
    if not bundle_path.is_file():
        raise FileNotFoundError(f"Konfigurační balíček nenalezen: {bundle_path}")
    raw = json.loads(bundle_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Konfigurační balíček musí obsahovat JSON objekt.")

    config_path = Path(args.config).resolve()
    env_path = Path(args.env_out).resolve() if args.env_out else (config_path.parent / ".env")
    if args.site_out:
        site_path = Path(args.site_out).resolve()
    elif config_path.is_file():
        existing_cfg = load_config(config_path)
        site_path = existing_cfg.team.site_config_path or (existing_cfg.team.users_dir.parent / "site_config.json")
    else:
        site_path = config_path.parent / "data" / "site_config.json"

    effective_bundle = dict(raw)
    if args.no_users:
        effective_bundle.pop("users", None)
        effective_bundle.pop("user", None)

    summary = apply_setup_bundle(
        effective_bundle,
        config_path=config_path,
        site_config_path=site_path,
        env_path=env_path,
    )
    print(f"config.json aktualizován: {'ano' if summary['config_updated'] else 'ne'}")
    print(f"site_config.json aktualizován: {'ano' if summary['site_updated'] else 'ne'} ({site_path})")
    if summary["env_keys"]:
        print(f".env aktualizován ({len(summary['env_keys'])} klíčů): {', '.join(summary['env_keys'])}")
    if summary["enrolled_users"]:
        print(f"Registrovaní uživatelé ({len(summary['enrolled_users'])}): {', '.join(summary['enrolled_users'])}")
    return 0


def cmd_enroll_file(cfg: AppConfig, args: argparse.Namespace) -> int:
    json_path = Path(args.json_file).expanduser().resolve()
    if not json_path.is_file():
        raise FileNotFoundError(f"Soubor pro registraci nenalezen: {json_path}")
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Soubor pro registraci musí obsahovat JSON objekt.")

    registry = UserRegistry(cfg.team.users_dir)
    profiles = enroll_users_from_payload(
        raw,
        cfg,
        registry,
        shared_plan_path=cfg.team.shared_plan_path,
        allow_batch=True,
    )
    print(f"Registrováno uživatelů: {len(profiles)}")
    for p in profiles:
        print(f"  - {p.user_id} (list: {p.worksheet_name}, zdroj: {p.source}, M365: {p.auth_mode})")

    if len(profiles) == 1 and not args.no_login and profiles[0].auth_mode == "own":
        user_cfg = build_user_config(cfg, profiles[0], registry)
        auth = GraphAuth(user_cfg.auth)
        auth.acquire_token(interactive_ok=True, use_device_code=bool(args.device_code))
        print(f"Microsoft 365 připojeno pro uživatele '{profiles[0].user_id}'.")
    return 0


def cmd_serve(cfg: AppConfig, args: argparse.Namespace) -> int:
    host = args.host or cfg.team.web_host
    port = cfg.team.web_port if args.port is None else int(args.port)
    server = create_server(cfg, host=host, port=port)
    registry = UserRegistry(cfg.team.users_dir)
    stop_event = threading.Event()

    def _shutdown(signum: int, _frame: object) -> None:
        print(f"Přijat signál {signum}, vypínám server...", flush=True)
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown)

    bg_threads: list[threading.Thread] = []
    if not args.no_scheduler:
        t_sched = threading.Thread(
            target=run_daemon,
            kwargs={
                "cfg": cfg,
                "sync_fn": lambda target_date: sync_team_for_date(cfg, target_date),
                "sync_time_override": args.sync_time,
                "stop_event": stop_event,
                "install_signals": False,
            },
            daemon=True,
        )
        t_sched.start()
        bg_threads.append(t_sched)

    if cfg.presence.lan_enabled and not args.no_lan_poller:
        poller = LanPresencePoller(cfg, registry)
        t_lan = threading.Thread(target=poller.run, args=(stop_event,), daemon=True)
        t_lan.start()
        bg_threads.append(t_lan)

    if cfg.presence.mqtt_host and not args.no_mqtt:
        listener = MqttPresenceListener(cfg, registry)
        t_mqtt = threading.Thread(target=listener.run, args=(stop_event,), daemon=True)
        t_mqtt.start()
        bg_threads.append(t_mqtt)

    nfc_ready = "aktivní (/api/nfc/scan)" if (cfg.presence.nfc_secret or cfg.team.enroll_code) else "vypnuto (chybí NFC_WEBHOOK_SECRET / TEAM_ENROLL_CODE)"
    print(
        f"Webový portál a webhook server běží na http://{host}:{port} "
        f"(registrace: /enroll | NFC endpoint: {nfc_ready})",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        server.server_close()
        for t in bg_threads:
            t.join(timeout=5.0)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dochazka.py",
        description=(
            "DDM P6 Docházka Sync: samoobslužná registrace týmu, přesná fyzická přítomnost do Outlook kalendáře "
            "a výkaz práce (+3 h, pracovní dny bez svátků, max 12 h/den s přenosem) do SharePoint Excelu."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=_default_config_path(),
        help="Cesta ke konfiguračnímu souboru JSON (výchozí: config.json).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="Přihlásit se k Microsoft 365 přes OAuth2 (MSAL).")
    p_login.add_argument("--user", help="ID zaregistrovaného člena týmu.")
    p_login.add_argument("--device-code", action="store_true", help="Použít device-code flow místo prohlížeče (pro server/Docker).")

    p_enroll = sub.add_parser("enroll", help="Zaregistrovat nového člena týmu přes CLI.")
    p_enroll.add_argument("user_id", help="Krátké ID (např. jan_novak).")
    p_enroll.add_argument("--worksheet", required=True, help="Název listu v Excelu (např. Novak).")
    p_enroll.add_argument("--name", help="Celé jméno (nepovinné).")
    p_enroll.add_argument("--source", choices=sorted(VALID_SOURCES), default="multi")
    p_enroll.add_argument("--ha-entity", help="Home Assistant Wi-Fi senzor / tracker entita.")
    p_enroll.add_argument("--ha-states", help="Aktivní stavy pro ha_tracker oddělené čárkou (výchozí: home,on).")
    p_enroll.add_argument("--macs", help="MAC adresy zařízení (LAN/DHCP) oddělené čárkou.")
    p_enroll.add_argument("--nfc-tags", help="UID NFC karet/čipů oddělené čárkou.")
    p_enroll.add_argument("--ssids", help="Názvy pracovních Wi-Fi oddělené čárkou.")
    p_enroll.add_argument("--bonus-hours", type=float, help="Přípočet hodin práce z domova / mimo pracoviště (0 = vypnuto).")
    p_enroll.add_argument("--bonus-item", action="append", help="Položka přípočtu ve formátu 'Název=hodiny' (lze opakovat).")
    p_enroll.add_argument("--bonus-on-non-working-days", choices=["true", "false"], help="Zda přičítat bonus i o víkendech a svátcích.")
    p_enroll.add_argument("--max-hours", type=int, help="Maximální denní limit hodin do Excelu.")
    p_enroll.add_argument("--ideal-week", help="Cesta k souboru s plánem pracovní doby (.json nebo .xlsx).")
    p_enroll.add_argument("--ideal-week-sheet", help="Název listu v .xlsx (výchozí: shodný s --worksheet).")
    p_enroll.add_argument("--auth-mode", choices=["own", "shared"], default="own", help="Vlastní M365 účet (own) nebo sdílený účet správce (shared).")
    p_enroll.add_argument("--device-code", action="store_true", help="Přihlásit přes device-code flow.")
    p_enroll.add_argument("--no-login", action="store_true", help="Pouze vytvořit profil bez přihlášení MS365.")

    p_enroll_file = sub.add_parser("enroll-file", help="Zaregistrovat člena týmu (nebo celý tým) z JSON souboru.")
    p_enroll_file.add_argument("json_file", help="Cesta k privátnímu souboru enroll.json.")
    p_enroll_file.add_argument("--device-code", action="store_true", help="Přihlásit přes device-code flow.")
    p_enroll_file.add_argument("--no-login", action="store_true", help="Pouze vytvořit profil(y) bez přihlášení MS365.")

    p_apply = sub.add_parser(
        "apply-config",
        help="Nastavit server z jednoho privátního setup.bundle.json (config, .env, site/VPN i uživatelé).",
    )
    p_apply.add_argument("bundle", help="Cesta k privátnímu JSON balíčku.")
    p_apply.add_argument("--env-out", help="Cesta k výstupnímu .env (výchozí: vedle config.json).")
    p_apply.add_argument("--site-out", help="Cesta k výstupnímu site_config.json (výchozí: data/site_config.json).")
    p_apply.add_argument("--no-users", action="store_true", help="Přeskočit sekci 'users' v balíčku.")

    p_import_plan = sub.add_parser(
        "import-plan",
        help="Načíst tabulku plánu pracovní doby ('ideální týden') z DDM P6 .xlsx souboru.",
    )
    p_import_plan.add_argument("xlsx", help="Cesta k souboru .xlsx (např. Pracovní_doba_2026_27.xlsx).")
    p_import_plan.add_argument("--shared", action="store_true", help="Uložit jako společný plán pro všechny a spárovat stávající uživatele.")
    p_import_plan.add_argument("--list-sheets", action="store_true", help="Vypsat všechny listy v souboru a skončit.")

    p_imp_bs = sub.add_parser(
        "import-bookstack-users",
        help="Importovat bcrypt přihlašovací účty z BookStacku (TSV soubor nebo stdin '-').",
    )
    p_imp_bs.add_argument("tsv", help="Cesta k TSV souboru nebo '-' pro stdin.")
    p_import_plan.add_argument("--sheet", help="Název listu zaměstnance (výchozí: worksheet_name při --user).")
    p_import_plan.add_argument("--out", default="ideal_week.json", help="Výstupní JSON soubor (výchozí: ideal_week.json).")
    p_import_plan.add_argument("--user", help="Uložit načtený plán přímo do profilu člena týmu.")
    p_import_plan.add_argument(
        "--role",
        choices=["vedouci_oddeleni", "ostatni"],
        help="Role pro kontrolu minimální PVČ.",
    )

    p_users = sub.add_parser("users", help="Správa zaregistrovaných členů týmu.")
    p_users_sub = p_users.add_subparsers(dest="users_action", required=True)
    p_users_sub.add_parser("list", help="Vypsat všechny členy týmu.")
    p_u_en = p_users_sub.add_parser("enable", help="Aktivovat člena týmu.")
    p_u_en.add_argument("user_id")
    p_u_dis = p_users_sub.add_parser("disable", help="Deaktivovat člena týmu.")
    p_u_dis.add_argument("user_id")
    p_u_rm = p_users_sub.add_parser("remove", help="Odstranit člena týmu i jeho data.")
    p_u_rm.add_argument("user_id")
    p_u_sh = p_users_sub.add_parser("set-hours", help="Nastavit denní přípočet (bonus) a limity hodin pro člena týmu.")
    p_u_sh.add_argument("user_id")
    p_u_sh.add_argument("--bonus-hours", type=float, help="Celkový denní přípočet v hodinách (0 = vypnuto).")
    p_u_sh.add_argument("--bonus-item", action="append", help="Položka přípočtu ve formátu 'Název=hodiny' (lze opakovat).")
    p_u_sh.add_argument("--clear-bonus-items", action="store_true", help="Vymazat rozpis položek přípočtu.")
    p_u_sh.add_argument("--bonus-on-non-working-days", choices=["true", "false"], help="Přičítat přípočet i o víkendech a svátcích.")
    p_u_sh.add_argument("--skip-weekends-and-holidays", choices=["true", "false"], help="Přesouvat víkendy a svátky do pracovních dnů.")
    p_u_sh.add_argument("--max-hours", type=int, help="Maximální denní limit hodin do Excelu (1–24).")

    sub.add_parser("ha-discover", help="Vyhledat senzory Wi-Fi / person / device_tracker v Home Assistantu.")

    p_lan = sub.add_parser("lan-discover", help="Vypsat zařízení nalezená přes LAN ARP / DHCP leases.")
    p_lan.add_argument("--probe-cidr", default=None, help="Volitelný subnet pro obnovení ARP (např. 192.0.2.0/24).")
    p_lan.add_argument("--no-dns", action="store_true", help="Nepřekládat hostname přes reverzní DNS.")

    p_nfc = sub.add_parser("nfc-scan", help="Simulovat / zpracovat načtení NFC tagu přes CLI.")
    p_nfc.add_argument("tag_id", help="UID NFC tagu (např. 04:a1:b2:c3:d4:e5:f6).")
    p_nfc.add_argument("--action", choices=["toggle", "checkin", "checkout"], default="toggle")
    p_nfc.add_argument("--reader", default="cli")

    p_inspect = sub.add_parser("inspect", help="Načíst a zobrazit strukturu listu v SharePoint Excelu.")
    p_inspect.add_argument("--user", help="ID zaregistrovaného člena týmu.")
    p_inspect.add_argument("--rows", type=int, default=60, help="Maximální počet zobrazených řádků (výchozí: 60).")
    p_inspect.add_argument("--date", help="Datum YYYY-MM-DD pro otestování nalezení řádku.")

    sub.add_parser("track", help="Jednorázově zkontrolovat připojenou Wi-Fi na Windows a zaznamenat čas.")

    p_backfill = sub.add_parser("backfill", help="Doplnit dnešní (nebo zvolený) čas ze Windows WLAN Event Logu.")
    p_backfill.add_argument("--date", help="Datum YYYY-MM-DD (výchozí: dnes).")

    p_status = sub.add_parser("status", help="Zobrazit pravdivou docházku (Outlook) i výpočet výkazu (Excel + přenos).")
    p_status.add_argument("--user", help="ID zaregistrovaného člena týmu.")
    p_status.add_argument("--all", action="store_true", help="Zobrazit stav všech aktivních členů týmu.")
    p_status.add_argument("--date", help="Datum YYYY-MM-DD (výchozí: dnes).")
    p_status.add_argument(
        "--source",
        choices=sorted(VALID_SOURCES),
        help="Přepsat zdroj dat pro tento příkaz.",
    )

    p_sync = sub.add_parser("sync", help="Zapsat fyzickou docházku do Outlooku a výkaz (+3 h, max 12 h + přenos) do Excelu.")
    p_sync.add_argument("--user", help="ID zaregistrovaného člena týmu.")
    p_sync.add_argument("--all", action="store_true", help="Synchronizovat všechny aktivní členy týmu.")
    p_sync.add_argument("--date", help="Datum YYYY-MM-DD (výchozí: dnes).")
    p_sync.add_argument(
        "--source",
        choices=sorted(VALID_SOURCES),
        help="Přepsat zdroj dat pro tento příkaz.",
    )
    p_sync.add_argument("--hours", type=float, help="Ručně přepsat počet hodin zapsaných do Excelu (např. 7.5).")
    p_sync.add_argument("--carryover-in", type=float, help="Ručně přepsat počáteční přenos hodin z předchozího dne (např. 1.5).")
    p_sync.add_argument("--no-catchup", action="store_true", help="Nedoplňovat automaticky vynechané předchozí dny.")
    p_sync.add_argument("--dry-run", action="store_true", help="Pouze simulovat bez skutečného zápisu.")
    p_sync.add_argument("--skip-excel", action="store_true", help="Přeskočit zápis do Excelu.")
    p_sync.add_argument("--skip-calendar", action="store_true", help="Přeskočit zápis do Outlook kalendáře.")

    p_bf_cal = sub.add_parser("backfill-calendar", help="Zpětně zapsat události do Outlook kalendáře podle SharePoint Excel výkazu.")
    p_bf_cal.add_argument("--user", help="ID zaregistrovaného člena týmu.")
    p_bf_cal.add_argument("--year", help="Rok YYYY (výchozí: aktuální rok od 1. 1.).")
    p_bf_cal.add_argument("--month", help="Volitelně omezit jen na měsíc YYYY-MM (výchozí: celý rok od 1. 1.).")
    p_bf_cal.add_argument("--from", dest="date_from", help="Od data YYYY-MM-DD.")
    p_bf_cal.add_argument("--to", dest="date_to", help="Do data YYYY-MM-DD.")
    p_bf_cal.add_argument("--update-existing", action="store_true", help="Aktualizovat existující označené události při změně hodin.")
    p_bf_cal.add_argument("--dry-run", action="store_true", help="Pouze simulovat bez zápisu.")

    p_dedupe = sub.add_parser("dedupe-calendar", help="Zkontrolovat (a volitelně smazat) duplicitní pracovní události v Outlook kalendáři.")
    p_dedupe.add_argument("--user", help="ID zaregistrovaného člena týmu.")
    p_dedupe.add_argument("--year", help="Rok YYYY (výchozí: aktuální rok od 1. 1.).")
    p_dedupe.add_argument("--month", help="Volitelně omezit jen na měsíc YYYY-MM (výchozí: celý rok od 1. 1.).")
    p_dedupe.add_argument("--from", dest="date_from", help="Od data YYYY-MM-DD.")
    p_dedupe.add_argument("--to", dest="date_to", help="Do data YYYY-MM-DD.")
    p_dedupe.add_argument("--apply", action="store_true", help="Skutečně smazat nalezené duplicity (jinak jen náhled).")

    p_check = sub.add_parser("check-hours", help="Zkontrolovat chybějící hodiny v měsíci proti ideálnímu týdnu.")
    p_check.add_argument("--user", help="ID zaregistrovaného člena týmu.")
    p_check.add_argument("--all", action="store_true", help="Zkontrolovat všechny aktivní členy týmu.")
    p_check.add_argument("--month", help="Měsíc YYYY-MM (výchozí: aktuální měsíc).")
    p_check.add_argument("--include-excel", action="store_true", help="Započítat i živá data ze SharePoint Excelu.")

    p_topup = sub.add_parser("topup", help="Dorovnat chybějící dny v měsíci na minimum podle ideálního týdne.")
    p_topup.add_argument("--user", help="ID zaregistrovaného člena týmu.")
    p_topup.add_argument("--month", help="Měsíc YYYY-MM (výchozí: aktuální měsíc).")
    p_topup.add_argument("--dry-run", action="store_true", help="Pouze simulovat bez zápisu.")
    p_topup.add_argument("--skip-excel", action="store_true", help="Nezapisovat do SharePoint Excelu.")
    p_topup.add_argument("--skip-calendar", action="store_true", help="Nezapisovat do Outlook kalendáře.")

    p_daemon = sub.add_parser("daemon", help="Spustit plánovač pro automatickou denní synchronizaci (tým / single-user).")
    p_daemon.add_argument("--sync-time", help="Čas denního spuštění HH:MM (výchozí z config.json / SYNC_TIME).")
    p_daemon.add_argument("--once", action="store_true", help="Provést synchronizaci ihned jednou a skončit.")

    p_serve = sub.add_parser("serve", help="Spustit webový portál (/enroll), webhooky i denní plánovač (výchozí pro Docker).")
    p_serve.add_argument("--host", help="Bind adresa (výchozí z config.json / WEB_HOST).")
    p_serve.add_argument("--port", type=int, help="Port (výchozí z config.json / WEB_PORT).")
    p_serve.add_argument("--sync-time", help="Čas denního spuštění HH:MM.")
    p_serve.add_argument("--no-scheduler", action="store_true", help="Spustit pouze web bez plánovače.")
    p_serve.add_argument("--no-lan-poller", action="store_true", help="Vypnout periodický LAN ARP/DHCP MAC poller.")
    p_serve.add_argument("--no-mqtt", action="store_true", help="Vypnout MQTT listener.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "apply-config":
            return cmd_apply_config(args)
        cfg = load_config(args.config)
        handlers = {
            "login": cmd_login,
            "enroll": cmd_enroll,
            "enroll-file": cmd_enroll_file,
            "import-plan": cmd_import_plan,
            "import-bookstack-users": cmd_import_bookstack_users,
            "users": cmd_users,
            "ha-discover": cmd_ha_discover,
            "lan-discover": cmd_lan_discover,
            "nfc-scan": cmd_nfc_scan,
            "inspect": cmd_inspect,
            "track": cmd_track,
            "backfill": cmd_backfill,
            "status": cmd_status,
            "sync": cmd_sync,
            "backfill-calendar": cmd_backfill_calendar,
            "dedupe-calendar": cmd_dedupe_calendar,
            "check-hours": cmd_check_hours,
            "topup": cmd_topup,
            "daemon": cmd_daemon,
            "serve": cmd_serve,
        }
        return handlers[args.command](cfg, args)
    except (GraphApiError, HomeAssistantError, ValueError, FileNotFoundError) as exc:
        print(f"CHYBA: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
