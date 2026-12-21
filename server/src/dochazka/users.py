from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import VALID_SOURCES, AppConfig, normalize_bonus_items, normalize_employment_type, resolve_bonus_hours
from .presence import parse_mac_list, parse_tag_list
from .wireguard import normalize_match_key

USER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")


def validate_user_id(user_id: str) -> str:
    cleaned = user_id.strip().lower()
    if not USER_ID_RE.match(cleaned):
        raise ValueError(
            f"Neplatné uživatelské ID '{user_id}'. "
            "Povolené jsou jen malá písmena (a-z), číslice (0-9), pomlčka (-) a podtržítko (_), délka 2–32 znaků."
        )
    return cleaned


def generate_webhook_token() -> str:
    return secrets.token_hex(24)


@dataclass
class UserProfile:
    user_id: str
    worksheet_name: str
    source: str = "home_assistant"
    display_name: str = ""
    email: str = ""
    enabled: bool = True
    enrolled_at: str = field(default_factory=lambda: datetime.now().replace(microsecond=0).isoformat())
    ha_entity_id: str = ""
    webhook_token: str = field(default_factory=generate_webhook_token)
    wifi_ssids: list[str] = field(default_factory=lambda: ["work-wifi"])
    bonus_hours: float = 3.0
    bonus_items: list[dict[str, Any]] = field(default_factory=list)
    max_hours_per_day: int = 12
    skip_weekends_and_holidays: bool = True
    bonus_on_non_working_days: bool = True
    calendar_enabled: bool = True
    calendar_subject: str = "Práce"
    ideal_week: dict[str, Any] | None = None
    mac_addresses: list[str] = field(default_factory=list)
    nfc_tags: list[str] = field(default_factory=list)
    ha_active_states: list[str] = field(default_factory=lambda: ["home", "on"])
    auth_mode: str = "own"  # "own" | "shared"
    employment_type: str = "hpp"  # "hpp" | "dpp"

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "display_name": self.display_name,
            "email": self.email,
            "enabled": bool(self.enabled),
            "enrolled_at": self.enrolled_at,
            "source": self.source,
            "ha_entity_id": self.ha_entity_id,
            "webhook_token": self.webhook_token,
            "worksheet_name": self.worksheet_name,
            "wifi_ssids": list(self.wifi_ssids),
            "bonus_hours": float(self.bonus_hours),
            "bonus_items": list(self.bonus_items),
            "max_hours_per_day": int(self.max_hours_per_day),
            "skip_weekends_and_holidays": bool(self.skip_weekends_and_holidays),
            "bonus_on_non_working_days": bool(self.bonus_on_non_working_days),
            "calendar_enabled": bool(self.calendar_enabled),
            "calendar_subject": self.calendar_subject,
            "ideal_week": self.ideal_week,
            "mac_addresses": list(self.mac_addresses),
            "nfc_tags": list(self.nfc_tags),
            "ha_active_states": list(self.ha_active_states),
            "auth_mode": self.auth_mode if self.auth_mode in ("own", "shared") else "own",
            "employment_type": normalize_employment_type(self.employment_type),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UserProfile:
        user_id = validate_user_id(str(data.get("user_id", "")))
        source = str(data.get("source", "home_assistant")).strip().lower()
        if source not in VALID_SOURCES:
            source = "home_assistant"
        ssids_raw = data.get("wifi_ssids")
        if isinstance(ssids_raw, list):
            ssids = [str(s).strip() for s in ssids_raw if str(s).strip()] or ["work-wifi"]
        else:
            ssids = ["work-wifi"]
        macs_raw = data.get("mac_addresses")
        try:
            macs = parse_mac_list(macs_raw) if macs_raw else []
        except ValueError:
            macs = []
        tags_raw = data.get("nfc_tags")
        try:
            tags = parse_tag_list(tags_raw) if tags_raw else []
        except ValueError:
            tags = []
        states_raw = data.get("ha_active_states")
        if isinstance(states_raw, list):
            ha_states = [str(s).strip() for s in states_raw if str(s).strip()] or ["home", "on"]
        else:
            ha_states = ["home", "on"]
        raw_bonus_items = data.get("bonus_items")
        try:
            bonus_items = normalize_bonus_items(raw_bonus_items)
        except ValueError:
            bonus_items = []
        if bonus_items:
            bonus_hours = resolve_bonus_hours(data.get("bonus_hours"), bonus_items)
        else:
            bonus_hours = max(0.0, float(data.get("bonus_hours", 3.0)))
        return cls(
            user_id=user_id,
            display_name=str(data.get("display_name", "")).strip(),
            email=str(data.get("email", "")).strip(),
            enabled=bool(data.get("enabled", True)),
            enrolled_at=str(data.get("enrolled_at") or datetime.now().replace(microsecond=0).isoformat()),
            source=source,
            ha_entity_id=str(data.get("ha_entity_id", "")).strip(),
            webhook_token=str(data.get("webhook_token") or generate_webhook_token()),
            worksheet_name=str(data.get("worksheet_name", "")).strip(),
            wifi_ssids=ssids,
            bonus_hours=bonus_hours,
            bonus_items=bonus_items,
            max_hours_per_day=int(data.get("max_hours_per_day", 12)),
            skip_weekends_and_holidays=bool(data.get("skip_weekends_and_holidays", True)),
            bonus_on_non_working_days=bool(data.get("bonus_on_non_working_days", True)),
            calendar_enabled=bool(data.get("calendar_enabled", True)),
            calendar_subject=str(data.get("calendar_subject", "Práce")).strip() or "Práce",
            ideal_week=data.get("ideal_week") if isinstance(data.get("ideal_week"), dict) else None,
            mac_addresses=macs,
            nfc_tags=tags,
            ha_active_states=ha_states,
            auth_mode=str(data.get("auth_mode", "own")).strip().lower() if str(data.get("auth_mode", "own")).strip().lower() in ("own", "shared") else "own",
            employment_type=normalize_employment_type(data.get("employment_type"), default="hpp"),
        )


class UserRegistry:
    def __init__(self, users_dir: Path) -> None:
        self.users_dir = users_dir

    def user_dir(self, user_id: str) -> Path:
        safe_id = validate_user_id(user_id)
        return self.users_dir / safe_id

    def profile_path(self, user_id: str) -> Path:
        return self.user_dir(user_id) / "profile.json"

    def user_token_cache_path(self, user_id: str) -> Path:
        return self.user_dir(user_id) / "msal_token_cache.bin"

    def user_log_path(self, user_id: str) -> Path:
        return self.user_dir(user_id) / "attendance_log.json"

    def has_token_cache(self, user_id: str) -> bool:
        path = self.user_token_cache_path(user_id)
        return path.is_file() and path.stat().st_size > 0

    def has_effective_token(self, profile: UserProfile, base_cfg: AppConfig) -> bool:
        if profile.auth_mode == "shared":
            if base_cfg.team.shared_auth_user_id:
                return self.has_token_cache(base_cfg.team.shared_auth_user_id)
            p = base_cfg.auth.token_cache_path
            return p.is_file() and p.stat().st_size > 0
        return self.has_token_cache(profile.user_id)

    def get_user(self, user_id: str) -> UserProfile | None:
        path = self.profile_path(user_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return UserProfile.from_dict(data)

    def list_users(self, enabled_only: bool = False) -> list[UserProfile]:
        if not self.users_dir.is_dir():
            return []
        users: list[UserProfile] = []
        for entry in sorted(self.users_dir.iterdir()):
            if not entry.is_dir():
                continue
            profile_file = entry / "profile.json"
            if not profile_file.is_file():
                continue
            try:
                data = json.loads(profile_file.read_text(encoding="utf-8"))
                profile = UserProfile.from_dict(data)
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if enabled_only and not profile.enabled:
                continue
            users.append(profile)
        return users

    def save_user(self, profile: UserProfile) -> UserProfile:
        safe_id = validate_user_id(profile.user_id)
        profile.user_id = safe_id
        if profile.employment_type != "dpp" and not profile.worksheet_name.strip():
            raise ValueError("Název listu v Excelu (worksheet_name) nesmí být prázdný.")
        if profile.source not in VALID_SOURCES:
            raise ValueError(f"Neplatný zdroj docházky: {profile.source!r}")
        if not profile.webhook_token:
            profile.webhook_token = generate_webhook_token()

        target_dir = self.user_dir(safe_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        path = self.profile_path(safe_id)
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(profile.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
        return profile

    def set_enabled(self, user_id: str, enabled: bool) -> UserProfile:
        profile = self.get_user(user_id)
        if profile is None:
            raise FileNotFoundError(f"Uživatel '{user_id}' neexistuje.")
        profile.enabled = bool(enabled)
        return self.save_user(profile)

    def delete_user(self, user_id: str) -> bool:
        target_dir = self.user_dir(user_id)
        if not target_dir.is_dir():
            return False
        shutil.rmtree(target_dir)
        return True

    def find_worksheet_conflicts(self, worksheet_name: str, exclude_user_id: str = "") -> list[UserProfile]:
        target_key = normalize_match_key(worksheet_name)
        if not target_key:
            return []
        excl = exclude_user_id.strip().lower()
        conflicts: list[UserProfile] = []
        for u in self.list_users(enabled_only=True):
            if excl and u.user_id == excl:
                continue
            if normalize_match_key(u.worksheet_name) == target_key:
                conflicts.append(u)
        return conflicts


def build_user_config(base_cfg: AppConfig, profile: UserProfile, registry: UserRegistry) -> AppConfig:
    is_shared = profile.auth_mode == "shared"
    if is_shared:
        shared_uid = base_cfg.team.shared_auth_user_id
        token_cache = (
            registry.user_token_cache_path(shared_uid)
            if shared_uid
            else base_cfg.auth.token_cache_path
        )
        # Never write a colleague's delegated entry into the shared admin's personal Outlook calendar
        cal_enabled = False
    else:
        token_cache = registry.user_token_cache_path(profile.user_id)
        cal_enabled = profile.calendar_enabled

    return replace(
        base_cfg,
        source=profile.source,
        auth=replace(
            base_cfg.auth,
            token_cache_path=token_cache,
        ),
        home_assistant=replace(
            base_cfg.home_assistant,
            entity_id=profile.ha_entity_id,
        ),
        wifi=replace(
            base_cfg.wifi,
            ssids=list(profile.wifi_ssids) if profile.wifi_ssids else list(base_cfg.wifi.ssids),
        ),
        hours=replace(
            base_cfg.hours,
            bonus_hours=profile.bonus_hours,
            bonus_items=list(profile.bonus_items),
            max_hours_per_day=profile.max_hours_per_day,
            skip_weekends_and_holidays=profile.skip_weekends_and_holidays,
            bonus_on_non_working_days=profile.bonus_on_non_working_days,
        ),
        excel=replace(
            base_cfg.excel,
            worksheet_name=profile.worksheet_name,
        ),
        calendar=replace(
            base_cfg.calendar,
            enabled=cal_enabled,
            subject=profile.calendar_subject or base_cfg.calendar.subject,
        ),
        storage=replace(
            base_cfg.storage,
            log_path=registry.user_log_path(profile.user_id),
        ),
    )
