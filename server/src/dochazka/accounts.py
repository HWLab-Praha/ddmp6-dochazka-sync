from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import AppConfig
from .ideal_week import list_employee_sheets
from .users import UserProfile, UserRegistry
from .web_auth import AuthAccount, WebAuthStore
from .wireguard import WireGuardProfile, WireGuardStore, normalize_match_key


def _suggest_user_id(account: AuthAccount, matched_user: UserProfile | None) -> str:
    if matched_user is not None:
        return matched_user.user_id
    local = account.email.split("@", 1)[0] if "@" in account.email else account.name
    base = normalize_match_key(local or account.name)
    if "." in base:
        parts = [p for p in base.split(".") if p]
        base = parts[-1] if parts else base
    slug = re.sub(r"[^a-z0-9_-]+", "_", base).strip("_-") or "user"
    if len(slug) < 2:
        slug = slug + "_u"
    return slug[:32]


def _match_attendance_user(account: AuthAccount, users: list[UserProfile]) -> UserProfile | None:
    email_norm = account.email.strip().lower()
    name_key = normalize_match_key(account.name)
    name_first = name_key.split()[0] if name_key else ""
    local_key = normalize_match_key(email_norm.split("@", 1)[0]) if "@" in email_norm else ""
    local_parts = [p for p in re.split(r"[._-]+", local_key) if len(p) >= 2]

    if email_norm:
        for u in users:
            if u.email and u.email.strip().lower() == email_norm:
                return u
    for u in users:
        u_key = normalize_match_key(u.display_name)
        u_first = u_key.split()[0] if u_key else ""
        if name_key and (u_key == name_key or (name_first and u_first == name_first)):
            return u
    for u in users:
        uid_key = normalize_match_key(u.user_id)
        if uid_key and (uid_key == local_key or uid_key in local_parts):
            return u
    return None


def _match_plan_sheet(
    account: AuthAccount,
    matched_user: UserProfile | None,
    shared_sheets: list[str],
) -> str:
    if matched_user is not None and matched_user.worksheet_name:
        return matched_user.worksheet_name
    if not shared_sheets:
        return ""
    email_norm = account.email.strip().lower()
    local_key = normalize_match_key(email_norm.split("@", 1)[0]) if "@" in email_norm else ""
    local_parts = [p for p in re.split(r"[._-]+", local_key) if len(p) >= 3]
    # Prefer surname (last token in first.last@...)
    ordered_tokens = list(reversed(local_parts))
    name_parts = [p for p in normalize_match_key(account.name).split() if len(p) >= 3]
    for p in reversed(name_parts):
        if p not in ordered_tokens:
            ordered_tokens.append(p)

    for tok in ordered_tokens:
        for s in shared_sheets:
            s_key = normalize_match_key(s)
            if s_key == tok:
                return s
    for tok in ordered_tokens:
        for s in shared_sheets:
            s_key = normalize_match_key(s)
            if tok in s_key:
                return s
    return ""


def _m365_status(matched_user: UserProfile | None, registry: UserRegistry, cfg: AppConfig) -> str:
    if matched_user is None:
        return "none"
    if matched_user.auth_mode == "shared":
        return "shared_ok" if registry.has_effective_token(matched_user, cfg) else "shared_missing"
    return "own_ok" if registry.has_token_cache(matched_user.user_id) else "own_missing"


def build_accounts_matrix(
    auth_store: WebAuthStore,
    wg_store: WireGuardStore,
    registry: UserRegistry,
    cfg: AppConfig,
    shared_plan_path: Path | None = None,
) -> dict[str, Any]:
    """Build cross-service account pairing matrix (BookStack <-> WireGuard <-> Docházka <-> M365 <-> Plan)."""
    bs_accounts = auth_store.list_accounts()
    wg_profiles = wg_store.list_profiles()
    users = registry.list_users()

    shared_sheets: list[str] = []
    if shared_plan_path is not None and shared_plan_path.is_file():
        try:
            shared_sheets = list_employee_sheets(shared_plan_path)
        except Exception:  # noqa: BLE001
            shared_sheets = []

    matched_wg_ids: set[str] = set()
    matched_user_ids: set[str] = set()
    rows: list[dict[str, Any]] = []

    wg_paired = 0
    dochazka_enrolled = 0
    m365_connected = 0
    plan_paired = 0

    for acc in bs_accounts:
        wg: WireGuardProfile | None = wg_store.find_for_user(
            email=acc.email,
            display_name=acc.name,
        )
        if wg is not None:
            matched_wg_ids.add(wg.client_id or wg.name)
            wg_paired += 1

        u: UserProfile | None = _match_attendance_user(acc, users)
        if u is not None:
            matched_user_ids.add(u.user_id)
            dochazka_enrolled += 1

        m365 = _m365_status(u, registry, cfg)
        if m365 in ("own_ok", "shared_ok"):
            m365_connected += 1

        sheet_name = _match_plan_sheet(acc, u, shared_sheets)
        if sheet_name:
            plan_paired += 1

        weekly_target: float | None = None
        if u is not None and isinstance(u.ideal_week, dict):
            raw_w = u.ideal_week.get("weekly_hours_target")
            if raw_w is not None:
                try:
                    weekly_target = float(raw_w)
                except (TypeError, ValueError):
                    weekly_target = None

        rows.append(
            {
                "name": acc.name,
                "email": acc.email,
                "is_admin": acc.is_admin,
                "wg": (
                    {
                        "client_id": wg.client_id,
                        "name": wg.name,
                        "address": wg.address,
                        "enabled": wg.enabled,
                    }
                    if wg is not None
                    else None
                ),
                "user": (
                    {
                        "user_id": u.user_id,
                        "display_name": u.display_name,
                        "source": u.source,
                        "enabled": u.enabled,
                        "auth_mode": u.auth_mode,
                        "ha_entity_id": u.ha_entity_id,
                        "worksheet_name": u.worksheet_name,
                        "weekly_hours_target": weekly_target,
                    }
                    if u is not None
                    else None
                ),
                "m365_status": m365,
                "plan_sheet": sheet_name,
                "suggested_user_id": _suggest_user_id(acc, u),
            }
        )

    orphan_wg = [
        {"client_id": p.client_id, "name": p.name, "email": p.email, "address": p.address, "enabled": p.enabled}
        for p in wg_profiles
        if (p.client_id or p.name) not in matched_wg_ids
    ]
    orphan_users = [
        {"user_id": u.user_id, "display_name": u.display_name, "email": u.email, "worksheet_name": u.worksheet_name}
        for u in users
        if u.user_id not in matched_user_ids
    ]

    return {
        "rows": rows,
        "orphan_wg": orphan_wg,
        "orphan_users": orphan_users,
        "summary": {
            "bookstack_total": len(bs_accounts),
            "bookstack_admins": sum(1 for a in bs_accounts if a.is_admin),
            "wg_paired": wg_paired,
            "wg_total": len(wg_profiles),
            "dochazka_enrolled": dochazka_enrolled,
            "m365_connected": m365_connected,
            "plan_sheets_total": len(shared_sheets),
            "plan_paired": plan_paired,
        },
    }
