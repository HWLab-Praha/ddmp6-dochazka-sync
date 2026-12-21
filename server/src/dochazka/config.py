from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

RESERVED_MSAL_SCOPES = frozenset({"offline_access", "openid", "profile"})
VALID_SOURCES = frozenset(
    {
        "home_assistant",
        "ha_tracker",
        "lan_mac",
        "nfc",
        "mqtt",
        "webhook",
        "multi",
        "windows_wifi",
    }
)
VALID_MATCH_MODES = frozenset({"exact", "substring"})
VALID_ROUNDING_MODES = frozenset({"round", "ceil", "floor"})
VALID_ROUNDING_STEPS = frozenset({0.5, 1.0})
VALID_EMPLOYMENT_TYPES = frozenset({"hpp", "dpp"})
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def normalize_employment_type(raw: Any, default: str = "hpp") -> str:
    val = str(raw or "").strip().lower()
    if val in VALID_EMPLOYMENT_TYPES:
        return val
    return default if default in VALID_EMPLOYMENT_TYPES else "hpp"


@dataclass
class AuthConfig:
    tenant_id: str
    client_id: str
    token_cache_path: Path
    scopes: list[str]


@dataclass
class HomeAssistantConfig:
    url: str
    token: str
    entity_id: str
    verify_ssl: bool
    max_dropout_minutes: int


@dataclass
class SchedulerConfig:
    sync_time: str
    retry_minutes: int
    timezone: str


@dataclass
class WifiConfig:
    ssids: list[str]
    match_mode: str
    poll_interval_minutes: int
    gap_split_minutes: int


@dataclass
class HoursConfig:
    bonus_hours: float
    max_hours_per_day: int
    min_wifi_minutes: int
    rounding_mode: str
    default_start_hour: int
    round_start_minutes: int
    skip_weekends_and_holidays: bool = True
    bonus_on_non_working_days: bool = True
    bonus_items: list[dict[str, Any]] = field(default_factory=list)
    rounding_step: float = 0.5


def normalize_bonus_items(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("bonus_items musí být seznam objektů s poli 'label' a 'hours'.")
    result: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("Každá položka bonus_items musí být JSON objekt.")
        raw_hours = entry.get("hours")
        try:
            hours_val = float(raw_hours)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Neplatný počet hodin v bonus_items: {raw_hours!r}") from exc
        if hours_val < 0 or hours_val > 12:
            raise ValueError(f"Hodiny v bonus_items musí být v rozsahu 0 až 12 h (zadáno {hours_val:g}).")
        hours_rounded = round(hours_val, 2)
        if hours_rounded == 0:
            continue
        raw_label = entry.get("label") if entry.get("label") is not None else entry.get("name")
        label = str(raw_label or "").strip()[:60] or "Přípočet"
        result.append({"label": label, "hours": hours_rounded})
    return result


def resolve_bonus_hours(bonus_hours: float | None, bonus_items: list[dict[str, Any]]) -> float:
    if bonus_items:
        total = round(sum(float(item["hours"]) for item in bonus_items), 2)
        if total > 24:
            raise ValueError(f"Součet položek bonus_items nesmí překročit 24 h (zadáno {total:g}).")
        return max(0.0, total)
    if bonus_hours is None:
        return 0.0
    val = float(bonus_hours)
    if val < 0:
        raise ValueError("bonus_hours musí být >= 0.")
    return round(val, 2)


def format_bonus_detail(bonus_hours: float, bonus_items: list[dict[str, Any]] | None = None) -> str:
    if bonus_hours <= 0:
        return "0 h"
    if bonus_items:
        parts = " + ".join(f"{it['label']} {float(it['hours']):g} h" for it in bonus_items)
        return f"+{bonus_hours:g} h ({parts})"
    return f"+{bonus_hours:g} h"


@dataclass
class ExcelConfig:
    sharepoint_url: str
    worksheet_name: str
    date_col: str
    hours_col: str
    start_col: str
    end_col: str
    note_col: str
    protect_formulas: bool
    time_format: str


@dataclass
class CalendarConfig:
    enabled: bool
    subject: str
    timezone: str
    show_as: str
    location: str


@dataclass
class StorageConfig:
    log_path: Path


@dataclass
class VpnConfig:
    enabled: bool = False
    protocol: str = "WireGuard"
    tunnel_name: str = "work-vpn"
    title: str = "Připojení z domova přes VPN (WireGuard)"
    summary: str = ""
    contact: str = ""
    wiki_url: str = ""
    download_url: str = "https://www.wireguard.com/install/"
    split_tunnel: bool = True
    subnet_cidr: str = ""
    local_wifi_note: str = ""
    steps_windows: list[str] = field(default_factory=list)
    steps_linux: list[str] = field(default_factory=list)
    steps_mobile: list[str] = field(default_factory=list)


@dataclass
class ServiceLink:
    name: str
    url: str
    description: str = ""


@dataclass
class CertPortalConfig:
    enabled: bool = False
    title: str = "Lokální CA Certifikát"
    ca_name: str = "Local Root CA"
    sha256: str = ""
    crt_filename: str = "ca.crt"
    pem_filename: str = "ca.pem"
    mobileconfig_filename: str = "ca.mobileconfig"
    cmd_filename: str = "install-ca.cmd"
    ps1_filename: str = "install-ca.ps1"
    qr_filename: str = "qr-cert.svg"
    assets_base_url: str = "/cert"


@dataclass
class SiteConfig:
    portal_name: str = "Infranet"
    org_name: str = "DDM P6"
    portal_url: str = ""
    cert_url: str = ""
    cert_crt_url: str = ""
    wiki_url: str = ""
    wiki_name: str = "Interní Wiki / BookStack"
    local_network_label: str = "Lokální síť"
    local_wifi_name: str = ""
    local_wifi_password: str = ""
    vpn: VpnConfig = field(default_factory=VpnConfig)
    cert: CertPortalConfig = field(default_factory=CertPortalConfig)
    services: list[ServiceLink] = field(default_factory=list)
    brand_logo_filename: str = ""
    brand_logo_dark_filename: str = ""


@dataclass
class TeamConfig:
    users_dir: Path
    enroll_code: str
    web_host: str
    web_port: int
    shared_auth_user_id: str = ""
    shared_auth_label: str = "správci"
    allowed_sources: list[str] = field(default_factory=list)
    login_required: bool = False
    session_secret: str = ""
    auth_users_path: Path | None = None
    shared_plan_path: Path | None = None
    site_config_path: Path | None = None
    wireguard_profiles_path: Path | None = None
    wireguard_status_path: Path | None = None
    cert_assets_dir: Path | None = None
    hidden_account_emails: list[str] = field(default_factory=lambda: ["admin@admin.com"])
    account_meta_path: Path | None = None


@dataclass
class PresenceConfig:
    lan_enabled: bool
    lan_interface: str
    lan_probe_cidr: str
    lan_poll_interval_seconds: int
    dhcp_leases_paths: list[Path]
    nfc_secret: str
    nfc_debounce_seconds: int
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str
    mqtt_password: str
    mqtt_topic_prefix: str
    ha_active_states: list[str]


@dataclass
class AppConfig:
    root_dir: Path
    config_path: Path
    source: str
    auth: AuthConfig
    home_assistant: HomeAssistantConfig
    scheduler: SchedulerConfig
    wifi: WifiConfig
    hours: HoursConfig
    excel: ExcelConfig
    calendar: CalendarConfig
    storage: StorageConfig
    team: TeamConfig
    presence: PresenceConfig


def _resolve_path(base_dir: Path, raw_path: str) -> Path:
    path = Path(raw_path)
    if path.is_absolute():
        return path
    return (base_dir / path).resolve()


def _require_section(data: dict[str, Any], name: str) -> dict[str, Any]:
    section = data.get(name)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ValueError(f"Sekce '{name}' v config.json musí být JSON objekt.")
    return section


def _env_str(name: str, fallback: str) -> str:
    val = os.environ.get(name)
    if val is not None and val.strip() != "":
        return val.strip()
    return fallback.strip()


def _parse_bool(raw: Any, default: bool = True) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
    return default


def _clean_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [x.strip() for x in raw.splitlines() if x.strip()]
    return []


def parse_site_config(raw: dict[str, Any]) -> SiteConfig:
    if not isinstance(raw, dict):
        return SiteConfig()
    data = raw.get("site") if isinstance(raw.get("site"), dict) else raw
    vpn_raw = data.get("vpn") if isinstance(data.get("vpn"), dict) else {}
    vpn = VpnConfig(
        enabled=_parse_bool(vpn_raw.get("enabled", False), default=False),
        protocol=str(vpn_raw.get("protocol", "WireGuard")).strip() or "WireGuard",
        tunnel_name=str(vpn_raw.get("tunnel_name", "work-vpn")).strip() or "work-vpn",
        title=str(vpn_raw.get("title", "Připojení z domova přes VPN (WireGuard)")).strip()
        or "Připojení z domova přes VPN (WireGuard)",
        summary=str(vpn_raw.get("summary", "")).strip(),
        contact=str(vpn_raw.get("contact", "")).strip(),
        wiki_url=str(vpn_raw.get("wiki_url", "")).strip(),
        download_url=str(vpn_raw.get("download_url", "https://www.wireguard.com/install/")).strip(),
        split_tunnel=_parse_bool(vpn_raw.get("split_tunnel", True), default=True),
        subnet_cidr=str(vpn_raw.get("subnet_cidr", "")).strip(),
        local_wifi_note=str(vpn_raw.get("local_wifi_note", "")).strip(),
        steps_windows=_clean_str_list(vpn_raw.get("steps_windows")),
        steps_linux=_clean_str_list(vpn_raw.get("steps_linux")),
        steps_mobile=_clean_str_list(vpn_raw.get("steps_mobile")),
    )
    cert_raw = data.get("cert") if isinstance(data.get("cert"), dict) else {}
    cert_cfg = CertPortalConfig(
        enabled=_parse_bool(cert_raw.get("enabled", False), default=False),
        title=str(cert_raw.get("title", "Lokální CA Certifikát")).strip() or "Lokální CA Certifikát",
        ca_name=str(cert_raw.get("ca_name", "Local Root CA")).strip() or "Local Root CA",
        sha256=str(cert_raw.get("sha256", "")).strip(),
        crt_filename=str(cert_raw.get("crt_filename", "ca.crt")).strip() or "ca.crt",
        pem_filename=str(cert_raw.get("pem_filename", "ca.pem")).strip() or "ca.pem",
        mobileconfig_filename=str(cert_raw.get("mobileconfig_filename", "ca.mobileconfig")).strip() or "ca.mobileconfig",
        cmd_filename=str(cert_raw.get("cmd_filename", "install-ca.cmd")).strip() or "install-ca.cmd",
        ps1_filename=str(cert_raw.get("ps1_filename", "install-ca.ps1")).strip() or "install-ca.ps1",
        qr_filename=str(cert_raw.get("qr_filename", "qr-cert.svg")).strip() or "qr-cert.svg",
        assets_base_url=str(cert_raw.get("assets_base_url", "/cert")).strip().rstrip("/") or "/cert",
    )
    services: list[ServiceLink] = []
    if isinstance(data.get("services"), list):
        for item in data["services"]:
            if not isinstance(item, dict):
                continue
            s_name = str(item.get("name", "")).strip()
            s_url = str(item.get("url", "")).strip()
            if s_name and s_url:
                services.append(
                    ServiceLink(
                        name=s_name,
                        url=s_url,
                        description=str(item.get("description", "")).strip(),
                    )
                )
    return SiteConfig(
        portal_name=str(data.get("portal_name", "Infranet")).strip() or "Infranet",
        org_name=str(data.get("org_name", "DDM P6")).strip() or "DDM P6",
        portal_url=str(data.get("portal_url", "")).strip().rstrip("/"),
        cert_url=str(data.get("cert_url", "")).strip().rstrip("/"),
        cert_crt_url=str(data.get("cert_crt_url", "")).strip(),
        wiki_url=str(data.get("wiki_url", "")).strip().rstrip("/"),
        wiki_name=str(data.get("wiki_name", "Interní Wiki / BookStack")).strip() or "Interní Wiki / BookStack",
        local_network_label=str(data.get("local_network_label", "Lokální síť")).strip() or "Lokální síť",
        local_wifi_name=str(data.get("local_wifi_name", "")).strip(),
        local_wifi_password=str(data.get("local_wifi_password", "")),
        vpn=vpn,
        cert=cert_cfg,
        services=services,
        brand_logo_filename=str(data.get("brand_logo_filename", "")).strip(),
        brand_logo_dark_filename=str(data.get("brand_logo_dark_filename", "")).strip(),
    )


def site_config_to_dict(site: SiteConfig) -> dict[str, Any]:
    return {
        "portal_name": site.portal_name,
        "org_name": site.org_name,
        "portal_url": site.portal_url,
        "cert_url": site.cert_url,
        "cert_crt_url": site.cert_crt_url,
        "wiki_url": site.wiki_url,
        "wiki_name": site.wiki_name,
        "local_network_label": site.local_network_label,
        "local_wifi_name": site.local_wifi_name,
        "local_wifi_password": site.local_wifi_password,
        "vpn": {
            "enabled": bool(site.vpn.enabled),
            "protocol": site.vpn.protocol,
            "tunnel_name": site.vpn.tunnel_name,
            "title": site.vpn.title,
            "summary": site.vpn.summary,
            "contact": site.vpn.contact,
            "wiki_url": site.vpn.wiki_url,
            "download_url": site.vpn.download_url,
            "split_tunnel": bool(site.vpn.split_tunnel),
            "subnet_cidr": site.vpn.subnet_cidr,
            "local_wifi_note": site.vpn.local_wifi_note,
            "steps_windows": list(site.vpn.steps_windows),
            "steps_linux": list(site.vpn.steps_linux),
            "steps_mobile": list(site.vpn.steps_mobile),
        },
        "cert": {
            "enabled": bool(site.cert.enabled),
            "title": site.cert.title,
            "ca_name": site.cert.ca_name,
            "sha256": site.cert.sha256,
            "crt_filename": site.cert.crt_filename,
            "pem_filename": site.cert.pem_filename,
            "mobileconfig_filename": site.cert.mobileconfig_filename,
            "cmd_filename": site.cert.cmd_filename,
            "ps1_filename": site.cert.ps1_filename,
            "qr_filename": site.cert.qr_filename,
            "assets_base_url": site.cert.assets_base_url,
        },
        "services": [
            {"name": s.name, "url": s.url, "description": s.description}
            for s in site.services
        ],
        "brand_logo_filename": site.brand_logo_filename,
        "brand_logo_dark_filename": site.brand_logo_dark_filename,
    }


def load_site_config(path: Path | None, fallback_raw: dict[str, Any] | None = None) -> SiteConfig:
    if path is not None and path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return parse_site_config(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    if isinstance(fallback_raw, dict):
        return parse_site_config(fallback_raw)
    return SiteConfig()


def load_config(path: Path) -> AppConfig:
    config_path = path.resolve()
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Konfigurační soubor nebyl nalezen: {config_path}. "
            "Zkopírujte config.example.json na config.json a doplňte údaje."
        )

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Konfigurační soubor musí obsahovat JSON objekt.")

    root_dir = config_path.parent

    auth_raw = _require_section(raw, "auth")
    ha_raw = _require_section(raw, "home_assistant")
    sched_raw = _require_section(raw, "scheduler")
    wifi_raw = _require_section(raw, "wifi")
    hours_raw = _require_section(raw, "hours")
    excel_raw = _require_section(raw, "excel")
    cal_raw = _require_section(raw, "calendar")
    storage_raw = _require_section(raw, "storage")
    team_raw = _require_section(raw, "team")
    presence_raw = _require_section(raw, "presence")

    source = _env_str("DOCHAZKA_SOURCE", str(raw.get("source", "home_assistant"))).lower()
    if source not in VALID_SOURCES:
        raise ValueError(f"Neplatný zdroj docházky (source): {source!r}. Povoleno: {sorted(VALID_SOURCES)}")

    tenant_id = _env_str("AZURE_TENANT_ID", str(auth_raw.get("tenant_id", "")))
    client_id = _env_str("AZURE_CLIENT_ID", str(auth_raw.get("client_id", "")))
    scopes = [str(s).strip() for s in auth_raw.get("scopes", ["User.Read", "Files.ReadWrite.All", "Calendars.ReadWrite"])]
    scopes = [s for s in scopes if s and s.lower() not in RESERVED_MSAL_SCOPES]
    if not scopes:
        raise ValueError("auth.scopes musí obsahovat alespoň jedno platné oprávnění (bez offline_access/openid/profile).")

    ha_url = _env_str("HA_URL", str(ha_raw.get("url", "http://homeassistant.local:8123"))).rstrip("/")
    ha_token = _env_str("HA_TOKEN", str(ha_raw.get("token", "")))
    ha_entity_id = _env_str("HA_ENTITY_ID", str(ha_raw.get("entity_id", "")))
    ha_verify_ssl = _parse_bool(os.environ.get("HA_VERIFY_SSL", ha_raw.get("verify_ssl", True)), default=True)
    ha_max_dropout = int(ha_raw.get("max_dropout_minutes", 5))
    if ha_max_dropout < 0:
        raise ValueError("home_assistant.max_dropout_minutes musí být >= 0.")

    sync_time = _env_str("SYNC_TIME", str(sched_raw.get("sync_time", "22:00")))
    if not _HHMM_RE.match(sync_time):
        raise ValueError(f"Neplatný formát scheduler.sync_time: {sync_time!r}. Použijte HH:MM (např. 22:00).")
    retry_minutes = int(sched_raw.get("retry_minutes", 15))
    if retry_minutes < 1:
        raise ValueError("scheduler.retry_minutes musí být >= 1.")
    sched_timezone = _env_str("TZ", str(sched_raw.get("timezone", "Europe/Prague")))

    match_mode = str(wifi_raw.get("match_mode", "substring")).strip().lower()
    if match_mode not in VALID_MATCH_MODES:
        raise ValueError(f"Neplatný wifi.match_mode: {match_mode!r}. Povoleno: {sorted(VALID_MATCH_MODES)}")

    ssids = [str(s).strip() for s in wifi_raw.get("ssids", ["work-wifi"]) if str(s).strip()]
    if not ssids:
        raise ValueError("wifi.ssids nesmí být prázdné.")

    poll_interval = int(wifi_raw.get("poll_interval_minutes", 1))
    if poll_interval < 1:
        raise ValueError("wifi.poll_interval_minutes musí být >= 1.")

    gap_split = int(wifi_raw.get("gap_split_minutes", 10))
    if gap_split < 1:
        raise ValueError("wifi.gap_split_minutes musí být >= 1.")

    bonus_items = normalize_bonus_items(hours_raw.get("bonus_items"))
    if bonus_items:
        bonus_hours = resolve_bonus_hours(hours_raw.get("bonus_hours"), bonus_items)
    else:
        bonus_hours = float(hours_raw.get("bonus_hours", 3))
        if bonus_hours < 0:
            raise ValueError("hours.bonus_hours musí být >= 0.")

    max_hours = int(hours_raw.get("max_hours_per_day", 12))
    if max_hours < 1:
        raise ValueError("hours.max_hours_per_day musí být >= 1.")

    min_wifi_minutes = int(hours_raw.get("min_wifi_minutes", 15))
    if min_wifi_minutes < 0:
        raise ValueError("hours.min_wifi_minutes musí být >= 0.")

    rounding_mode = str(hours_raw.get("rounding_mode", "round")).strip().lower()
    if rounding_mode not in VALID_ROUNDING_MODES:
        raise ValueError(f"Neplatný hours.rounding_mode: {rounding_mode!r}. Povoleno: {sorted(VALID_ROUNDING_MODES)}")

    rounding_step = float(hours_raw.get("rounding_step", 0.5))
    if rounding_step not in VALID_ROUNDING_STEPS:
        raise ValueError("hours.rounding_step musí být 0.5 nebo 1.0.")

    default_start_hour = int(hours_raw.get("default_start_hour", 8))
    if not (0 <= default_start_hour <= 23):
        raise ValueError("hours.default_start_hour musí být v rozsahu 0..23.")

    round_start_minutes = int(hours_raw.get("round_start_minutes", 15))
    if round_start_minutes < 1:
        raise ValueError("hours.round_start_minutes musí být >= 1.")

    web_host = _env_str("WEB_HOST", str(team_raw.get("web_host", "0.0.0.0")))
    web_port_raw = _env_str("WEB_PORT", str(team_raw.get("web_port", 8080)))
    web_port = int(web_port_raw)
    if not (0 <= web_port <= 65535):
        raise ValueError(f"Neplatný port WEB_PORT / team.web_port: {web_port}")
    enroll_code = os.environ.get("TEAM_ENROLL_CODE")
    if enroll_code is None:
        enroll_code = str(team_raw.get("enroll_code", ""))
    enroll_code = enroll_code.strip()

    default_leases = [
        "/etc/pihole/dhcp.leases",
        "/var/lib/misc/dnsmasq.leases",
        "/var/lib/dhcp/dhcpd.leases",
    ]
    leases_env = os.environ.get("DHCP_LEASES_PATH", "").strip()
    if leases_env:
        raw_leases = [p.strip() for p in re.split(r"[,;]+", leases_env) if p.strip()]
    elif isinstance(presence_raw.get("dhcp_leases_paths"), list):
        raw_leases = [str(p).strip() for p in presence_raw["dhcp_leases_paths"] if str(p).strip()]
    else:
        raw_leases = default_leases
    dhcp_leases_paths = [Path(p) for p in raw_leases]

    lan_poll_interval = int(
        _env_str("LAN_POLL_INTERVAL_SECONDS", str(presence_raw.get("lan_poll_interval_seconds", 60)))
    )
    if lan_poll_interval < 10:
        raise ValueError("presence.lan_poll_interval_seconds musí být >= 10.")

    nfc_debounce = int(_env_str("NFC_DEBOUNCE_SECONDS", str(presence_raw.get("nfc_debounce_seconds", 30))))
    if nfc_debounce < 0:
        raise ValueError("presence.nfc_debounce_seconds musí být >= 0.")

    nfc_secret_env = os.environ.get("NFC_WEBHOOK_SECRET")
    nfc_secret = (nfc_secret_env if nfc_secret_env is not None else str(presence_raw.get("nfc_secret", ""))).strip()

    mqtt_port = int(_env_str("MQTT_PORT", str(presence_raw.get("mqtt_port", 1883))))
    if not (1 <= mqtt_port <= 65535):
        raise ValueError(f"Neplatný MQTT_PORT: {mqtt_port}")

    ha_states_raw = presence_raw.get("ha_active_states")
    if isinstance(ha_states_raw, list):
        ha_active_states = [str(s).strip() for s in ha_states_raw if str(s).strip()] or ["home", "on"]
    else:
        ha_active_states = ["home", "on"]

    users_dir_path = _resolve_path(root_dir, str(team_raw.get("users_dir", "data/users")))
    shared_auth_user_id = _env_str("SHARED_AUTH_USER_ID", str(team_raw.get("shared_auth_user_id", ""))).lower()
    shared_auth_label = _env_str("SHARED_AUTH_LABEL", str(team_raw.get("shared_auth_label", "správci"))) or "správci"

    allowed_env = os.environ.get("ALLOWED_SOURCES", "").strip()
    if allowed_env:
        raw_allowed = [s.strip().lower() for s in re.split(r"[,;\s]+", allowed_env) if s.strip()]
    elif isinstance(team_raw.get("allowed_sources"), list):
        raw_allowed = [str(s).strip().lower() for s in team_raw["allowed_sources"] if str(s).strip()]
    else:
        raw_allowed = []
    allowed_sources = [s for s in raw_allowed if s in VALID_SOURCES]

    login_required = _parse_bool(
        os.environ.get("WEB_LOGIN_REQUIRED", team_raw.get("login_required", False)),
        default=False,
    )
    session_secret = _env_str("WEB_SESSION_SECRET", str(team_raw.get("session_secret", "")))
    auth_users_path = _resolve_path(
        root_dir,
        _env_str("AUTH_USERS_PATH", str(team_raw.get("auth_users_path", str(users_dir_path.parent / "auth_users.json")))),
    )
    shared_plan_path = _resolve_path(
        root_dir,
        _env_str("SHARED_PLAN_PATH", str(team_raw.get("shared_plan_path", str(users_dir_path.parent / "shared_ideal_week.xlsx")))),
    )
    site_config_path = _resolve_path(
        root_dir,
        _env_str("SITE_CONFIG_PATH", str(team_raw.get("site_config_path", str(users_dir_path.parent / "site_config.json")))),
    )
    wireguard_profiles_path = _resolve_path(
        root_dir,
        _env_str(
            "WIREGUARD_PROFILES_PATH",
            str(team_raw.get("wireguard_profiles_path", str(users_dir_path.parent / "wireguard_profiles.json"))),
        ),
    )
    wireguard_status_path = _resolve_path(
        root_dir,
        _env_str(
            "WIREGUARD_STATUS_PATH",
            str(team_raw.get("wireguard_status_path", str(users_dir_path.parent / "wireguard_status.json"))),
        ),
    )
    account_meta_path = _resolve_path(
        root_dir,
        _env_str(
            "ACCOUNT_META_PATH",
            str(team_raw.get("account_meta_path", str(users_dir_path.parent / "account_meta.json"))),
        ),
    )
    raw_hidden_env = os.environ.get("HIDDEN_ACCOUNT_EMAILS")
    if raw_hidden_env is not None and raw_hidden_env.strip() != "":
        hidden_account_emails = [
            e.strip().lower() for e in raw_hidden_env.split(",") if e.strip()
        ]
    elif isinstance(team_raw.get("hidden_account_emails"), list):
        hidden_account_emails = [
            str(e).strip().lower() for e in team_raw["hidden_account_emails"] if str(e).strip()
        ]
    else:
        hidden_account_emails = ["admin@admin.com"]
    cert_assets_raw = _env_str("CERT_ASSETS_DIR", str(team_raw.get("cert_assets_dir", "")))
    if cert_assets_raw:
        cert_assets_dir: Path | None = _resolve_path(root_dir, cert_assets_raw)
    elif Path("/app/cert_assets").is_dir():
        cert_assets_dir = Path("/app/cert_assets")
    else:
        cert_assets_dir = None

    return AppConfig(
        root_dir=root_dir,
        config_path=config_path,
        source=source,
        auth=AuthConfig(
            tenant_id=tenant_id,
            client_id=client_id,
            token_cache_path=_resolve_path(root_dir, str(auth_raw.get("token_cache_path", "data/msal_token_cache.bin"))),
            scopes=scopes,
        ),
        home_assistant=HomeAssistantConfig(
            url=ha_url,
            token=ha_token,
            entity_id=ha_entity_id,
            verify_ssl=ha_verify_ssl,
            max_dropout_minutes=ha_max_dropout,
        ),
        scheduler=SchedulerConfig(
            sync_time=sync_time,
            retry_minutes=retry_minutes,
            timezone=sched_timezone,
        ),
        wifi=WifiConfig(
            ssids=ssids,
            match_mode=match_mode,
            poll_interval_minutes=poll_interval,
            gap_split_minutes=gap_split,
        ),
        hours=HoursConfig(
            bonus_hours=bonus_hours,
            max_hours_per_day=max_hours,
            min_wifi_minutes=min_wifi_minutes,
            rounding_mode=rounding_mode,
            default_start_hour=default_start_hour,
            round_start_minutes=round_start_minutes,
            skip_weekends_and_holidays=_parse_bool(hours_raw.get("skip_weekends_and_holidays", True), default=True),
            bonus_on_non_working_days=_parse_bool(hours_raw.get("bonus_on_non_working_days", True), default=True),
            bonus_items=bonus_items,
            rounding_step=rounding_step,
        ),
        excel=ExcelConfig(
            sharepoint_url=str(excel_raw.get("sharepoint_url", "")).strip(),
            worksheet_name=str(excel_raw.get("worksheet_name", "Zamestnanec")).strip(),
            date_col=str(excel_raw.get("date_col", "A")).strip().upper(),
            hours_col=str(excel_raw.get("hours_col", "")).strip().upper(),
            start_col=str(excel_raw.get("start_col", "")).strip().upper(),
            end_col=str(excel_raw.get("end_col", "")).strip().upper(),
            note_col=str(excel_raw.get("note_col", "")).strip().upper(),
            protect_formulas=bool(excel_raw.get("protect_formulas", True)),
            time_format=str(excel_raw.get("time_format", "%H:%M")),
        ),
        calendar=CalendarConfig(
            enabled=bool(cal_raw.get("enabled", True)),
            subject=str(cal_raw.get("subject", "Práce")).strip(),
            timezone=str(cal_raw.get("timezone", "Europe/Prague")).strip(),
            show_as=str(cal_raw.get("show_as", "busy")).strip(),
            location=str(cal_raw.get("location", "Kancelář")).strip(),
        ),
        storage=StorageConfig(
            log_path=_resolve_path(root_dir, str(storage_raw.get("log_path", "data/attendance_log.json"))),
        ),
        team=TeamConfig(
            users_dir=users_dir_path,
            enroll_code=enroll_code,
            web_host=web_host,
            web_port=web_port,
            shared_auth_user_id=shared_auth_user_id,
            shared_auth_label=shared_auth_label,
            allowed_sources=allowed_sources,
            login_required=login_required,
            session_secret=session_secret,
            auth_users_path=auth_users_path,
            shared_plan_path=shared_plan_path,
            site_config_path=site_config_path,
            wireguard_profiles_path=wireguard_profiles_path,
            wireguard_status_path=wireguard_status_path,
            cert_assets_dir=cert_assets_dir,
            hidden_account_emails=hidden_account_emails,
            account_meta_path=account_meta_path,
        ),
        presence=PresenceConfig(
            lan_enabled=_parse_bool(
                os.environ.get("LAN_PRESENCE_ENABLED", presence_raw.get("lan_enabled", True)),
                default=True,
            ),
            lan_interface=_env_str("LAN_INTERFACE", str(presence_raw.get("lan_interface", ""))),
            lan_probe_cidr=_env_str("LAN_PROBE_CIDR", str(presence_raw.get("lan_probe_cidr", ""))),
            lan_poll_interval_seconds=lan_poll_interval,
            dhcp_leases_paths=dhcp_leases_paths,
            nfc_secret=nfc_secret,
            nfc_debounce_seconds=nfc_debounce,
            mqtt_host=_env_str("MQTT_HOST", str(presence_raw.get("mqtt_host", ""))),
            mqtt_port=mqtt_port,
            mqtt_username=_env_str("MQTT_USERNAME", str(presence_raw.get("mqtt_username", ""))),
            mqtt_password=(
                os.environ["MQTT_PASSWORD"].strip()
                if "MQTT_PASSWORD" in os.environ
                else str(presence_raw.get("mqtt_password", "")).strip()
            ),
            mqtt_topic_prefix=_env_str("MQTT_TOPIC_PREFIX", str(presence_raw.get("mqtt_topic_prefix", "dochazka"))),
            ha_active_states=ha_active_states,
        ),
    )
