from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .config import AppConfig, normalize_employment_type
from .ideal_week import list_employee_sheets
from .users import UserProfile, UserRegistry
from .web_auth import AuthAccount, WebAuthStore
from .wireguard import WireGuardProfile, WireGuardStatusStore, WireGuardStore, normalize_match_key


class AccountMetaStore:
    """Private JSON store for persistent per-account metadata (manual HPP/DPP overrides)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"employment_types": {}}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"employment_types": {}}
        if not isinstance(raw, dict):
            return {"employment_types": {}}
        emp = raw.get("employment_types")
        if not isinstance(emp, dict):
            raw["employment_types"] = {}
        return raw

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def get_employment_types(self) -> dict[str, str]:
        emp = self._load().get("employment_types", {})
        out: dict[str, str] = {}
        for k, v in emp.items():
            key = str(k).strip().lower()
            val = str(v).strip().lower()
            if key and val in ("hpp", "dpp"):
                out[key] = val
        return out

    def get_employment_type(self, email: str) -> str | None:
        key = (email or "").strip().lower()
        if not key:
            return None
        return self.get_employment_types().get(key)

    def set_employment_type(self, email: str, employment_type: str | None) -> None:
        key = (email or "").strip().lower()
        if not key:
            raise ValueError("E-mail účtu je povinný.")
        data = self._load()
        emp: dict[str, str] = {
            str(k).strip().lower(): str(v).strip().lower()
            for k, v in (data.get("employment_types") or {}).items()
            if str(k).strip() and str(v).strip().lower() in ("hpp", "dpp")
        }
        if employment_type is None or str(employment_type).strip().lower() in ("", "auto"):
            emp.pop(key, None)
        else:
            emp[key] = normalize_employment_type(employment_type)
        data["employment_types"] = dict(sorted(emp.items()))
        self._save(data)


def _emails_compatible(email_a: str, email_b: str) -> bool:
    """Return True if emails are identical, share the exact normalized local-part (e.g. org.cz vs org.eu), or one is empty."""
    a = (email_a or "").strip().lower()
    b = (email_b or "").strip().lower()
    if not a or not b or a == b:
        return True
    if "@" in a and "@" in b:
        local_a = normalize_match_key(a.split("@", 1)[0])
        local_b = normalize_match_key(b.split("@", 1)[0])
        if local_a and local_a == local_b:
            return True
    return False


def _emails_same_local(email_a: str, email_b: str) -> bool:
    a = (email_a or "").strip().lower()
    b = (email_b or "").strip().lower()
    if not a or not b or "@" not in a or "@" not in b:
        return False
    local_a = normalize_match_key(a.split("@", 1)[0])
    local_b = normalize_match_key(b.split("@", 1)[0])
    return bool(local_a and local_a == local_b)


def _surname_token(account: AuthAccount) -> str:
    email_norm = account.email.strip().lower()
    if "@" in email_norm:
        local = normalize_match_key(email_norm.split("@", 1)[0])
        parts = [p for p in re.split(r"[._-]+", local) if len(p) >= 2]
        if len(parts) >= 2:
            return parts[-1]
    name_parts = [p for p in normalize_match_key(account.name).split() if len(p) >= 2]
    return name_parts[-1] if name_parts else ""


def _full_local_slug(account: AuthAccount) -> str:
    email_norm = account.email.strip().lower()
    raw = email_norm.split("@", 1)[0] if "@" in email_norm else account.name
    base = normalize_match_key(raw)
    slug = re.sub(r"[^a-z0-9_-]+", "_", base).strip("_-") or "user"
    if len(slug) < 2:
        slug = slug + "_u"
    return slug[:32]


def _suggest_user_id(
    account: AuthAccount,
    matched_user: UserProfile | None,
    duplicate_surnames: set[str] | None = None,
    existing_users: list[UserProfile] | None = None,
) -> str:
    if matched_user is not None:
        return matched_user.user_id
    dup = duplicate_surnames or set()
    email_norm = account.email.strip().lower()
    local = email_norm.split("@", 1)[0] if "@" in email_norm else account.name
    base = normalize_match_key(local or account.name)
    parts = [p for p in re.split(r"[._-]+", base) if p]
    if len(parts) >= 2:
        surname = parts[-1]
        collision = surname in dup
        if not collision and existing_users:
            for u in existing_users:
                if u.user_id == surname and (not u.email or u.email.strip().lower() != email_norm):
                    collision = True
                    break
        if collision:
            return _full_local_slug(account)
        slug = re.sub(r"[^a-z0-9_-]+", "_", surname).strip("_-") or "user"
    else:
        slug = re.sub(r"[^a-z0-9_-]+", "_", base).strip("_-") or "user"
    if len(slug) < 2:
        slug = slug + "_u"
    return slug[:32]


def _match_attendance_user(
    account: AuthAccount,
    users: list[UserProfile],
    used_user_ids: set[str] | None = None,
    duplicate_surnames: set[str] | None = None,
) -> UserProfile | None:
    email_norm = account.email.strip().lower()
    name_key = normalize_match_key(account.name)
    local_slug = _full_local_slug(account)
    surname = _surname_token(account)
    used = used_user_ids or set()
    dup = duplicate_surnames or set()

    eligible = [
        u
        for u in users
        if u.user_id not in used and _emails_compatible(email_norm, u.email)
    ]

    # 1. Exact email match
    if email_norm:
        for u in eligible:
            if u.email and u.email.strip().lower() == email_norm:
                return u

    # 2. Same normalized email local-part across org domains (e.g. first.last@org.cz <-> first.last@org.eu)
    if email_norm and "@" in email_norm:
        for u in eligible:
            if u.email and _emails_same_local(email_norm, u.email):
                return u

    # 3. Exact full display name match (when emails are compatible)
    if name_key and len(name_key.split()) >= 2:
        for u in eligible:
            if normalize_match_key(u.display_name) == name_key:
                return u

    # 4. Exact full local slug match (e.g. jan_novak)
    for u in eligible:
        if normalize_match_key(u.user_id) == local_slug:
            return u

    # 5. Unique surname user_id match (never match shared surnames!)
    if surname and surname not in dup:
        for u in eligible:
            if normalize_match_key(u.user_id) == surname:
                return u

    return None


def _match_plan_sheets_for_account(
    account: AuthAccount,
    matched_user: UserProfile | None,
    shared_sheets: list[str],
    duplicate_surnames: set[str] | None = None,
) -> tuple[str, bool, list[str]]:
    if matched_user is not None and matched_user.worksheet_name:
        return matched_user.worksheet_name, False, [matched_user.worksheet_name]
    if not shared_sheets:
        return "", False, []

    dup = duplicate_surnames or set()
    email_norm = account.email.strip().lower()
    local_key = normalize_match_key(email_norm.split("@", 1)[0]) if "@" in email_norm else ""
    local_parts = [p for p in re.split(r"[._-]+", local_key) if len(p) >= 3]
    name_parts = [p for p in normalize_match_key(account.name).split() if len(p) >= 3]
    surname = _surname_token(account)

    distinguishing: list[str] = []
    for tok in local_parts + name_parts:
        if tok and tok != surname and tok not in distinguishing:
            distinguishing.append(tok)

    # Collect all candidate sheets matching surname (exact or token/substring)
    candidates: list[str] = []
    if surname:
        for s in shared_sheets:
            s_key = normalize_match_key(s)
            s_tokens = [t for t in re.split(r"[\s._-]+", s_key) if t]
            if s_key == surname or surname in s_tokens or surname in s_key:
                candidates.append(s)

    if not candidates:
        # Fallback for single-token accounts without surname match (exact match only)
        ordered = list(reversed(local_parts)) + [p for p in reversed(name_parts) if p not in local_parts]
        for tok in ordered:
            for s in shared_sheets:
                if normalize_match_key(s) == tok:
                    return s, False, [s]
        return "", False, []

    if len(candidates) == 1 and surname not in dup:
        return candidates[0], False, candidates

    # Try distinguishing tokens (first name, middle name) to disambiguate
    for tok in distinguishing:
        hits = [s for s in candidates if tok in normalize_match_key(s)]
        if len(hits) == 1:
            return hits[0], False, candidates

    return "", True, candidates


def _match_plan_sheet(
    account: AuthAccount,
    matched_user: UserProfile | None,
    shared_sheets: list[str],
) -> str:
    sheet, _amb, _cands = _match_plan_sheets_for_account(account, matched_user, shared_sheets)
    return sheet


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
    wg_status_store: WireGuardStatusStore | None = None,
    account_meta_store: AccountMetaStore | None = None,
    hidden_emails: set[str] | None = None,
) -> dict[str, Any]:
    """Build cross-service account pairing matrix (BookStack <-> WireGuard <-> Docházka <-> M365 <-> Plan)."""
    all_bs_accounts = auth_store.list_accounts()
    hidden = (
        {e.strip().lower() for e in hidden_emails if e.strip()}
        if hidden_emails is not None
        else {e.strip().lower() for e in (cfg.team.hidden_account_emails or []) if e.strip()}
    )
    bs_accounts = [acc for acc in all_bs_accounts if acc.email.strip().lower() not in hidden]
    hidden_count = len(all_bs_accounts) - len(bs_accounts)
    emp_overrides = account_meta_store.get_employment_types() if account_meta_store is not None else {}

    wg_profiles = wg_store.list_profiles()
    wg_status_available = bool(wg_status_store is not None and wg_status_store.is_available())
    wg_statuses = wg_status_store.get_all() if wg_status_available and wg_status_store is not None else {}
    users = registry.list_users()

    surname_counts: dict[str, int] = {}
    for acc in bs_accounts:
        s_tok = _surname_token(acc)
        if s_tok:
            surname_counts[s_tok] = surname_counts.get(s_tok, 0) + 1
    duplicate_surnames = {k for k, v in surname_counts.items() if v > 1}

    ws_groups: dict[str, list[UserProfile]] = {}
    for u in users:
        key = normalize_match_key(u.worksheet_name)
        if key:
            ws_groups.setdefault(key, []).append(u)
    worksheet_conflicts = [
        {"worksheet": grp[0].worksheet_name, "users": [u.user_id for u in grp]}
        for grp in ws_groups.values()
        if len(grp) > 1
    ]
    conflict_user_ids = {uid for item in worksheet_conflicts for uid in item["users"]}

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
    wg_active = 0
    dochazka_enrolled = 0
    m365_connected = 0
    plan_paired = 0
    ambiguous_plans = 0
    hpp_total = 0
    dpp_total = 0
    hpp_enrolled = 0
    hpp_m365_connected = 0
    hpp_plan_paired = 0
    hpp_wg_paired = 0
    hpp_wg_active = 0

    for acc in bs_accounts:
        wg: WireGuardProfile | None = wg_store.find_for_user(
            email=acc.email,
            display_name=acc.name,
        )
        if wg is not None:
            matched_wg_ids.add(wg.client_id or wg.name)
            wg_paired += 1
        wg_ip_key = wg.address.split("/", 1)[0].strip() if wg is not None else ""
        wg_st = wg_statuses.get(wg_ip_key) if wg_ip_key else None
        if wg is not None and wg_st is not None and wg_st.has_connected:
            wg_active += 1

        u: UserProfile | None = _match_attendance_user(
            acc,
            users,
            used_user_ids=matched_user_ids,
            duplicate_surnames=duplicate_surnames,
        )
        if u is not None:
            matched_user_ids.add(u.user_id)
            dochazka_enrolled += 1

        m365 = _m365_status(u, registry, cfg)
        if m365 in ("own_ok", "shared_ok"):
            m365_connected += 1

        sheet_name, plan_ambiguous, plan_candidates = _match_plan_sheets_for_account(
            acc,
            u,
            shared_sheets,
            duplicate_surnames=duplicate_surnames,
        )
        if sheet_name:
            plan_paired += 1
        if plan_ambiguous:
            ambiguous_plans += 1

        email_norm = acc.email.strip().lower()
        if email_norm in emp_overrides:
            emp_type = emp_overrides[email_norm]
            emp_source = "manual"
        elif u is not None and u.employment_type == "dpp":
            emp_type = "dpp"
            emp_source = "manual"
        elif shared_sheets:
            has_plan_hint = bool(sheet_name) or bool(plan_ambiguous and plan_candidates) or (
                u is not None and isinstance(u.ideal_week, dict)
            )
            emp_type = "hpp" if has_plan_hint else "dpp"
            emp_source = "auto"
        else:
            emp_type = u.employment_type if u is not None else "hpp"
            emp_source = "auto"

        if emp_type == "dpp":
            dpp_total += 1
        else:
            hpp_total += 1
            if wg is not None:
                hpp_wg_paired += 1
                if wg_st is not None and wg_st.has_connected:
                    hpp_wg_active += 1
            if u is not None:
                hpp_enrolled += 1
            if m365 in ("own_ok", "shared_ok"):
                hpp_m365_connected += 1
            if sheet_name:
                hpp_plan_paired += 1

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
                        "status_known": wg_status_available,
                        "connected_now": bool(wg_st.connected_now) if wg_st is not None else False,
                        "has_connected": bool(wg_st.has_connected) if wg_st is not None else False,
                        "last_seen_at": wg_st.last_seen_at if wg_st is not None else "",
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
                        "employment_type": u.employment_type,
                    }
                    if u is not None
                    else None
                ),
                "m365_status": m365,
                "employment_type": emp_type,
                "employment_source": emp_source,
                "plan_sheet": sheet_name,
                "plan_ambiguous": plan_ambiguous,
                "plan_candidates": plan_candidates,
                "worksheet_conflict": bool(u is not None and u.user_id in conflict_user_ids),
                "suggested_user_id": _suggest_user_id(
                    acc,
                    u,
                    duplicate_surnames=duplicate_surnames,
                    existing_users=users,
                ),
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
        "worksheet_conflicts": worksheet_conflicts,
        "summary": {
            "bookstack_total": len(bs_accounts),
            "bookstack_admins": sum(1 for a in bs_accounts if a.is_admin),
            "wg_paired": wg_paired,
            "wg_active": wg_active,
            "wg_total": len(wg_profiles),
            "wg_status_known": wg_status_available,
            "dochazka_enrolled": dochazka_enrolled,
            "m365_connected": m365_connected,
            "plan_sheets_total": len(shared_sheets),
            "plan_paired": plan_paired,
            "ambiguous_plans": ambiguous_plans,
            "worksheet_conflicts": len(worksheet_conflicts),
            "hpp_total": hpp_total,
            "dpp_total": dpp_total,
            "hpp_enrolled": hpp_enrolled,
            "hpp_m365_connected": hpp_m365_connected,
            "hpp_plan_paired": hpp_plan_paired,
            "hpp_wg_paired": hpp_wg_paired,
            "hpp_wg_active": hpp_wg_active,
            "hidden_accounts": hidden_count,
        },
    }
