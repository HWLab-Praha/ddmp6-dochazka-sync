from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .config import (
    VALID_SOURCES,
    AppConfig,
    SiteConfig,
    load_config,
    normalize_bonus_items,
    parse_site_config,
    resolve_bonus_hours,
    site_config_to_dict,
)
from .ideal_week import parse_ideal_week_xlsx_bytes
from .presence import parse_mac_list, parse_tag_list
from .users import UserProfile, UserRegistry, generate_webhook_token, validate_user_id

_CONFIG_SECTIONS = frozenset(
    {
        "source",
        "auth",
        "home_assistant",
        "scheduler",
        "wifi",
        "hours",
        "excel",
        "calendar",
        "storage",
        "team",
        "presence",
    }
)
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    _chmod_private(tmp)
    os.replace(tmp, path)
    _chmod_private(path)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = val
    return result


def _split_str_list(raw: Any, fallback: list[str]) -> list[str]:
    if isinstance(raw, list):
        items = [str(s).strip() for s in raw if str(s).strip()]
        return items or list(fallback)
    if isinstance(raw, str) and raw.strip():
        items = [s.strip() for s in raw.split(",") if s.strip()]
        return items or list(fallback)
    return list(fallback)


def save_site_config_file(raw: dict[str, Any], site_config_path: Path) -> SiteConfig:
    if not isinstance(raw, dict):
        raise ValueError("Soubor site_config.json musí obsahovat JSON objekt.")
    site = parse_site_config(raw)
    _write_text_atomic(
        site_config_path,
        json.dumps(site_config_to_dict(site), ensure_ascii=False, indent=2) + "\n",
    )
    return site


def _enroll_single_user(
    raw: dict[str, Any],
    base_cfg: AppConfig,
    registry: UserRegistry,
    shared_plan_path: Path | None = None,
) -> UserProfile:
    if not isinstance(raw, dict):
        raise ValueError("Záznam uživatele musí být JSON objekt.")

    user_id = validate_user_id(str(raw.get("user_id", "")))
    existing = registry.get_user(user_id)
    emp_raw = str(raw.get("employment_type", existing.employment_type if existing else "hpp")).strip().lower()
    employment_type = emp_raw if emp_raw in ("hpp", "dpp") else "hpp"
    worksheet_name = str(raw.get("worksheet_name", "")).strip()
    if not worksheet_name and employment_type != "dpp":
        raise ValueError(f"Uživatel '{user_id}': chybí povinné pole 'worksheet_name'.")

    raw_source = str(raw.get("source") or base_cfg.source or "home_assistant").strip().lower()
    if base_cfg.team.allowed_sources and raw_source not in base_cfg.team.allowed_sources:
        source = base_cfg.team.allowed_sources[0]
    elif raw_source not in VALID_SOURCES or raw_source == "windows_wifi":
        source = base_cfg.team.allowed_sources[0] if base_cfg.team.allowed_sources else "home_assistant"
    else:
        source = raw_source

    auth_mode = str(raw.get("auth_mode") or "own").strip().lower()
    if auth_mode not in ("own", "shared"):
        auth_mode = "own"
    if auth_mode == "shared" and not base_cfg.team.shared_auth_user_id:
        auth_mode = "own"

    ha_entity_id = str(raw.get("ha_entity_id") if "ha_entity_id" in raw else (existing.ha_entity_id if existing else "")).strip()
    ssids = _split_str_list(raw.get("wifi_ssids"), existing.wifi_ssids if existing else base_cfg.wifi.ssids)
    ha_states = _split_str_list(
        raw.get("ha_active_states"),
        existing.ha_active_states if existing else base_cfg.presence.ha_active_states,
    )

    if "mac_addresses" in raw and raw.get("mac_addresses"):
        mac_addresses = parse_mac_list(raw.get("mac_addresses"))
    else:
        mac_addresses = list(existing.mac_addresses) if existing else []

    if "nfc_tags" in raw and raw.get("nfc_tags"):
        nfc_tags = parse_tag_list(raw.get("nfc_tags"))
    else:
        nfc_tags = list(existing.nfc_tags) if existing else []

    if "bonus_items" in raw:
        bonus_items = normalize_bonus_items(raw.get("bonus_items"))
    elif "bonus_hours" in raw:
        bonus_items = []
    elif existing is not None:
        bonus_items = list(existing.bonus_items)
    else:
        bonus_items = list(base_cfg.hours.bonus_items)
    raw_bonus_hours = raw.get("bonus_hours", existing.bonus_hours if existing else base_cfg.hours.bonus_hours)
    bonus_hours = resolve_bonus_hours(raw_bonus_hours, bonus_items)
    max_hours = int(raw.get("max_hours_per_day", existing.max_hours_per_day if existing else base_cfg.hours.max_hours_per_day))

    ideal_week_obj: dict[str, Any] | None = None
    if isinstance(raw.get("ideal_week"), dict):
        ideal_week_obj = raw["ideal_week"]
    elif shared_plan_path is not None and shared_plan_path.is_file():
        try:
            ideal_week_obj = parse_ideal_week_xlsx_bytes(shared_plan_path.read_bytes(), worksheet_name)
        except ValueError:
            ideal_week_obj = None
    if ideal_week_obj is None and existing is not None:
        ideal_week_obj = existing.ideal_week

    raw_token = str(raw.get("webhook_token") or "").strip()
    webhook_token = raw_token or (existing.webhook_token if existing else generate_webhook_token())

    if "calendar_enabled" in raw:
        cal_enabled = bool(raw.get("calendar_enabled"))
    else:
        cal_enabled = existing.calendar_enabled if existing else base_cfg.calendar.enabled
    if auth_mode == "shared":
        cal_enabled = False

    profile = UserProfile(
        user_id=user_id,
        display_name=str(raw.get("display_name") or (existing.display_name if existing else "")).strip(),
        email=str(raw.get("email") or (existing.email if existing else "")).strip(),
        enabled=bool(raw.get("enabled", existing.enabled if existing else True)),
        source=source,
        ha_entity_id=ha_entity_id,
        webhook_token=webhook_token,
        worksheet_name=worksheet_name,
        wifi_ssids=ssids,
        bonus_hours=max(0.0, bonus_hours),
        bonus_items=bonus_items,
        max_hours_per_day=max(1, max_hours),
        skip_weekends_and_holidays=bool(
            raw.get(
                "skip_weekends_and_holidays",
                existing.skip_weekends_and_holidays if existing else base_cfg.hours.skip_weekends_and_holidays,
            )
        ),
        bonus_on_non_working_days=bool(
            raw.get(
                "bonus_on_non_working_days",
                existing.bonus_on_non_working_days if existing else base_cfg.hours.bonus_on_non_working_days,
            )
        ),
        calendar_enabled=cal_enabled,
        calendar_subject=str(
            raw.get("calendar_subject") or (existing.calendar_subject if existing else base_cfg.calendar.subject)
        ).strip()
        or base_cfg.calendar.subject,
        ideal_week=ideal_week_obj,
        mac_addresses=mac_addresses,
        nfc_tags=nfc_tags,
        ha_active_states=ha_states,
        auth_mode=auth_mode,
        employment_type=employment_type,
    )
    saved = registry.save_user(profile)
    _chmod_private(registry.profile_path(saved.user_id))
    return saved


def enroll_users_from_payload(
    payload: dict[str, Any],
    base_cfg: AppConfig,
    registry: UserRegistry,
    shared_plan_path: Path | None = None,
    allow_batch: bool = True,
) -> list[UserProfile]:
    if not isinstance(payload, dict):
        raise ValueError("Konfigurační soubor musí obsahovat JSON objekt.")

    plan_path = shared_plan_path if shared_plan_path is not None else base_cfg.team.shared_plan_path

    if isinstance(payload.get("users"), list):
        if not allow_batch:
            raise PermissionError("Hromadný import více uživatelů je povolen pouze administrátorovi.")
        entries = payload["users"]
        if not entries:
            raise ValueError("Pole 'users' je prázdné.")
        return [_enroll_single_user(item, base_cfg, registry, shared_plan_path=plan_path) for item in entries]

    if isinstance(payload.get("user"), dict):
        return [_enroll_single_user(payload["user"], base_cfg, registry, shared_plan_path=plan_path)]

    return [_enroll_single_user(payload, base_cfg, registry, shared_plan_path=plan_path)]


def _format_env_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    text = str(val)
    if any(ch in text for ch in ("\n", "\r")):
        raise ValueError("Hodnota proměnné v .env nesmí obsahovat nový řádek.")
    return text


def _merge_env_file(env_path: Path, updates: dict[str, Any]) -> list[str]:
    clean_updates: dict[str, str] = {}
    for k, v in updates.items():
        key = str(k).strip()
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"Neplatný název proměnné prostředí: {key!r}")
        clean_updates[key] = _format_env_value(v)

    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    seen: set[str] = set()
    out_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in clean_updates:
                out_lines.append(f"{key}={clean_updates[key]}")
                seen.add(key)
                continue
        out_lines.append(line)

    for key, val in clean_updates.items():
        if key not in seen:
            out_lines.append(f"{key}={val}")

    _write_text_atomic(env_path, "\n".join(out_lines) + "\n")
    return sorted(clean_updates.keys())


def apply_setup_bundle(
    bundle: dict[str, Any],
    config_path: Path,
    site_config_path: Path,
    env_path: Path | None = None,
    registry: UserRegistry | None = None,
    shared_plan_path: Path | None = None,
) -> dict[str, Any]:
    if not isinstance(bundle, dict):
        raise ValueError("Setup bundle musí být JSON objekt.")

    config_updated = False
    env_keys: list[str] = []
    site_updated = False
    enrolled_users: list[str] = []

    config_override: dict[str, Any] = {}
    if isinstance(bundle.get("config"), dict):
        config_override = dict(bundle["config"])
    else:
        for sec in _CONFIG_SECTIONS:
            if sec in bundle:
                config_override[sec] = bundle[sec]

    if config_override:
        base_raw: dict[str, Any] = {}
        if config_path.is_file():
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base_raw = loaded
        else:
            example_path = config_path.parent / "config.example.json"
            if example_path.is_file():
                loaded = json.loads(example_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    base_raw = loaded
        merged = _deep_merge(base_raw, config_override)
        _write_text_atomic(config_path, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
        config_updated = True

    if isinstance(bundle.get("env"), dict) and bundle["env"]:
        target_env = env_path if env_path is not None else (config_path.parent / ".env")
        env_keys = _merge_env_file(target_env, bundle["env"])

    if isinstance(bundle.get("site"), dict):
        save_site_config_file(bundle["site"], site_config_path)
        site_updated = True

    has_users = isinstance(bundle.get("users"), list) or isinstance(bundle.get("user"), dict)
    if has_users and config_path.is_file():
        cfg = load_config(config_path)
        # Apply explicit env overrides from the bundle in-memory when enrolling users immediately
        env_map = bundle.get("env") if isinstance(bundle.get("env"), dict) else {}
        if "SHARED_AUTH_USER_ID" in env_map and str(env_map["SHARED_AUTH_USER_ID"]).strip():
            cfg.team.shared_auth_user_id = str(env_map["SHARED_AUTH_USER_ID"]).strip().lower()
        if "ALLOWED_SOURCES" in env_map and str(env_map["ALLOWED_SOURCES"]).strip():
            raw_allowed = [s.strip().lower() for s in re.split(r"[,;\s]+", str(env_map["ALLOWED_SOURCES"])) if s.strip()]
            cfg.team.allowed_sources = [s for s in raw_allowed if s in VALID_SOURCES]
        target_registry = registry if registry is not None else UserRegistry(cfg.team.users_dir)
        plan_path = shared_plan_path if shared_plan_path is not None else cfg.team.shared_plan_path
        users = enroll_users_from_payload(bundle, cfg, target_registry, shared_plan_path=plan_path, allow_batch=True)
        enrolled_users = [u.user_id for u in users]

    return {
        "config_updated": config_updated,
        "env_keys": env_keys,
        "site_updated": site_updated,
        "enrolled_users": enrolled_users,
    }
