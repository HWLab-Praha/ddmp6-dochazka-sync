from __future__ import annotations

import base64
import email.parser
import email.policy
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import threading
import urllib.parse
from datetime import date, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from zoneinfo import ZoneInfo

from .accounts import AccountMetaStore, _emails_compatible, _emails_same_local, build_accounts_matrix
from .bundle import enroll_users_from_payload, save_site_config_file
from .config import (
    VALID_SOURCES,
    AppConfig,
    SiteConfig,
    format_bonus_detail,
    load_site_config,
    normalize_bonus_items,
    normalize_employment_type,
    resolve_bonus_hours,
    site_config_to_dict,
)
from .graph_client import GraphApiError, GraphAuth, GraphClient
from .home_assistant import HomeAssistantClient
from .ideal_week import (
    list_employee_sheets,
    parse_ideal_week_xlsx_bytes,
    sync_users_from_shared_plan,
    validate_ideal_week,
)
from .presence import discover_lan_devices, dispatch_nfc_scan, parse_mac_list, parse_tag_list
from .reconcile import (
    apply_monthly_topup,
    backfill_calendar_from_excel,
    compute_monthly_shortfall,
    dedupe_calendar_events,
    ideal_week_day_plan,
    log_manual_work_entry,
    parse_month_bounds,
    parse_year_bounds,
)
from .tracker import AttendanceStore
from .users import UserProfile, UserRegistry, build_user_config, generate_webhook_token, validate_user_id
from .web_auth import SessionManager, WebAuthStore, parse_cookie_header
from .wireguard import WireGuardProfile, WireGuardStatusStore, WireGuardStore, normalize_match_key, sanitize_tunnel_name

_ENROLL_STATUS_RE = re.compile(r"^/api/enroll/([^/]+)/status$")
_ENROLL_PAGE_RE = re.compile(r"^/enroll/([^/]+)$")
_ENROLL_PKCE_START_RE = re.compile(r"^/enroll/([^/]+)/pkce-start$")
_ENROLL_PKCE_COMPLETE_RE = re.compile(r"^/enroll/([^/]+)/pkce-complete$")
_ENROLL_SETTINGS_RE = re.compile(r"^/enroll/([^/]+)/settings$")
_WEBHOOK_RE = re.compile(r"^/api/webhook/([^/]+)/(checkin|checkout|state)$")
_USER_SHORTFALL_RE = re.compile(r"^/api/users/([^/]+)/shortfall$")
_USER_TOPUP_RE = re.compile(r"^/api/users/([^/]+)/topup$")
_USER_LOG_HOURS_RE = re.compile(r"^/api/users/([^/]+)/log-hours$")
_USER_SETTINGS_RE = re.compile(r"^/api/users/([^/]+)/settings$")
_CERT_ASSET_RE = re.compile(r"^/cert/([^/]+)$")
_USER_BACKFILL_CAL_RE = re.compile(r"^/api/users/([^/]+)/backfill-calendar$")
_USER_DEDUPE_CAL_RE = re.compile(r"^/api/users/([^/]+)/dedupe-calendar$")

BONUS_CAT_WFH = "Práce z domova"
BONUS_CAT_COMMUTE = "Dojíždění"
BONUS_CAT_OOO = "Práce mimo pracoviště"


def _split_bonus_for_form(bonus_hours: float, bonus_items: list[dict[str, Any]] | None) -> dict[str, Any]:
    wfh = 0.0
    commute = 0.0
    ooo = 0.0
    custom_label = ""
    custom_hours = 0.0
    items = list(bonus_items or [])
    if not items:
        if bonus_hours > 0:
            wfh = float(bonus_hours)
        return {
            "wfh": round(wfh, 2),
            "commute": 0.0,
            "ooo": 0.0,
            "custom_label": "",
            "custom_hours": 0.0,
        }
    for it in items:
        lbl = str(it.get("label", "")).strip()
        low = lbl.lower()
        hrs = float(it.get("hours", 0.0))
        if low in ("práce z domova", "prace z domova", "wfh", "home office", "home_office", "homeoffice"):
            wfh = round(wfh + hrs, 2)
        elif low in ("dojíždění", "dojizdeni", "commute", "cesta", "doprava"):
            commute = round(commute + hrs, 2)
        elif low in ("práce mimo pracoviště", "prace mimo pracoviste", "out of office", "ooo", "příprava", "priprava"):
            ooo = round(ooo + hrs, 2)
        else:
            if not custom_label:
                custom_label = lbl
            custom_hours = round(custom_hours + hrs, 2)
    return {
        "wfh": wfh,
        "commute": commute,
        "ooo": ooo,
        "custom_label": custom_label,
        "custom_hours": custom_hours,
    }


def _parse_bonus_from_form(
    field_fn: Any,
    text_fields: dict[str, str],
    default_hours: float,
    default_items: list[dict[str, Any]] | None = None,
) -> tuple[float, list[dict[str, Any]]]:
    breakdown_keys = ("bonus_wfh", "bonus_commute", "bonus_ooo", "bonus_custom_hours")
    if any(k in text_fields for k in breakdown_keys):
        def _num(key: str) -> float:
            raw = field_fn(key, "").replace(",", ".")
            if not raw:
                return 0.0
            val = float(raw)
            if val < 0 or val > 12:
                raise ValueError(f"Hodnota pole '{key}' musí být v rozsahu 0 až 12 h.")
            return round(val, 2)

        raw_items: list[dict[str, Any]] = []
        wfh = _num("bonus_wfh")
        commute = _num("bonus_commute")
        ooo = _num("bonus_ooo")
        custom_h = _num("bonus_custom_hours")
        custom_lbl = field_fn("bonus_custom_label", "").strip() or "Ostatní přípočet"
        if wfh > 0:
            raw_items.append({"label": BONUS_CAT_WFH, "hours": wfh})
        if commute > 0:
            raw_items.append({"label": BONUS_CAT_COMMUTE, "hours": commute})
        if ooo > 0:
            raw_items.append({"label": BONUS_CAT_OOO, "hours": ooo})
        if custom_h > 0:
            raw_items.append({"label": custom_lbl, "hours": custom_h})
        items = normalize_bonus_items(raw_items)
        total = resolve_bonus_hours(0.0, items)
        if total > 12:
            raise ValueError(f"Celkový denní přípočet (bonus) nesmí překročit 12 h (zadáno {total:g} h).")
        return total, items

    raw_total = field_fn("bonus_hours", str(default_hours)).replace(",", ".")
    val = float(raw_total)
    if val < 0 or val > 12:
        raise ValueError("Přípočet (bonus_hours) musí být v rozsahu 0 až 12 h.")
    return round(val, 2), ([] if "bonus_hours" in text_fields else list(default_items or []))


def _render_bonus_fields_html(
    prefix: str,
    bonus_hours: float,
    bonus_items: list[dict[str, Any]] | None,
    bonus_on_non_working_days: bool,
    max_hours_per_day: int,
    skip_weekends_and_holidays: bool | None = None,
) -> str:
    split = _split_bonus_for_form(bonus_hours, bonus_items)
    total_val = resolve_bonus_hours(bonus_hours, list(bonus_items or []))
    total_txt = f"+{total_val:g} h" if total_val > 0 else "0 h (vypnuto)"
    nw_chk = " checked" if bonus_on_non_working_days else ""
    sw_html = ""
    if skip_weekends_and_holidays is not None:
        sw_chk = " checked" if skip_weekends_and_holidays else ""
        sw_html = (
            f"<label><input id='{prefix}_skip_wh' name='skip_weekends_and_holidays' type='checkbox' value='1'{sw_chk}> "
            "Víkendy a svátky přesouvat do následujících pracovních dnů</label>"
        )
    custom_lbl_esc = html.escape(str(split["custom_label"]))
    return (
        f"<div id='{prefix}_bonus_box' class='bonus-box'>"
        "<input type='hidden' name='bonus_flags_present' value='1'>"
        "<div class='grid'>"
        f"<div><label for='{prefix}_wfh'>{html.escape(BONUS_CAT_WFH)} / WFH (h)</label>"
        f"<input id='{prefix}_wfh' name='bonus_wfh' type='number' step='0.25' min='0' max='12' value='{split['wfh']:g}'></div>"
        f"<div><label for='{prefix}_commute'>{html.escape(BONUS_CAT_COMMUTE)} / commute (h)</label>"
        f"<input id='{prefix}_commute' name='bonus_commute' type='number' step='0.25' min='0' max='12' value='{split['commute']:g}'></div>"
        f"<div><label for='{prefix}_ooo'>{html.escape(BONUS_CAT_OOO)} / příprava (h)</label>"
        f"<input id='{prefix}_ooo' name='bonus_ooo' type='number' step='0.25' min='0' max='12' value='{split['ooo']:g}'></div>"
        f"<div><label for='{prefix}_custom_h'>Vlastní položka (h)</label>"
        f"<input id='{prefix}_custom_h' name='bonus_custom_hours' type='number' step='0.25' min='0' max='12' value='{split['custom_hours']:g}'></div>"
        "</div>"
        f"<label for='{prefix}_custom_lbl'>Název vlastní položky (nepovinné)</label>"
        f"<input id='{prefix}_custom_lbl' name='bonus_custom_label' maxlength='60' value='{custom_lbl_esc}' placeholder='např. Příprava na akce / pohotovost'>"
        f"<p style='margin:0.5rem 0'><small class='muted'>Celkový denní přípočet (bonus): "
        f"<strong id='{prefix}_total'>{html.escape(total_txt)}</strong> (0 = vypnuto)</small></p>"
        "<div class='checks'>"
        f"<label><input id='{prefix}_nw' name='bonus_on_non_working_days' type='checkbox' value='1'{nw_chk}> "
        "Přičítat přípočet (bonus) i o víkendech a svátcích</label>"
        f"{sw_html}"
        "</div>"
        f"<label for='{prefix}_max_h'>Maximum hodin do Excelu za jeden den</label>"
        f"<input id='{prefix}_max_h' name='max_hours_per_day' type='number' min='1' max='24' value='{int(max_hours_per_day)}'>"
        "</div>"
        "<script>(function(){"
        f"const ids=['{prefix}_wfh','{prefix}_commute','{prefix}_ooo','{prefix}_custom_h'];"
        f"const out=document.getElementById('{prefix}_total');"
        "function upd(){let s=0;for(const id of ids){const el=document.getElementById(id);const v=el?parseFloat((el.value||'0').replace(',','.')):0;if(v>0)s+=v;}s=Math.round(s*100)/100;if(out)out.textContent=s>0?('+'+s+' h'):'0 h (vypnuto)';}"
        "for(const id of ids){const el=document.getElementById(id);if(el)el.addEventListener('input',upd);}"
        "upd();})();</script>"
    )


class DeviceFlowManager:
    """Thread-safe tracker for in-flight MSAL device-code enrollments."""

    def __init__(self, base_cfg: AppConfig, registry: UserRegistry) -> None:
        self.base_cfg = base_cfg
        self.registry = registry
        self._lock = threading.Lock()
        self._flows: dict[str, dict[str, Any]] = {}
        self._pkce_flows: dict[str, dict[str, Any]] = {}

    def get_status(self, user_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._flows.get(user_id)
            return dict(item) if item else {"status": "idle"}

    def get_pkce_status(self, user_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._pkce_flows.get(user_id)
            if not item:
                return {"status": "idle"}
            return {
                "status": "pkce_pending",
                "auth_uri": str(item.get("auth_uri", "")),
                "redirect_uri": str(item.get("redirect_uri", "http://localhost")),
            }

    def start_pkce_flow(self, profile: UserProfile, redirect_uri: str = "http://localhost") -> dict[str, Any]:
        user_cfg = build_user_config(self.base_cfg, profile, self.registry)
        auth = GraphAuth(user_cfg.auth)
        app = auth._get_app()  # noqa: SLF001
        flow = app.initiate_auth_code_flow(scopes=user_cfg.auth.scopes, redirect_uri=redirect_uri)
        if not isinstance(flow, dict) or "auth_uri" not in flow:
            raise ValueError("Nepodařilo se zahájit přihlášení přes prohlížeč (PKCE).")
        with self._lock:
            self._pkce_flows[profile.user_id] = {
                "flow": flow,
                "auth_uri": str(flow["auth_uri"]),
                "redirect_uri": redirect_uri,
            }
            self._flows.pop(profile.user_id, None)
        return {
            "status": "pkce_pending",
            "auth_uri": str(flow["auth_uri"]),
            "redirect_uri": redirect_uri,
        }

    def complete_pkce_flow(self, profile: UserProfile, raw_callback: str) -> dict[str, Any]:
        with self._lock:
            entry = self._pkce_flows.get(profile.user_id)
        if not entry:
            raise ValueError("Žádné rozpracované PKCE přihlášení. Klikněte nejprve na 'Přihlásit přes prohlížeč (PKCE)'.")

        text = (raw_callback or "").strip()
        if not text:
            raise ValueError("Vložte celou přesměrovanou adresu z prohlížeče (např. http://localhost/?code=...&state=...).")

        if "://" in text or "?" in text:
            query_str = urllib.parse.urlparse(text).query
        else:
            query_str = text.lstrip("?")
        parsed_q = urllib.parse.parse_qs(query_str, keep_blank_values=True)
        auth_response = {k: v[0] for k, v in parsed_q.items() if v}
        if "code" not in auth_response and "error" not in auth_response:
            raise ValueError("V vložené adrese chybí parametr 'code'. Zkopírujte celou URL z adresního řádku po přihlášení.")

        user_cfg = build_user_config(self.base_cfg, profile, self.registry)
        auth = GraphAuth(user_cfg.auth)
        app = auth._get_app()  # noqa: SLF001
        result = app.acquire_token_by_auth_code_flow(entry["flow"], auth_response)
        token = auth._extract_token(result)  # noqa: SLF001

        claims = dict(result.get("id_token_claims") or {})
        display_name = str(claims.get("name") or "")
        email = str(claims.get("preferred_username") or "")
        try:
            me = GraphClient(token).get_me()
            display_name = str(me.get("displayName") or display_name)
            email = str(me.get("userPrincipalName") or me.get("mail") or email)
        except Exception:  # noqa: BLE001
            pass

        latest = self.registry.get_user(profile.user_id)
        if latest is not None:
            if display_name:
                latest.display_name = display_name
            if email:
                latest.email = email
            latest.enabled = True
            self.registry.save_user(latest)

        done_state = {
            "status": "completed",
            "display_name": display_name,
            "email": email,
            "error": "",
        }
        with self._lock:
            self._pkce_flows.pop(profile.user_id, None)
            self._flows[profile.user_id] = done_state
        return dict(done_state)

    def start_flow(self, profile: UserProfile) -> dict[str, Any]:
        user_cfg = build_user_config(self.base_cfg, profile, self.registry)
        auth = GraphAuth(user_cfg.auth)
        app = auth._get_app()  # noqa: SLF001
        flow = app.initiate_device_flow(scopes=user_cfg.auth.scopes)
        if "user_code" not in flow:
            error_msg = str(flow.get("error_description") or flow.get("error") or "Nepodařilo se zahájit přihlášení.")
            state = {"status": "error", "error": error_msg}
            with self._lock:
                self._flows[profile.user_id] = state
            return dict(state)

        state = {
            "status": "pending",
            "user_code": str(flow.get("user_code", "")),
            "verification_uri": str(flow.get("verification_uri") or "https://microsoft.com/devicelogin"),
            "message": str(flow.get("message", "")),
            "error": "",
        }
        with self._lock:
            self._flows[profile.user_id] = state

        thread = threading.Thread(
            target=self._poll_flow,
            args=(profile.user_id, auth, app, flow),
            daemon=True,
        )
        thread.start()
        return dict(state)

    def _poll_flow(self, user_id: str, auth: GraphAuth, app: Any, flow: dict[str, Any]) -> None:
        try:
            result = app.acquire_token_by_device_flow(flow)
            token = auth._extract_token(result)  # noqa: SLF001
            claims = dict(result.get("id_token_claims") or {})
            display_name = str(claims.get("name") or "")
            email = str(claims.get("preferred_username") or "")

            try:
                me = GraphClient(token).get_me()
                display_name = str(me.get("displayName") or display_name)
                email = str(me.get("userPrincipalName") or me.get("mail") or email)
            except Exception:  # noqa: BLE001
                pass

            latest = self.registry.get_user(user_id)
            if latest is not None:
                if display_name:
                    latest.display_name = display_name
                if email:
                    latest.email = email
                latest.enabled = True
                self.registry.save_user(latest)

            with self._lock:
                self._flows[user_id] = {
                    "status": "completed",
                    "display_name": display_name,
                    "email": email,
                    "error": "",
                }
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._flows[user_id] = {
                    "status": "error",
                    "error": str(exc),
                }


def _render_logo_picture(logo_url: str, logo_dark_url: str, css_class: str = "brand-logo", alt: str = "HWLab") -> str:
    if not logo_url and not logo_dark_url:
        return ""
    l_esc = html.escape(logo_url or logo_dark_url)
    alt_esc = html.escape(alt)
    if logo_dark_url:
        d_esc = html.escape(logo_dark_url)
        return (
            f"<picture><source srcset='{d_esc}' media='(prefers-color-scheme: dark)'>"
            f"<img class='{css_class}' src='{l_esc}' alt='{alt_esc}'></picture>"
        )
    return f"<img class='{css_class}' src='{l_esc}' alt='{alt_esc}'>"


def _build_windows_vpn_installer_cmd(
    *,
    tunnel_name: str,
    conf_text: str,
    wifi_ssid: str = "",
    wifi_password: str = "",
    cert_crt_url: str = "",
    download_url: str = "https://www.wireguard.com/install/",
) -> bytes:
    """Build a self-elevating Windows .cmd installer with embedded WG conf (base64), CA cert, Wi-Fi, and auto-toggle."""
    safe_tunnel = sanitize_tunnel_name(tunnel_name)
    conf_b64 = base64.b64encode((conf_text.strip() + "\n").encode("utf-8")).decode("ascii")
    ssid_b64 = base64.b64encode(wifi_ssid.encode("utf-8")).decode("ascii")
    pw_b64 = base64.b64encode(wifi_password.encode("utf-8")).decode("ascii")
    cert_b64 = base64.b64encode(cert_crt_url.encode("utf-8")).decode("ascii")
    dl_b64 = base64.b64encode((download_url or "https://www.wireguard.com/install/").encode("utf-8")).decode("ascii")

    ps_script = f"""$ErrorActionPreference = 'Stop'
$tunnel = '{safe_tunnel}'
$confText = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{conf_b64}'))
$wifiSsid = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{ssid_b64}'))
$wifiPass = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{pw_b64}'))
$certUrl = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{cert_b64}'))
$dlUrl = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{dl_b64}'))

$dir = Join-Path $env:ProgramData 'Infranet-VPN'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$confPath = Join-Path $dir "$tunnel.conf"
$togglePath = Join-Path $dir 'vpn-auto-toggle.ps1'

Write-Host "=== Aktivace VPN ($tunnel) ===" -ForegroundColor Cyan

# 1. Pracovni Wi-Fi profil (volitelne)
if ($wifiSsid -and $wifiPass) {{
  try {{
    $ssidEsc = [Security.SecurityElement]::Escape($wifiSsid)
    $pwEsc = [Security.SecurityElement]::Escape($wifiPass)
    $ssidHex = ([Text.Encoding]::UTF8.GetBytes($wifiSsid) | ForEach-Object {{ $_.ToString('X2') }}) -join ''
    $xml = @"
<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
  <name>$ssidEsc</name>
  <SSIDConfig><SSID><hex>$ssidHex</hex><name>$ssidEsc</name></SSID></SSIDConfig>
  <connectionType>ESS</connectionType><connectionMode>auto</connectionMode>
  <MSM><security><authEncryption><authentication>WPA2PSK</authentication><encryption>AES</encryption><useOneX>false</useOneX></authEncryption><sharedKey><keyType>passPhrase</keyType><protected>false</protected><keyMaterial>$pwEsc</keyMaterial></sharedKey></security></MSM>
</WLANProfile>
"@
    $wlanTmp = Join-Path $env:TEMP "infranet-wlan-$tunnel.xml"
    [IO.File]::WriteAllText($wlanTmp, $xml, [Text.Encoding]::UTF8)
    & netsh wlan add profile filename="$wlanTmp" user=all | Out-Null
    [IO.File]::Delete($wlanTmp)
    Write-Host "[OK] Wi-Fi profil '$wifiSsid' ulozen." -ForegroundColor Green
  }} catch {{
    Write-Host "[WARN] Wi-Fi profil se nepodarilo ulozit: $_" -ForegroundColor Yellow
  }}
}}

# 2. Lokalni CA certifikat (volitelne)
if ($certUrl -match '^https?://') {{
  try {{
    $certTmp = Join-Path $env:TEMP "infranet-ca-$tunnel.crt"
    & curl.exe -fsSL "$certUrl" -o "$certTmp"
    if (Test-Path $certTmp) {{
      Import-Certificate -FilePath $certTmp -CertStoreLocation 'Cert:\\LocalMachine\\Root' | Out-Null
      [IO.File]::Delete($certTmp)
      Write-Host "[OK] Lokalni CA certifikat nainstalovan." -ForegroundColor Green
    }}
  }} catch {{
    Write-Host "[WARN] Certifikat se nepodarilo stahnout: $_" -ForegroundColor Yellow
  }}
}}

# 3. WireGuard klient
$wgExe = Join-Path $env:ProgramFiles 'WireGuard\\wireguard.exe'
if (-not (Test-Path $wgExe)) {{
  Write-Host "[INFO] Instaluji WireGuard pres winget..." -ForegroundColor Cyan
  if (Get-Command winget -ErrorAction SilentlyContinue) {{
    & winget install --id WireGuard.WireGuard -e --accept-package-agreements --accept-source-agreements
  }}
}}
if (-not (Test-Path $wgExe)) {{
  Write-Host "[CHYBA] WireGuard neni nainstalovan. Stahni z: $dlUrl" -ForegroundColor Red
  Start-Process $dlUrl
  Read-Host 'Po instalaci WireGuardu stiskni Enter pro pokracovani'
}}
if (-not (Test-Path $wgExe)) {{
  throw "WireGuard nebyl nalezen v $wgExe"
}}

# 4. Ulozeni osobniho WireGuard profilu a instalace tunelove sluzby
[IO.File]::WriteAllText($confPath, $confText, (New-Object Text.UTF8Encoding($false)))
& icacls "$confPath" /inheritance:r /grant:r "*S-1-5-32-544:(F)" /grant:r "*S-1-5-18:(F)" | Out-Null
$svcName = "WireGuardTunnel`$$tunnel"
if (Get-Service -Name $svcName -ErrorAction SilentlyContinue) {{
  Stop-Service -Name $svcName -Force -ErrorAction SilentlyContinue
  & "$wgExe" /uninstalltunnelservice "$tunnel" | Out-Null
  Start-Sleep -Seconds 1
}}
& "$wgExe" /installtunnelservice "$confPath" | Out-Null
Write-Host "[OK] Tunel '$tunnel' nainstalovan." -ForegroundColor Green

# 5. Auto ON/OFF skript (VYP na pracovni Wi-Fi, ZAP mimo praci)
$toggleCode = @'
param([string]$TunnelName = '{safe_tunnel}', [string]$WorkSsid = '{wifi_ssid.replace("'", "''")}')
$svcName = "WireGuardTunnel`$$TunnelName"
$onWorkWifi = $false
if ($WorkSsid) {{
  $out = & netsh wlan show interfaces 2>$null
  if ($out) {{
    foreach ($line in $out) {{
      if ($line -match '^\\s*SSID\\s*:\\s*(.+)$') {{
        $ssid = $Matches[1].Trim()
        if ($ssid -ieq $WorkSsid) {{ $onWorkWifi = $true }}
      }}
    }}
  }}
}}
$svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
if (-not $svc) {{ exit 0 }}
if ($onWorkWifi) {{
  if ($svc.Status -eq 'Running') {{ Stop-Service -Name $svcName -Force -ErrorAction SilentlyContinue }}
}} else {{
  if ($svc.Status -ne 'Running') {{ Start-Service -Name $svcName -ErrorAction SilentlyContinue }}
}}
'@
[IO.File]::WriteAllText($togglePath, $toggleCode, (New-Object Text.UTF8Encoding($false)))

# 6. Naplanovana uloha (Logon + WLAN connect/disconnect + NetworkProfile change)
$taskName = 'Infranet-VPN-AutoToggle'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$togglePath`""
$tLogon = New-ScheduledTaskTrigger -AtLogOn
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $tLogon -Principal $principal -Settings $settings -Force | Out-Null

try {{
  $task = Get-ScheduledTask -TaskName $taskName
  $cim = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
  $trWlan = New-CimInstance -CimClass $cim -ClientOnly
  $trWlan.Subscription = "<QueryList><Query Id='0' Path='Microsoft-Windows-WLAN-AutoConfig/Operational'><Select Path='Microsoft-Windows-WLAN-AutoConfig/Operational'>*[System[(EventID=8001 or EventID=8003)]]</Select></Query></QueryList>"
  $trWlan.Enabled = $true
  $trNet = New-CimInstance -CimClass $cim -ClientOnly
  $trNet.Subscription = "<QueryList><Query Id='0' Path='Microsoft-Windows-NetworkProfile/Operational'><Select Path='Microsoft-Windows-NetworkProfile/Operational'>*[System[(EventID=10000 or EventID=10001)]]</Select></Query></QueryList>"
  $trNet.Enabled = $true
  $task.Triggers = @($tLogon, $trWlan, $trNet)
  Set-ScheduledTask -InputObject $task | Out-Null
}} catch {{
  Write-Host "[WARN] Event triggery se nepodarilo pridat (logon trigger aktivni)." -ForegroundColor Yellow
}}

# 7. Okamzite pouzit aktualni stav site
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$togglePath"
Write-Host ""
Write-Host "HOTOVO! VPN '$tunnel' je aktivni s automatickym prepinanim (VYP na '$wifiSsid', ZAP mimo praci)." -ForegroundColor Green
Start-Sleep -Seconds 3
"""
    ps_b64 = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    lines = [
        "@echo off",
        "setlocal",
        "echo Spoustim aktivaci VPN jako spravce...",
        "net session >nul 2>&1",
        "if %errorlevel% neq 0 (",
        f'  powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "Start-Process powershell.exe -Verb RunAs -ArgumentList \'-NoProfile -ExecutionPolicy Bypass -EncodedCommand {ps_b64}\'"',
        "  exit /b 0",
        ")",
        f"powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand {ps_b64}",
        "pause",
        "",
    ]
    return "\r\n".join(lines).encode("ascii")


def _build_unix_vpn_installer_sh(
    *,
    tunnel_name: str,
    conf_text: str,
    wifi_ssid: str = "",
    wifi_password: str = "",
    cert_crt_url: str = "",
) -> bytes:
    """Build a self-contained Linux/macOS .sh installer with embedded WG conf (base64), CA cert, Wi-Fi, and auto-toggle."""
    safe_tunnel = sanitize_tunnel_name(tunnel_name)
    conf_b64 = base64.b64encode((conf_text.strip() + "\n").encode("utf-8")).decode("ascii")
    ssid_b64 = base64.b64encode(wifi_ssid.encode("utf-8")).decode("ascii")
    pw_b64 = base64.b64encode(wifi_password.encode("utf-8")).decode("ascii")
    cert_b64 = base64.b64encode(cert_crt_url.encode("utf-8")).decode("ascii")

    script = f"""#!/usr/bin/env bash
set -euo pipefail

TUNNEL="{safe_tunnel}"
CONF_B64="{conf_b64}"
WIFI_SSID="$(printf '%s' '{ssid_b64}' | base64 -d 2>/dev/null || printf '%s' '{ssid_b64}' | base64 -D)"
WIFI_PASS="$(printf '%s' '{pw_b64}' | base64 -d 2>/dev/null || printf '%s' '{pw_b64}' | base64 -D)"
CERT_URL="$(printf '%s' '{cert_b64}' | base64 -d 2>/dev/null || printf '%s' '{cert_b64}' | base64 -D)"

OS="$(uname -s)"
if [[ "${{OS}}" == "Darwin" ]]; then
  OUT_CONF="${{HOME}}/Downloads/${{TUNNEL}}.conf"
  printf '%s' "${{CONF_B64}}" | base64 -D > "${{OUT_CONF}}"
  chmod 600 "${{OUT_CONF}}"
  echo "[OK] Profil uložen do: ${{OUT_CONF}}"
  echo "Otevři aplikaci WireGuard → Import tunnel(s) from file → vyber ${{OUT_CONF}}."
  exit 0
fi

if [[ "${{EUID}}" -ne 0 ]]; then
  exec sudo bash "$0" "$@"
fi

# 1. Instalace wireguard-tools pokud chybí
if ! command -v wg-quick >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update && apt-get install -y wireguard-tools
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y wireguard-tools
  elif command -v pacman >/dev/null 2>&1; then
    pacman -Sy --noconfirm wireguard-tools
  fi
fi

# 2. Lokální CA certifikát (volitelně)
if [[ -n "${{CERT_URL}}" ]] && command -v curl >/dev/null 2>&1; then
  if [[ -d /usr/local/share/ca-certificates ]] && command -v update-ca-certificates >/dev/null 2>&1; then
    curl -fsSL "${{CERT_URL}}" -o "/usr/local/share/ca-certificates/infranet-ca.crt" && update-ca-certificates || true
  elif [[ -d /etc/pki/ca-trust/source/anchors ]] && command -v update-ca-trust >/dev/null 2>&1; then
    curl -fsSL "${{CERT_URL}}" -o "/etc/pki/ca-trust/source/anchors/infranet-ca.crt" && update-ca-trust || true
  fi
fi

# 3. Uložení WireGuard profilu
install -d -m 700 /etc/wireguard
printf '%s' "${{CONF_B64}}" | base64 -d > "/etc/wireguard/${{TUNNEL}}.conf"
chmod 600 "/etc/wireguard/${{TUNNEL}}.conf"
echo "[OK] Profil uložen: /etc/wireguard/${{TUNNEL}}.conf"

# 4. Pracovní Wi-Fi + auto-přepínání přes NetworkManager dispatcher
if command -v nmcli >/dev/null 2>&1 && [[ -n "${{WIFI_SSID}}" ]]; then
  if [[ -n "${{WIFI_PASS}}" ]]; then
    nmcli device wifi connect "${{WIFI_SSID}}" password "${{WIFI_PASS}}" >/dev/null 2>&1 || true
  fi
  DISP="/etc/NetworkManager/dispatcher.d/99-${{TUNNEL}}-auto"
  cat > "${{DISP}}" <<'EOF'
#!/usr/bin/env bash
TUNNEL="{safe_tunnel}"
WORK_SSID="$(printf '%s' '{ssid_b64}' | base64 -d 2>/dev/null || true)"
ACTIVE_SSIDS="$(nmcli -t -f ACTIVE,SSID dev wifi 2>/dev/null | grep '^yes:' | cut -d: -f2- || true)"
if [[ -n "${{WORK_SSID}}" ]] && echo "${{ACTIVE_SSIDS}}" | grep -Fxq "${{WORK_SSID}}"; then
  wg-quick down "${{TUNNEL}}" >/dev/null 2>&1 || true
else
  wg-quick up "${{TUNNEL}}" >/dev/null 2>&1 || true
fi
EOF
  chmod 755 "${{DISP}}"
  bash "${{DISP}}" || true
  echo "[OK] Auto-přepínání VPN nainstalováno (VYP na '${{WIFI_SSID}}', ZAP mimo práci)."
else
  wg-quick up "${{TUNNEL}}" || true
  echo "[OK] VPN tunel '${{TUNNEL}}' spuštěn."
fi
"""
    return script.replace("\r\n", "\n").encode("utf-8")


def _page_shell(
    title: str,
    body: str,
    session: dict[str, Any] | None = None,
    show_nav: bool = True,
    brand_name: str = "Infranet",
    active_nav: str = "",
    logo_url: str = "",
    logo_dark_url: str = "",
) -> bytes:
    esc_title = html.escape(title)
    esc_brand = html.escape(brand_name or "Infranet")
    pic_html = _render_logo_picture(logo_url, logo_dark_url, css_class="brand-logo", alt="HWLab")
    wrap_cls = "brand-logo-wrap no-pill" if logo_dark_url else "brand-logo-wrap"
    logo_html = f"<span class='{wrap_cls}'>{pic_html}</span>" if pic_html else ""
    nav_html = ""
    if show_nav:
        def _nav_link(href: str, label: str, key: str) -> str:
            cls = " class='active'" if active_nav == key else ""
            return f"<a href='{href}'{cls}>{label}</a>"

        is_admin = session is None or bool(session.get("is_admin"))
        admin_links = (
            _nav_link("/accounts", "Správa účtů", "accounts")
            + _nav_link("/admin/plan", "Nastavení", "admin")
            if is_admin
            else ""
        )
        if session is not None:
            uname = html.escape(str(session.get("name") or session.get("email") or ""))
            user_box = (
                f"<span style='margin-left:auto;display:flex;gap:0.75rem;align-items:center'>"
                f"<small class='muted'>{uname}</small>"
                f"<form method='post' action='/logout' style='margin:0'><button class='btn secondary sm' type='submit'>Odhlásit</button></form>"
                f"</span>"
            )
        else:
            user_box = (
                "<span style='margin-left:auto'>"
                "<a class='btn secondary sm' href='/login'>Přihlásit se</a>"
                "</span>"
            )
        nav_html = (
            "<nav>"
            f"<a class='brand' href='/'>{logo_html}<span class='brand-title'>{esc_brand}</span></a>"
            + _nav_link("/", "Docházka", "dashboard")
            + _nav_link("/enroll", "Registrace", "enroll")
            + _nav_link("/cert", "Certifikát &amp; síť", "cert")
            + admin_links
            + user_box
            + "</nav>"
        )
    filament_bg = (
        "url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='180' height='180' viewBox='0 0 180 180'%3E"
        "%3Cg transform='rotate(-30 90 90)' fill='none' stroke='%23EE4037' stroke-opacity='0.06' stroke-width='6' stroke-linecap='round' stroke-linejoin='round'%3E"
        "%3Cpath d='M10 30 H140 A10 10 0 0 1 140 50 H40 A10 10 0 0 0 40 70 H140 A10 10 0 0 1 140 90 H40 A10 10 0 0 0 40 110 H160'/%3E"
        "%3C/g%3E%3C/svg%3E\")"
    )
    doc = f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc_title} – {esc_brand}</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Chakra+Petch:wght@600;700&family=Roboto:wght@400;500;700&display=swap" rel="stylesheet">
  <style>
    :root {{
      color-scheme: light dark;
      --hw-yellow: #FBB142;
      --hw-orange: #F79420;
      --hw-red: #EE4037;
      --hw-red-hover: #D6332A;
      --hw-green: #00A95D;
      --hw-blue: #00C0F3;
      --bg: #F7F7F7;
      --surface: #FFFFFF;
      --surface-alt: #F0F0F0;
      --text: #1A1A1A;
      --muted: #666666;
      --border: #E0E0E0;
      --font-head: 'Chakra Petch', 'Segoe UI', system-ui, sans-serif;
      --font-body: 'Roboto', system-ui, -apple-system, 'Segoe UI', sans-serif;
      font-family: var(--font-body);
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #141414;
        --surface: #1E1E1E;
        --surface-alt: #262626;
        --text: #FFFFFF;
        --muted: #B3B3B3;
        --border: #333333;
      }}
    }}
    body {{
      max-width: 1060px;
      margin: 0 auto;
      padding: 1.5rem 1rem 2.5rem;
      line-height: 1.5;
      background-color: var(--bg);
      background-image: {filament_bg};
      color: var(--text);
      font-family: var(--font-body);
      font-weight: 400;
    }}
    h1, h2, h3, .brand-title, .stat .num, .code-box, details > summary {{
      font-family: var(--font-head);
      font-weight: 700;
      letter-spacing: 0.01em;
    }}
    h1, h2 {{ margin-top: 0; }}
    h1 {{ color: var(--text); font-size: 1.65rem; }}
    h2 {{ font-size: 1.2rem; }}
    strong, th, label {{ font-weight: 500; }}
    a {{ color: var(--hw-red); }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 1.25rem;
      margin-bottom: 1.25rem;
      box-shadow: 0 1px 3px #00000010;
    }}
    .btn {{
      display: inline-block;
      padding: 0.55rem 1rem;
      border-radius: 6px;
      border: 1px solid var(--hw-red);
      background: var(--hw-red);
      color: #FFFFFF;
      text-decoration: none;
      cursor: pointer;
      font-family: var(--font-body);
      font-weight: 500;
      font-size: 0.94rem;
      transition: background 0.15s ease, border-color 0.15s ease;
    }}
    .btn:hover {{ background: var(--hw-red-hover); border-color: var(--hw-red-hover); }}
    .btn.secondary {{ background: transparent; color: var(--hw-red); border-color: var(--hw-red); }}
    .btn.secondary:hover {{ background: #EE403715; }}
    .btn.sm {{ padding: 0.28rem 0.65rem; font-size: 0.82rem; }}
    .badge {{ display: inline-block; padding: 0.15rem 0.55rem; border-radius: 999px; font-size: 0.82rem; font-weight: 500; border: 1px solid var(--border); background: var(--surface-alt); color: var(--text); }}
    .ok {{ background: #00A95D1F; border-color: var(--hw-green); color: #007A43; }}
    .warn {{ background: #FBB14229; border-color: var(--hw-orange); color: #9E5A00; }}
    .err {{ background: #EE40371F; border-color: var(--hw-red); color: #C92A22; }}
    @media (prefers-color-scheme: dark) {{
      .ok {{ color: #4CE09B; }}
      .warn {{ color: #FFC66D; }}
      .err {{ color: #FF7870; }}
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.92rem; }}
    th, td {{ text-align: left; padding: 0.55rem 0.5rem; border-bottom: 1px solid var(--border); vertical-align: top; }}
    th {{ font-family: var(--font-head); font-weight: 700; font-size: 0.84rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }}
    label {{ display: block; margin-top: 0.9rem; }}
    input, select, textarea {{ width: 100%; box-sizing: border-box; padding: 0.5rem 0.6rem; margin-top: 0.25rem; border: 1px solid var(--border); border-radius: 6px; font: inherit; background: var(--surface); color: var(--text); }}
    input:focus, select:focus, textarea:focus {{ outline: 2px solid #EE403755; border-color: var(--hw-red); }}
    pre {{ background: var(--surface-alt); border: 1px solid var(--border); padding: 0.75rem; border-radius: 6px; overflow-x: auto; font-size: 0.84rem; margin: 0.4rem 0; }}
    .code-box {{ font-size: 1.5rem; letter-spacing: 0.15em; padding: 0.6rem 1rem; display: inline-block; border: 2px dashed var(--hw-red); border-radius: 8px; margin: 0.5rem 0; }}
    nav {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-bottom: 3px solid var(--hw-red);
      border-radius: 10px;
      margin-bottom: 1.5rem;
      padding: 0.65rem 1rem;
      display: flex;
      gap: 0.55rem;
      align-items: center;
      flex-wrap: wrap;
      box-shadow: 0 2px 6px #00000010;
    }}
    nav .brand {{
      display: inline-flex;
      align-items: center;
      gap: 0.6rem;
      text-decoration: none;
      color: var(--text);
      padding: 0.1rem 0.35rem 0.1rem 0;
      margin-right: 0.35rem;
    }}
    .brand-logo-wrap {{
      display: inline-flex;
      align-items: center;
      background: #FFFFFF;
      border-radius: 6px;
      padding: 4px 8px;
      border: 1px solid #00000012;
    }}
    .brand-logo-wrap.no-pill {{
      background: transparent;
      border-color: transparent;
      padding: 2px 4px;
    }}
    .brand-logo {{ height: 30px; width: auto; display: block; }}
    .brand-logo-lg {{ height: 54px; width: auto; display: block; margin: 0 auto; }}
    .login-logo {{ display: inline-flex; background: #FFFFFF; padding: 8px 14px; border-radius: 8px; border: 1px solid #00000014; margin-bottom: 0.85rem; }}
    .login-logo.no-pill {{ background: transparent; border-color: transparent; padding: 4px 0; }}
    nav .brand-title {{ font-size: 1.2rem; color: var(--hw-red); }}
    nav a {{ text-decoration: none; padding: 0.32rem 0.65rem; border-radius: 6px; color: var(--text); font-weight: 500; }}
    nav a:hover {{ background: #EE403714; color: var(--hw-red); }}
    nav a.active {{ background: var(--hw-red); color: #FFFFFF; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 0.75rem; }}
    .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 0.75rem; margin-bottom: 1.25rem; }}
    .stat {{ background: var(--surface-alt); border: 1px solid var(--border); border-top: 3px solid var(--hw-red); border-radius: 8px; padding: 0.85rem 1rem; }}
    .stat .num {{ font-size: 1.5rem; line-height: 1.2; color: var(--text); }}
    .cmd-row {{ display: flex; gap: 0.5rem; align-items: stretch; margin-bottom: 0.6rem; }}
    .cmd-row pre {{ flex: 1; margin: 0; font-size: 0.82rem; }}
    .checks {{ display: flex; gap: 1.25rem; align-items: center; margin-top: 0.75rem; flex-wrap: wrap; }}
    .checks label {{ display: flex; gap: 0.4rem; align-items: center; font-weight: 400; margin-top: 0; cursor: pointer; }}
    .checks input {{ width: auto; margin-top: 0; }}
    details.card summary, details.adv summary {{ cursor: pointer; list-style-position: inside; }}
    details.adv {{ margin-top: 1rem; padding: 0.75rem 1rem; border: 1px dashed var(--border); border-radius: 8px; background: var(--surface-alt); }}
    .table-wrap {{ overflow-x: auto; }}
    .status-msg {{ display: none; margin-top: 0.75rem; padding: 0.65rem 0.9rem; border-radius: 8px; border: 1px solid var(--border); background: var(--surface-alt); font-size: 0.92rem; }}
    .status-msg.show {{ display: block; }}
    .status-msg.ok {{ background: #00A95D1A; border-color: var(--hw-green); color: var(--text); }}
    .status-msg.warn {{ background: #FBB14224; border-color: var(--hw-orange); color: var(--text); }}
    .status-msg.err {{ background: #EE40371A; border-color: var(--hw-red); color: var(--text); }}
    .sec-label {{ display: block; margin: 0.85rem 0 0.25rem; font-family: var(--font-head); font-size: 0.84rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }}
    .live-preview {{ margin-top: 0.75rem; padding: 0.55rem 0.85rem; border-radius: 8px; background: var(--surface-alt); border-left: 3px solid var(--hw-red); font-size: 0.9rem; }}
    small.muted {{ color: var(--muted); }}
    code {{ background: var(--surface-alt); padding: 0.08rem 0.32rem; border-radius: 4px; font-size: 0.88em; }}
  </style>
</head>
<body>
  {nav_html}
  {body}
</body>
</html>"""
    return doc.encode("utf-8")


def _parse_bearer_token(auth_header: str) -> str:
    if not auth_header:
        return ""
    parts = auth_header.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def _parse_multipart_form(
    content_type: str,
    body: bytes,
) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    """Parse multipart/form-data using stdlib email.parser (no cgi dependency)."""
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header + body)
    if not msg.is_multipart():
        raise ValueError("Neplatný formát multipart/form-data.")

    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            files[name] = (filename, payload)
        else:
            charset = part.get_content_charset() or "utf-8"
            fields[name] = payload.decode(charset, errors="replace").strip()
    return fields, files


def _format_plan_badge(plan: dict[str, Any] | None) -> str:
    if not isinstance(plan, dict):
        return ""
    weekly = plan.get("weekly_hours_target")
    fte = plan.get("fte")
    if weekly is None and fte is None:
        return ""
    try:
        weekly_str = f"{float(weekly or 0):g}"
        fte_str = f"{float(fte or 0):.2f}"
    except (TypeError, ValueError):
        return ""
    return html.escape(f"{weekly_str} h/týdně ({fte_str})")


def _build_ideal_week_card(plan: dict[str, Any] | None) -> str:
    if not isinstance(plan, dict):
        return ""
    period_label = html.escape(str(plan.get("period_label") or plan.get("period") or "—"))
    tpl_raw = str(plan.get("template_type") or "")
    tpl_label = "Pedagogická" if tpl_raw == "pedagogical" else ("Ne-pedagogická" if tpl_raw == "non_pedagogical" else html.escape(tpl_raw or "—"))
    fte_val = float(plan.get("fte") or 0.0)
    weekly_val = float(plan.get("weekly_hours_target") or 0.0)
    days = plan.get("days") if isinstance(plan.get("days"), dict) else {}
    totals = plan.get("totals") if isinstance(plan.get("totals"), dict) else {}

    day_cells = []
    for key, label in (
        ("mon", "Po"),
        ("tue", "Út"),
        ("wed", "St"),
        ("thu", "Čt"),
        ("fri", "Pá"),
        ("sat", "So"),
        ("sun", "Ne"),
    ):
        hrs = float((days.get(key) or {}).get("planned_hours") or 0.0)
        day_cells.append(f"<td>{label}: <strong>{hrs:g} h</strong></td>")

    cat_line = ""
    if tpl_raw == "pedagogical":
        pvc = float(totals.get("pvc") or 0.0)
        dc = float(totals.get("dc") or 0.0)
        prip = float(totals.get("priprava") or 0.0)
        cat_line = (
            f"<p>Kategorie: PVČ <strong>{pvc:g} h</strong> | "
            f"DČ <strong>{dc:g} h</strong> | "
            f"Příprava <strong>{prip:g} h</strong></p>"
        )

    warnings = validate_ideal_week(plan)
    warn_html = ""
    if warnings:
        items = "".join(f"<li>{html.escape(w)}</li>" for w in warnings)
        warn_html = f"<p><strong style='color:#9c7400'>Upozornění:</strong></p><ul>{items}</ul>"

    return (
        "<div class='card'>"
        "<h2>Plán pracovní doby (ideální týden)</h2>"
        f"<p>Období: <strong>{period_label}</strong> | Šablona: <strong>{tpl_label}</strong> | "
        f"Úvazek: <strong>{fte_val:.2f}</strong> ({weekly_val:g} h/týdně)</p>"
        f"<table><tbody><tr>{''.join(day_cells)}</tr></tbody></table>"
        f"{cat_line}"
        f"{warn_html}"
        "</div>"
    )


def _safe_http_url(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return text
    return ""


def _build_connection_card(site: SiteConfig, include_cert_link: bool = True) -> str:
    vpn = site.vpn
    cert_url = _safe_http_url(site.cert_url) if include_cert_link else ""
    wiki_url = _safe_http_url(vpn.wiki_url or site.wiki_url)
    dl_url = _safe_http_url(vpn.download_url)

    if not vpn.enabled and not cert_url:
        return ""

    if vpn.enabled:
        proto = html.escape(vpn.protocol or "WireGuard")
        summary_title = f"🔒 Připojení z domova přes VPN ({proto})" + (" &amp; lokální certifikát" if cert_url else "")
    else:
        summary_title = "🔒 Lokální certifikát pro HTTPS"

    parts: list[str] = []
    if vpn.enabled:
        title_esc = html.escape(vpn.title or f"Připojení z domova přes VPN ({vpn.protocol})")
        tunnel_badge = " <span class='badge ok'>Split-tunnel</span>" if vpn.split_tunnel else ""
        parts.append(f"<h3 style='margin:0.6rem 0 0.4rem'>{title_esc}{tunnel_badge}</h3>")
        if vpn.summary:
            parts.append(f"<p>{html.escape(vpn.summary)}</p>")
        if vpn.contact:
            parts.append(f"<p><strong>Jak získat přístup:</strong> {html.escape(vpn.contact)}</p>")
        if dl_url:
            parts.append(
                f"<p><strong>Aplikace:</strong> <a href='{html.escape(dl_url)}' target='_blank' rel='noopener'>"
                f"{html.escape(dl_url)}</a></p>"
            )
        for label, steps in (
            ("Windows", vpn.steps_windows),
            ("Linux", vpn.steps_linux),
            ("Mobil (Android / iOS)", vpn.steps_mobile),
        ):
            if steps:
                items = "".join(f"<li>{html.escape(step)}</li>" for step in steps)
                parts.append(f"<p style='margin-bottom:0.25rem'><strong>{label}:</strong></p><ul style='margin-top:0.25rem'>{items}</ul>")
        if vpn.local_wifi_note:
            parts.append(f"<p><small class='muted'>{html.escape(vpn.local_wifi_note)}</small></p>")

    links: list[str] = []
    if wiki_url and vpn.enabled:
        links.append(
            f"<a class='btn secondary' href='{html.escape(wiki_url)}' target='_blank' rel='noopener'>📖 Podrobný návod VPN ve Wiki</a>"
        )
    if cert_url:
        links.append(
            f"<a class='btn secondary' href='{html.escape(cert_url)}' target='_blank' rel='noopener'>🔐 Nainstalovat lokální HTTPS certifikát</a>"
        )
    if links:
        parts.append(f"<p style='display:flex;gap:0.5rem;flex-wrap:wrap;margin-top:0.75rem'>{''.join(links)}</p>")

    return f"<details class='card'><summary>{summary_title}</summary>{''.join(parts)}</details>"


def _build_user_enroll_package(
    cfg: AppConfig,
    site: SiteConfig,
    user_data: dict[str, Any],
    *,
    tz_name: str = "Europe/Prague",
    include_site: bool = True,
    include_enroll_code: bool = True,
    include_wifi_password: bool = True,
    wg_profile: WireGuardProfile | None = None,
) -> dict[str, Any]:
    package: dict[str, Any] = {
        "schema": "ddmp6-dochazka-enroll/v1",
        "generated_at": datetime.now(ZoneInfo(tz_name)).replace(microsecond=0).isoformat(),
        "instructions": {
            "human_guide": "client/README.md",
            "agent_guide": "AGENTS.md",
            "windows_script": "client/setup-user.ps1 -ConfigFile .\\<user_id>.enroll.json",
            "unix_script": "bash client/setup-user.sh ./<user_id>.enroll.json",
            "steps": [
                "Spusť uživatelský instalační skript (client/setup-user.ps1 na Windows nebo client/setup-user.sh na Linux/macOS) — uloží pracovní Wi-Fi, nastaví osobní WireGuard VPN s automatickým přepínáním (VYP na pracovní Wi-Fi, ZAP mimo ni), nainstaluje lokální CA certifikát a provede registraci.",
                "Případně nahraj tento soubor ručně na '<portal_url>/enroll' (nebo jej předej AI agentovi: POST '<portal_url>/api/enroll/import' se start_login=true).",
                "Pokud máš auth_mode='own', dokonči přihlášení k Microsoft 365 (Device Code nebo tlačítko PKCE na '/enroll/<user_id>').",
            ],
        },
        "user": user_data,
    }
    if include_site:
        sdict = site_config_to_dict(site)
        package["portal_url"] = sdict["portal_url"]
        package["cert_url"] = sdict["cert_url"]
        if sdict.get("cert_crt_url"):
            package["cert_crt_url"] = sdict["cert_crt_url"]
        package["wiki_url"] = sdict["wiki_url"]
        package["local_wifi_name"] = sdict["local_wifi_name"]
        if include_wifi_password and sdict.get("local_wifi_password"):
            package["local_wifi_password"] = sdict["local_wifi_password"]
        package["vpn"] = sdict["vpn"]
    if wg_profile is not None and wg_profile.conf_text.strip():
        package["vpn_tunnel_name"] = sanitize_tunnel_name(site.vpn.tunnel_name or wg_profile.tunnel_name)
        package["vpn_client_conf"] = wg_profile.conf_text
        package["vpn_auto_switch"] = True
    if include_enroll_code and cfg.team.enroll_code:
        package["enroll_code"] = cfg.team.enroll_code
    return package


def _safe_try_ha_entities(cfg: AppConfig) -> list[dict[str, str]]:
    if not cfg.home_assistant.url or not cfg.home_assistant.token:
        return []
    try:
        return HomeAssistantClient(cfg.home_assistant, timeout=5).discover_presence_entities()
    except Exception:  # noqa: BLE001
        return []


def _safe_try_lan_devices(cfg: AppConfig) -> list[dict[str, str]]:
    try:
        # Passive read only (no UDP probe or DNS) so /enroll loads immediately
        return discover_lan_devices(
            dhcp_leases_paths=list(cfg.presence.dhcp_leases_paths),
            interface=cfg.presence.lan_interface,
            probe_cidr="",
            resolve_hostnames=False,
        )
    except Exception:  # noqa: BLE001
        return []


def create_server(
    cfg: AppConfig,
    host: str | None = None,
    port: int | None = None,
    flow_manager: DeviceFlowManager | None = None,
) -> ThreadingHTTPServer:
    registry = UserRegistry(cfg.team.users_dir)
    flows = flow_manager or DeviceFlowManager(cfg, registry)
    auth_users_path = cfg.team.auth_users_path or (cfg.team.users_dir.parent / "auth_users.json")
    shared_plan_path = cfg.team.shared_plan_path or (cfg.team.users_dir.parent / "shared_ideal_week.xlsx")
    site_config_path = cfg.team.site_config_path or (cfg.team.users_dir.parent / "site_config.json")
    wg_profiles_path = cfg.team.wireguard_profiles_path or (cfg.team.users_dir.parent / "wireguard_profiles.json")
    wg_status_path = cfg.team.wireguard_status_path or (cfg.team.users_dir.parent / "wireguard_status.json")
    account_meta_path = cfg.team.account_meta_path or (cfg.team.users_dir.parent / "account_meta.json")
    cert_assets_dir = cfg.team.cert_assets_dir
    auth_store = WebAuthStore(auth_users_path)
    wg_store = WireGuardStore(wg_profiles_path)
    wg_status_store = WireGuardStatusStore(wg_status_path)
    account_meta_store = AccountMetaStore(account_meta_path)
    session_secret = cfg.team.session_secret or cfg.team.enroll_code or secrets.token_hex(24)
    sessions = SessionManager(session_secret)
    bind_host = host if host is not None else cfg.team.web_host
    bind_port = port if port is not None else cfg.team.web_port
    tz = ZoneInfo(cfg.scheduler.timezone)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            print(f"[WEB] {self.address_string()} - {format % args}", flush=True)

        def _site_config(self) -> SiteConfig:
            return load_site_config(site_config_path)

        def _is_login_active(self) -> bool:
            return bool(cfg.team.login_required or auth_store.has_accounts())

        def _current_session(self) -> dict[str, Any] | None:
            raw_tok = parse_cookie_header(self.headers.get("Cookie", ""))
            return sessions.verify_token(raw_tok)

        def _has_valid_api_bearer(self) -> bool:
            provided = (
                _parse_bearer_token(self.headers.get("Authorization", ""))
                or self.headers.get("X-Enroll-Code", "").strip()
            )
            if not provided:
                return False
            if cfg.team.enroll_code and hmac.compare_digest(provided, cfg.team.enroll_code):
                return True
            for u in registry.list_users():
                if u.webhook_token and hmac.compare_digest(provided, u.webhook_token):
                    return True
            return False

        def _require_login_html(self, target_path: str) -> bool:
            if not self._is_login_active():
                return True
            if self._current_session() is not None:
                return True
            nxt = urllib.parse.quote(target_path or "/", safe="/?=&")
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", f"/login?next={nxt}")
            self.end_headers()
            return False

        def _require_login_api(self) -> bool:
            if not self._is_login_active():
                return True
            if self._current_session() is not None or self._has_valid_api_bearer():
                return True
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
            return False

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            payload: bytes,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def _brand_logo_urls(self) -> tuple[str, str]:
            site = self._site_config()
            def _exists(fname_raw: str) -> bool:
                fname = (fname_raw or "").strip()
                if not fname or "/" in fname or "\\" in fname or ".." in fname:
                    return False
                if cert_assets_dir is None or not cert_assets_dir.is_dir():
                    return False
                target = (cert_assets_dir / fname).resolve()
                try:
                    target.relative_to(cert_assets_dir.resolve())
                except ValueError:
                    return False
                return target.is_file()

            light = "/brand/logo" if _exists(site.brand_logo_filename) else ""
            dark = "/brand/logo-dark" if _exists(site.brand_logo_dark_filename) else ""
            return light, dark

        def _handle_brand_logo(self, dark: bool = False) -> None:
            site = self._site_config()
            fname = ((site.brand_logo_dark_filename if dark else site.brand_logo_filename) or "").strip()
            if not fname or "/" in fname or "\\" in fname or ".." in fname:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            ext_map = {".png": "image/png", ".svg": "image/svg+xml", ".webp": "image/webp"}
            suffix = os.path.splitext(fname)[1].lower()
            if suffix not in ext_map or cert_assets_dir is None or not cert_assets_dir.is_dir():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            target = (cert_assets_dir / fname).resolve()
            try:
                target.relative_to(cert_assets_dir.resolve())
            except ValueError:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            if not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            self._send_bytes(
                HTTPStatus.OK,
                ext_map[suffix],
                target.read_bytes(),
                extra_headers={"Cache-Control": "public, max-age=3600"},
            )

        def _client_ip(self) -> str:
            real_ip = (self.headers.get("X-Real-IP") or "").strip()
            if real_ip:
                return real_ip
            xff = (self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                return xff.split(",", 1)[0].strip()
            if self.client_address:
                return str(self.client_address[0]).strip()
            return ""

        def _is_request_via_vpn(self, my_wg: WireGuardProfile | None, site: SiteConfig) -> bool:
            raw_ip = self._client_ip()
            if not raw_ip:
                return False
            try:
                cip = ipaddress.ip_address(raw_ip)
            except ValueError:
                return False
            if my_wg is not None and my_wg.address:
                try:
                    wg_ip = ipaddress.ip_address(my_wg.address.split("/", 1)[0].strip())
                    if cip == wg_ip:
                        return True
                    if isinstance(cip, ipaddress.IPv4Address) and isinstance(wg_ip, ipaddress.IPv4Address):
                        net = ipaddress.ip_network(f"{wg_ip}/24", strict=False)
                        if cip in net:
                            return True
                except ValueError:
                    pass
            if site.vpn.subnet_cidr:
                try:
                    sub_net = ipaddress.ip_network(site.vpn.subnet_cidr.strip(), strict=False)
                    if cip in sub_net:
                        return True
                except ValueError:
                    pass
            return False

        def _send_html(
            self,
            status: int,
            title: str,
            body: str,
            show_nav: bool = True,
            active_nav: str = "",
        ) -> None:
            sess = self._current_session()
            brand = self._site_config().portal_name or "Infranet"
            light_logo, dark_logo = self._brand_logo_urls()
            self._send_bytes(
                status,
                "text/html; charset=utf-8",
                _page_shell(
                    title,
                    body,
                    session=sess,
                    show_nav=show_nav,
                    brand_name=brand,
                    active_nav=active_nav,
                    logo_url=light_logo,
                    logo_dark_url=dark_logo,
                ),
            )

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", payload)

        def _read_body(self, max_bytes: int = 256 * 1024) -> bytes:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return b""
            if length > max_bytes:
                raise ValueError("Požadavek je příliš velký.")
            return self.rfile.read(length)

        def _safe_next(self, raw: str) -> str:
            if raw and raw.startswith("/") and not raw.startswith("//"):
                return raw
            return "/"

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = urllib.parse.parse_qs(parsed.query)

            if path == "/healthz":
                users = registry.list_users()
                self._send_json(HTTPStatus.OK, {"status": "ok", "users": len(users)})
                return

            if path == "/brand/logo":
                self._handle_brand_logo(dark=False)
                return

            if path == "/brand/logo-dark":
                self._handle_brand_logo(dark=True)
                return

            if path == "/cert":
                self._handle_cert_portal()
                return

            if path == "/cert/health":
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    b'{"ok":true}',
                    extra_headers={"Access-Control-Allow-Origin": "*"},
                )
                return

            m_asset = _CERT_ASSET_RE.match(path)
            if m_asset:
                self._handle_cert_asset(m_asset.group(1))
                return

            if path == "/login":
                nxt = self._safe_next(query.get("next", ["/"])[0])
                self._handle_login_form(next_url=nxt)
                return

            m_status = _ENROLL_STATUS_RE.match(path)
            if m_status:
                if not self._require_login_api():
                    return
                self._handle_enroll_status_api(m_status.group(1))
                return

            m_short = _USER_SHORTFALL_RE.match(path)
            if m_short:
                if not self._require_login_api():
                    return
                month_param = query.get("month", [""])[0]
                self._handle_user_shortfall_api(m_short.group(1), month_param)
                return

            m_uset = _USER_SETTINGS_RE.match(path)
            if m_uset:
                self._handle_user_settings_get_api(m_uset.group(1))
                return

            if path == "/api/me/vpn.conf":
                self._handle_my_vpn_conf()
                return

            if path == "/api/me/install-vpn.cmd":
                self._handle_my_vpn_installer_cmd()
                return

            if path == "/api/me/install-vpn.sh":
                self._handle_my_vpn_installer_sh()
                return

            if path == "/api/me/enroll.json":
                self._handle_my_enroll_json()
                return

            if not self._require_login_html(self.path):
                return

            if path == "/":
                self._handle_dashboard()
                return

            if path == "/enroll":
                self._handle_enroll_form()
                return

            if path == "/enroll/template.json":
                self._handle_enroll_template_json()
                return

            if path == "/accounts":
                self._handle_accounts_page()
                return

            if path == "/admin/accounts/vpn-conf":
                email_param = query.get("email", [""])[0]
                self._handle_admin_account_vpn_conf(email_param)
                return

            if path == "/admin/plan":
                self._handle_admin_plan_form()
                return

            m_page = _ENROLL_PAGE_RE.match(path)
            if m_page:
                show_token = query.get("new", [""])[0] == "1"
                saved_flag = query.get("saved", [""])[0]
                self._handle_enroll_detail(m_page.group(1), show_token=show_token, saved_flag=saved_flag)
                return

            self._send_html(HTTPStatus.NOT_FOUND, "Nenalezeno", "<div class='card'><h1>404 – Nenalezeno</h1></div>")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            if path == "/cert":
                self._handle_cert_portal()
                return

            if path == "/cert/health":
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    b'{"ok":true}',
                    extra_headers={"Access-Control-Allow-Origin": "*"},
                )
                return

            m_asset = _CERT_ASSET_RE.match(path)
            if m_asset:
                self._handle_cert_asset(m_asset.group(1))
                return

            if path == "/login":
                self._handle_login_submit()
                return

            if path == "/logout":
                self._handle_logout()
                return

            if path == "/api/nfc/scan":
                self._handle_nfc_scan()
                return

            m_wh = _WEBHOOK_RE.match(path)
            if m_wh:
                self._handle_webhook(m_wh.group(1), m_wh.group(2))
                return

            if path == "/enroll":
                if not self._require_login_html("/enroll"):
                    return
                self._handle_enroll_submit()
                return

            if path == "/enroll/import":
                if not self._require_login_html("/enroll"):
                    return
                self._handle_enroll_import_form()
                return

            if path == "/api/enroll/import":
                self._handle_enroll_import_api()
                return

            if path == "/accounts":
                self._handle_accounts_page()
                return

            if path == "/admin/accounts/vpn-conf":
                email_param = query.get("email", [""])[0]
                self._handle_admin_account_vpn_conf(email_param)
                return

            if path == "/admin/plan":
                if not self._require_login_html("/admin/plan"):
                    return
                self._handle_admin_plan_submit()
                return

            if path == "/admin/site":
                if not self._require_login_html("/admin/plan"):
                    return
                self._handle_admin_site_submit()
                return

            if path == "/admin/generate-config":
                if not self._require_login_html("/admin/plan"):
                    return
                self._handle_admin_generate_config()
                return

            if path == "/admin/accounts/toggle":
                if not self._require_login_html("/accounts"):
                    return
                self._handle_admin_account_toggle()
                return

            if path == "/admin/accounts/employment":
                if not self._require_login_html("/accounts"):
                    return
                self._handle_admin_account_employment()
                return

            m_pkce_start = _ENROLL_PKCE_START_RE.match(path)
            if m_pkce_start:
                if not self._require_login_html(path):
                    return
                self._handle_pkce_start(m_pkce_start.group(1))
                return

            m_pkce_done = _ENROLL_PKCE_COMPLETE_RE.match(path)
            if m_pkce_done:
                if not self._require_login_html(path):
                    return
                self._handle_pkce_complete(m_pkce_done.group(1))
                return

            m_settings = _ENROLL_SETTINGS_RE.match(path)
            if m_settings:
                if not self._require_login_html(path):
                    return
                self._handle_enroll_settings_submit(m_settings.group(1))
                return

            m_uset = _USER_SETTINGS_RE.match(path)
            if m_uset:
                self._handle_user_settings_post_api(m_uset.group(1))
                return

            m_topup = _USER_TOPUP_RE.match(path)
            if m_topup:
                self._handle_user_topup_api(m_topup.group(1))
                return

            m_log = _USER_LOG_HOURS_RE.match(path)
            if m_log:
                self._handle_user_log_hours_api(m_log.group(1))
                return

            m_bf = _USER_BACKFILL_CAL_RE.match(path)
            if m_bf:
                self._handle_user_backfill_calendar_api(m_bf.group(1))
                return

            m_ded = _USER_DEDUPE_CAL_RE.match(path)
            if m_ded:
                self._handle_user_dedupe_calendar_api(m_ded.group(1))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def _cert_asset_whitelist(self, site: SiteConfig) -> dict[str, tuple[str, str]]:
            c = site.cert
            return {
                c.crt_filename: ("application/x-x509-ca-cert", f'attachment; filename="{c.crt_filename}"'),
                c.pem_filename: ("application/x-pem-file", f'attachment; filename="{c.pem_filename}"'),
                c.mobileconfig_filename: ("application/x-apple-aspen-config", f'attachment; filename="{c.mobileconfig_filename}"'),
                c.cmd_filename: ("application/octet-stream", f'attachment; filename="{c.cmd_filename}"'),
                c.ps1_filename: ("text/plain; charset=utf-8", ""),
                c.qr_filename: ("image/svg+xml", ""),
            }

        def _handle_cert_asset(self, filename: str) -> None:
            if not filename or "/" in filename or "\\" in filename or ".." in filename:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            site = self._site_config()
            whitelist = self._cert_asset_whitelist(site)
            if filename not in whitelist:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            if cert_assets_dir is None or not cert_assets_dir.is_dir():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "cert assets directory not configured"})
                return
            target = (cert_assets_dir / filename).resolve()
            try:
                target.relative_to(cert_assets_dir.resolve())
            except ValueError:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            if not target.is_file():
                # Fallback: if pem requested, serve crt content
                if filename == site.cert.pem_filename:
                    alt = (cert_assets_dir / site.cert.crt_filename).resolve()
                    if alt.is_file():
                        target = alt
                    else:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "asset not found"})
                        return
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "asset not found"})
                    return
            ctype, disp = whitelist[filename]
            extra = {"Content-Disposition": disp} if disp else None
            self._send_bytes(HTTPStatus.OK, ctype, target.read_bytes(), extra_headers=extra)

        def _handle_cert_portal(self) -> None:
            site = self._site_config()
            c = site.cert
            base = c.assets_base_url.rstrip("/") or "/cert"
            crt_rel = f"{base}/{c.crt_filename}"
            pem_rel = f"{base}/{c.pem_filename}"
            mob_rel = f"{base}/{c.mobileconfig_filename}"
            cmd_rel = f"{base}/{c.cmd_filename}"
            ps1_rel = f"{base}/{c.ps1_filename}"
            qr_rel = f"{base}/{c.qr_filename}"

            host_raw = (self.headers.get("Host") or "localhost").strip()
            cert_origin = _safe_http_url(site.cert_url) or f"http://{host_raw}"
            crt_full = _safe_http_url(site.cert_crt_url) or f"{cert_origin}{crt_rel}"
            crt_esc = html.escape(crt_full)

            has_qr = bool(cert_assets_dir and (cert_assets_dir / c.qr_filename).is_file())
            deb_cmd = f"sudo curl -fsSL {crt_full} -o /usr/local/share/ca-certificates/{c.crt_filename} && sudo update-ca-certificates"
            fed_cmd = f"sudo curl -fsSL {crt_full} -o /etc/pki/ca-trust/source/anchors/{c.crt_filename} && sudo update-ca-trust"
            arch_cmd = f"sudo curl -fsSL {crt_full} -o /etc/ca-certificates/trust-source/anchors/{c.crt_filename} && sudo trust extract-compat"
            ps_cmd = (
                f'curl.exe -fsSL {crt_full} -o "$env:TEMP\\{c.crt_filename}"; '
                f'Import-Certificate -FilePath "$env:TEMP\\{c.crt_filename}" -CertStoreLocation Cert:\\CurrentUser\\Root; '
                f'[IO.File]::Delete("$env:TEMP\\{c.crt_filename}")'
            )

            def _cmd_box(label: str, cmd: str) -> str:
                esc_c = html.escape(cmd)
                return (
                    f"<small class='muted'>{html.escape(label)}</small>"
                    f"<div class='cmd-row'><pre><code>{esc_c}</code></pre>"
                    "<button type='button' class='btn secondary sm copy-btn' data-copy='" + html.escape(cmd, quote=True) + "'>Kopírovat</button></div>"
                )

            qr_section = (
                "<details class='card'><summary>QR kód pro mobil</summary>"
                f"<p style='text-align:center'><img src='{html.escape(qr_rel)}' alt='QR kód certifikátu' style='max-width:220px;border-radius:8px;background:#fff;padding:8px'></p>"
                "</details>"
                if has_qr
                else ""
            )

            sha_html = (
                f"<div class='cmd-row'><pre><code>{html.escape(c.sha256)}</code></pre>"
                f"<button type='button' class='btn secondary sm copy-btn' data-copy='{html.escape(c.sha256, quote=True)}'>Kopírovat</button></div>"
                if c.sha256
                else "<p><small class='muted'>Otisk SHA-256 není v site_config.json vyplněn.</small></p>"
            )

            services_rows: list[str] = []
            for svc in site.services:
                safe_u = _safe_http_url(svc.url)
                if not safe_u:
                    continue
                services_rows.append(
                    f"<tr><td><a href='{html.escape(safe_u)}' target='_blank' rel='noopener'><strong>{html.escape(svc.name)}</strong></a></td>"
                    f"<td><code>{html.escape(safe_u)}</code></td>"
                    f"<td><small class='muted'>{html.escape(svc.description)}</small></td></tr>"
                )
            services_section = (
                "<details class='card'><summary>Lokální služby</summary>"
                "<div class='table-wrap'><table><thead><tr><th>Služba</th><th>Adresa</th><th>Popis</th></tr></thead>"
                f"<tbody>{''.join(services_rows)}</tbody></table></div></details>"
                if services_rows
                else ""
            )

            sess = self._current_session()
            my_wg = self._find_my_wg_profile(sess)
            if sess is not None and my_wg is not None:
                proto = html.escape(site.vpn.protocol or "WireGuard")
                tunnel_badge = " <span class='badge ok'>Split-tunnel</span>" if site.vpn.split_tunnel else ""
                summary_p = f"<p>{html.escape(site.vpn.summary)}</p>" if site.vpn.summary else ""
                wifi_note_p = (
                    f"<p style='margin:0.5rem 0 0'><small class='muted'>{html.escape(site.vpn.local_wifi_note)}</small></p>"
                    if site.vpn.local_wifi_note
                    else ""
                )
                wiki_url = _safe_http_url(site.vpn.wiki_url or site.wiki_url)
                wiki_btn = (
                    f"<a class='btn secondary' href='{html.escape(wiki_url)}' target='_blank' rel='noopener'>📖 Podrobný návod VPN ve Wiki</a>"
                    if wiki_url
                    else ""
                )
                vpn_section = (
                    "<details id='cert-my-vpn' class='card'>"
                    f"<summary>🔐 Připojení z domova přes VPN ({proto})</summary>"
                    f"<p style='margin:0.6rem 0 0.4rem'>Profil: <strong>{html.escape(my_wg.name)}</strong> "
                    f"(<code>{html.escape(my_wg.address or '—')}</code>){tunnel_badge}</p>"
                    f"{summary_p}"
                    "<div style='display:flex;gap:0.65rem;flex-wrap:wrap;margin-top:0.75rem'>"
                    "<a class='btn' href='/api/me/install-vpn.cmd'>⬇ Windows (.cmd)</a>"
                    "<a class='btn secondary' href='/api/me/install-vpn.sh'>⬇ Linux / macOS (.sh)</a>"
                    "<a class='btn secondary' href='/api/me/vpn.conf'>⬇ WireGuard (.conf)</a>"
                    f"{wiki_btn}"
                    "</div>"
                    f"{wifi_note_p}"
                    "</details>"
                )
            else:
                vpn_section = _build_connection_card(site, include_cert_link=False)

            body = (
                "<div class='card' style='display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap'>"
                f"<div><h1 style='margin-bottom:0.25rem'>{html.escape(c.title)}</h1>"
                f"<small class='muted'>{html.escape(site.org_name)} · CA: <strong>{html.escape(c.ca_name)}</strong></small></div>"
                "<span id='https-badge' class='badge warn' style='cursor:pointer' title='Klikni pro ověření HTTPS'>Ověřuji HTTPS…</span>"
                "</div>"
                "<div class='card'>"
                "<h2>Instalace na jedno kliknutí</h2>"
                "<div style='display:flex;gap:0.75rem;flex-wrap:wrap;margin-bottom:0.75rem'>"
                f"<a class='btn' id='btn-win' href='{html.escape(cmd_rel)}'>⬇ Windows (jednorázový skript .cmd)</a>"
                f"<a class='btn secondary' id='btn-apple' href='{html.escape(mob_rel)}'>⬇ macOS / iOS (.mobileconfig)</a>"
                "</div>"
                "<p style='margin:0'><small class='muted'>Po instalaci restartuj prohlížeč. Na iOS navíc zapni důvěryhodnost v <em>Nastavení → Obecné → Informace → Nastavení důvěryhodnosti certifikátů</em>.</small></p>"
                "</div>"
                "<div class='card'>"
                "<h2>Linux (zkopíruj a spusť)</h2>"
                + _cmd_box("Debian / Ubuntu", deb_cmd)
                + _cmd_box("Fedora / RHEL", fed_cmd)
                + _cmd_box("Arch Linux", arch_cmd)
                + "</div>"
                "<details class='card'><summary>Další možnosti instalace (Android, PowerShell, ruční .crt / .pem)</summary>"
                f"<p><strong>Android:</strong> stáhni <a href='{html.escape(crt_rel)}'>{html.escape(c.crt_filename)}</a> → <em>Nastavení → Zabezpečení → Šifrování a pověření → Nainstalovat certifikát → Certifikát CA</em>.</p>"
                + _cmd_box("Windows PowerShell", ps_cmd)
                + f"<p><strong>Ruční stažení:</strong> "
                f"<a href='{html.escape(crt_rel)}'>{html.escape(c.crt_filename)}</a> · "
                f"<a href='{html.escape(pem_rel)}'>{html.escape(c.pem_filename)}</a> · "
                f"<a href='{html.escape(ps1_rel)}'>{html.escape(c.ps1_filename)}</a></p>"
                f"<p><small class='muted'>Přímá adresa CA: <code>{crt_esc}</code></small></p>"
                "</details>"
                f"{qr_section}"
                "<details class='card'><summary>Technické údaje certifikátu</summary>"
                f"<p><strong>Název CA:</strong> {html.escape(c.ca_name)}</p>"
                "<p style='margin-bottom:0.25rem'><strong>SHA-256 otisk:</strong></p>"
                f"{sha_html}"
                "</details>"
                f"{services_section}"
                f"{vpn_section}"
                "<script>"
                "(function(){"
                "document.querySelectorAll('.copy-btn').forEach(b=>b.addEventListener('click',async()=>{"
                "try{await navigator.clipboard.writeText(b.dataset.copy||'');const t=b.textContent;b.textContent='Zkopírováno ✓';setTimeout(()=>b.textContent=t,1500);}catch(e){}}));"
                "const ua=navigator.userAgent||'';"
                "if(/iPhone|iPad|Macintosh/.test(ua)){const a=document.getElementById('btn-apple');const w=document.getElementById('btn-win');if(a&&w){a.classList.remove('secondary');w.classList.add('secondary');}}"
                "const badge=document.getElementById('https-badge');"
                "async function checkHttps(){try{const u='https://'+location.host+'/cert/health';"
                "const r=await fetch(u,{cache:'no-store'});if(r.ok){badge.className='badge ok';badge.textContent='✓ HTTPS důvěryhodné';return;}}catch(e){}"
                "badge.className='badge warn';badge.textContent='⚠ HTTPS není ověřeno';}"
                "if(badge){badge.addEventListener('click',checkHttps);checkHttps();}"
                "})();"
                "</script>"
            )
            self._send_html(HTTPStatus.OK, "Certifikát & síť", body, show_nav=True, active_nav="cert")

        def _handle_accounts_page(self) -> None:
            sess = self._current_session()
            if self._is_login_active() and (sess is None or not sess.get("is_admin")):
                self._send_html(
                    HTTPStatus.FORBIDDEN,
                    "Přístup odepřen",
                    "<div class='card'><h1>Přístup odepřen</h1><p>Správa účtů je dostupná pouze administrátorům.</p></div>",
                    active_nav="accounts",
                )
                return

            matrix = build_accounts_matrix(
                auth_store,
                wg_store,
                registry,
                cfg,
                shared_plan_path=shared_plan_path,
                wg_status_store=wg_status_store,
                account_meta_store=account_meta_store,
            )
            s = matrix["summary"]

            wg_sub = (
                f"aktivních {s['hpp_wg_active']} / {s['hpp_wg_paired']}"
                if s.get("wg_status_known")
                else f"celkem {s['wg_total']} profilů"
            )
            stats_html = (
                "<div class='stats'>"
                f"<div class='stat'><small class='muted'>Zaměstnanci</small><div class='num'>{s['bookstack_total']}</div><small class='muted'>{s['hpp_total']} HPP · {s['dpp_total']} DPP</small></div>"
                f"<div class='stat'><small class='muted'>WireGuard VPN (HPP)</small><div class='num'>{s['hpp_wg_paired']} / {s['hpp_total']}</div><small class='muted'>{wg_sub}</small></div>"
                f"<div class='stat'><small class='muted'>Docházka (HPP)</small><div class='num'>{s['hpp_enrolled']} / {s['hpp_total']}</div><small class='muted'>zaregistrováno</small></div>"
                f"<div class='stat'><small class='muted'>Microsoft 365 (HPP)</small><div class='num'>{s['hpp_m365_connected']} / {s['hpp_enrolled']}</div><small class='muted'>napojeno</small></div>"
                f"<div class='stat'><small class='muted'>Plán směn (HPP)</small><div class='num'>{s['hpp_plan_paired']} / {s['hpp_total']}</div><small class='muted'>{s['plan_sheets_total']} listů</small></div>"
                "</div>"
            )

            m365_labels = {
                "own_ok": "<span class='badge ok'>Vlastní OK</span>",
                "own_missing": "<span class='badge warn'>Vlastní čeká</span>",
                "shared_ok": "<span class='badge ok'>Sdílený OK</span>",
                "shared_missing": "<span class='badge warn'>Sdílený čeká</span>",
                "none": "<span class='badge'>—</span>",
            }
            default_src = cfg.team.allowed_sources[0] if cfg.team.allowed_sources else "home_assistant"
            default_auth = "shared" if cfg.team.shared_auth_user_id else "own"

            hpp_rows_html: list[str] = []
            dpp_rows_html: list[str] = []
            for row in matrix["rows"]:
                name_esc = html.escape(row["name"])
                email_esc = html.escape(row["email"])
                adm_badge = " <span class='badge ok'>Admin</span>" if row["is_admin"] else ""
                emp_type = row.get("employment_type", "hpp")
                user_cell = f"<strong>{name_esc}</strong>{adm_badge}<br><small class='muted'>{email_esc}</small>"

                wg = row["wg"]
                if wg:
                    if not wg["enabled"]:
                        wg_cls, wg_lbl = "err", "Vypnuto"
                    elif wg.get("connected_now"):
                        wg_cls, wg_lbl = "ok", "Aktivní"
                    elif wg.get("has_connected"):
                        wg_cls, wg_lbl = "ok", "Nastaveno"
                    elif wg.get("status_known"):
                        wg_cls, wg_lbl = "warn", "Čeká na aktivaci"
                    else:
                        wg_cls, wg_lbl = "ok", "OK"
                    wg_cell = f"<span class='badge {wg_cls}'>{wg_lbl}</span><br><small class='muted'><code>{html.escape(wg['address'])}</code> ({html.escape(wg['name'])})</small>"
                else:
                    wg_cell = "<span class='badge'>Bez VPN</span>" if emp_type == "dpp" else "<span class='badge warn'>Chybí</span>"

                u = row["user"]
                if emp_type == "dpp":
                    dpp_actions: list[str] = []
                    if wg:
                        dpp_actions.append(
                            f"<a class='btn secondary sm' href='/admin/accounts/vpn-conf?email={urllib.parse.quote(row['email'])}'>🔐 .conf</a>"
                        )
                    if u:
                        dpp_actions.append(
                            f"<a class='btn secondary sm' href='/enroll/{urllib.parse.quote(u['user_id'])}'>Profil</a>"
                        )
                    dpp_actions.append(
                        "<form method='post' action='/admin/accounts/employment' style='display:inline;margin:0'>"
                        f"<input type='hidden' name='email' value='{email_esc}'>"
                        "<input type='hidden' name='employment_type' value='hpp'>"
                        "<button type='submit' class='btn secondary sm' title='Přesunout do HPP'>→ HPP</button></form>"
                    )
                    dpp_actions_cell = "<div style='display:flex;gap:0.3rem;flex-wrap:wrap'>" + "".join(dpp_actions) + "</div>"
                    dpp_rows_html.append(
                        f"<tr><td>{user_cell}</td><td>{wg_cell}</td>"
                        "<td><span class='badge'>DPP · mimo HPP výkaz</span></td>"
                        f"<td>{dpp_actions_cell}</td></tr>"
                    )
                    continue

                if u:
                    u_cls = "ok" if u["enabled"] else "err"
                    u_state = "Aktivní" if u["enabled"] else "Vypnuto"
                    ha_info = " · HA ✓" if u["ha_entity_id"] else " · HA —"
                    u_cell = (
                        f"<span class='badge {u_cls}'>{u_state}</span> <code>{html.escape(u['user_id'])}</code>"
                        f"<br><small class='muted'>{html.escape(u['source'])}{ha_info}</small>"
                    )
                else:
                    u_cell = "<span class='badge'>Neregistrován</span>"

                m365_cell = m365_labels.get(row["m365_status"], "<span class='badge'>—</span>")

                if row["plan_sheet"]:
                    w_txt = f" ({u['weekly_hours_target']:g} h/t)" if (u and u.get("weekly_hours_target")) else ""
                    c_badge = " <span class='badge err'>⚠ Kolize</span>" if row.get("worksheet_conflict") else ""
                    plan_cell = f"<span class='badge ok'>{html.escape(row['plan_sheet'])}</span>{c_badge}<small class='muted'>{html.escape(w_txt)}</small>"
                elif row.get("plan_ambiguous"):
                    cands_txt = html.escape(", ".join(row.get("plan_candidates") or []))
                    plan_cell = f"<span class='badge warn'>⚠ Kolize příjmení</span><br><small class='muted'>Vyber: {cands_txt}</small>"
                else:
                    plan_cell = "<span class='badge warn'>Chybí</span>"

                actions: list[str] = []
                ws_val = row["plan_sheet"] or row["suggested_user_id"]
                auth_val = u["auth_mode"] if u else default_auth
                src_val = u["source"] if u else default_src
                ha_val = u["ha_entity_id"] if u else ""
                if row.get("plan_ambiguous") and row.get("plan_candidates"):
                    cand_opts = "".join(
                        f"<option value='{html.escape(c_name)}'>{html.escape(c_name)}</option>"
                        for c_name in row["plan_candidates"]
                    )
                    ws_field_html = (
                        "<select name='worksheet_name' required style='width:auto;padding:0.2rem 0.4rem;font-size:0.82rem;margin:0'>"
                        f"{cand_opts}</select>"
                    )
                else:
                    ws_field_html = f"<input type='hidden' name='worksheet_name' value='{html.escape(ws_val)}'>"
                actions.append(
                    "<form method='post' action='/admin/generate-config' style='display:inline;margin:0'>"
                    f"<input type='hidden' name='bookstack_email' value='{email_esc}'>"
                    f"<input type='hidden' name='user_id' value='{html.escape(row['suggested_user_id'])}'>"
                    f"<input type='hidden' name='display_name' value='{name_esc}'>"
                    f"{ws_field_html}"
                    f"<input type='hidden' name='source' value='{html.escape(src_val)}'>"
                    f"<input type='hidden' name='auth_mode' value='{html.escape(auth_val)}'>"
                    f"<input type='hidden' name='ha_entity_id' value='{html.escape(ha_val)}'>"
                    "<input type='hidden' name='include_site' value='1'>"
                    "<input type='hidden' name='include_wifi_password' value='1'>"
                    "<input type='hidden' name='include_vpn_profile' value='1'>"
                    "<input type='hidden' name='include_enroll_code' value='1'>"
                    "<button type='submit' class='btn sm'>📦 .enroll.json</button></form>"
                )
                if wg:
                    actions.append(
                        f"<a class='btn secondary sm' href='/admin/accounts/vpn-conf?email={urllib.parse.quote(row['email'])}'>🔐 .conf</a>"
                    )
                if u:
                    actions.append(
                        f"<a class='btn secondary sm' href='/enroll/{urllib.parse.quote(u['user_id'])}'>Profil</a>"
                    )
                    tog_label = "Vypnout" if u["enabled"] else "Zapnout"
                    actions.append(
                        "<form method='post' action='/admin/accounts/toggle' style='display:inline;margin:0'>"
                        f"<input type='hidden' name='user_id' value='{html.escape(u['user_id'])}'>"
                        f"<button type='submit' class='btn secondary sm'>{tog_label}</button></form>"
                    )
                actions.append(
                    "<form method='post' action='/admin/accounts/employment' style='display:inline;margin:0'>"
                    f"<input type='hidden' name='email' value='{email_esc}'>"
                    "<input type='hidden' name='employment_type' value='dpp'>"
                    "<button type='submit' class='btn secondary sm' title='Přesunout do DPP'>→ DPP</button></form>"
                )
                actions_cell = "<div style='display:flex;gap:0.3rem;flex-wrap:wrap'>" + "".join(actions) + "</div>"

                hpp_rows_html.append(
                    f"<tr><td>{user_cell}</td><td>{wg_cell}</td><td>{u_cell}</td>"
                    f"<td>{m365_cell}</td><td>{plan_cell}</td><td>{actions_cell}</td></tr>"
                )

            orphan_parts: list[str] = []
            if matrix["orphan_wg"]:
                items = "".join(
                    f"<li><strong>{html.escape(p['name'])}</strong> (<code>{html.escape(p['address'])}</code>)</li>"
                    for p in matrix["orphan_wg"]
                )
                orphan_parts.append(f"<p><strong>WireGuard profily bez BookStack účtu:</strong></p><ul>{items}</ul>")
            if matrix["orphan_users"]:
                items = "".join(
                    f"<li><code>{html.escape(u['user_id'])}</code> ({html.escape(u['display_name'] or u['worksheet_name'])})</li>"
                    for u in matrix["orphan_users"]
                )
                orphan_parts.append(f"<p><strong>Docházka profily bez BookStack účtu:</strong></p><ul>{items}</ul>")
            orphan_html = (
                "<details class='card' style='border-color:#F79420'><summary>⚠️ Nespárované / servisní záznamy "
                f"({len(matrix['orphan_wg']) + len(matrix['orphan_users'])})</summary>{''.join(orphan_parts)}</details>"
                if orphan_parts
                else ""
            )

            sync_help = (
                "<details class='card'><summary>🔄 Jak synchronizovat nové účty z BookStacku a WireGuardu</summary>"
                "<p>Po přidání nového kolegy do BookStacku spusť na serveru:</p>"
                "<pre>bash server/scripts/sync-bookstack-users.sh\n"
                "bash server/scripts/sync-wireguard-users.sh\n"
                "bash server/scripts/sync-wireguard-status.sh</pre>"
                "<p><small class='muted'>Pro správu certifikátu, VPN nastavení, sdíleného plánu .xlsx a ručního generátoru pokračuj do <a href='/admin/plan'>Nastavení</a>.</small></p>"
                "</details>"
            )

            conflict_html = ""
            if matrix.get("worksheet_conflicts"):
                c_items = "".join(
                    f"<li>List <strong>{html.escape(c['worksheet'])}</strong> sdílí účty: "
                    f"<code>{html.escape(', '.join(c['users']))}</code></li>"
                    for c in matrix["worksheet_conflicts"]
                )
                conflict_html = (
                    "<div class='card' style='border-color:#EE4037;background:#EE403714'>"
                    "<h2>⚠ Kolize listu v Excelu</h2>"
                    f"<ul>{c_items}</ul>"
                    "<p style='margin:0'><small class='muted'>Dva uživatelé nesmí zapisovat do stejné záložky výkazu — změňte název listu na profilu.</small></p>"
                    "</div>"
                )
            hidden_note = (
                f" Skrytých servisních účtů: {s['hidden_accounts']}."
                if s.get("hidden_accounts")
                else ""
            )
            body = (
                f"{conflict_html}"
                "<div class='card'>"
                "<h1>Správa účtů &amp; párování přístupů</h1>"
                "<p><small class='muted'>Jednotný přehled napříč BookStack, WireGuard VPN, Docházkou, Microsoft 365 a plánem směn.</small></p>"
                f"{stats_html}"
                "</div>"
                "<div id='accounts-hpp' class='card'>"
                f"<h2>HPP zaměstnanci ({s['hpp_total']})</h2>"
                "<div class='table-wrap'>"
                "<table><thead><tr><th>Uživatel (BookStack)</th><th>WireGuard VPN</th><th>Docházka</th><th>M365</th><th>Plán směn</th><th>Akce</th></tr></thead>"
                f"<tbody>{''.join(hpp_rows_html) if hpp_rows_html else '<tr><td colspan=\"6\">Žádní HPP zaměstnanci.</td></tr>'}</tbody></table>"
                "</div></div>"
                "<div id='accounts-dpp' class='card'>"
                f"<h2>DPP zaměstnanci – mimo HPP výkaz ({s['dpp_total']})</h2>"
                "<p style='margin-top:0'><small class='muted'>U DPP jsou v Infranetu jen účty; HPP výkaz, plán směn i VPN jsou vypnuté.</small></p>"
                "<div class='table-wrap'>"
                "<table><thead><tr><th>Uživatel (BookStack)</th><th>WireGuard VPN</th><th>Režim</th><th>Akce</th></tr></thead>"
                f"<tbody>{''.join(dpp_rows_html) if dpp_rows_html else '<tr><td colspan=\"4\">Žádní DPP zaměstnanci.</td></tr>'}</tbody></table>"
                "</div></div>"
                f"<p><small class='muted'>Výchozí rozdělení HPP/DPP se řídí podle společného plánu směn (.xlsx) a lze jej ručně přepnout.{html.escape(hidden_note)}</small></p>"
                f"{orphan_html}"
                f"{sync_help}"
            )
            self._send_html(HTTPStatus.OK, "Správa účtů", body, active_nav="accounts")

        def _handle_admin_account_vpn_conf(self, raw_email: str) -> None:
            sess = self._current_session()
            if self._is_login_active() and (sess is None or not sess.get("is_admin")):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "admin required"})
                return
            email_val = (raw_email or "").strip().lower()
            wg_prof = wg_store.find_for_user(email=email_val) if email_val else None
            if wg_prof is None or not wg_prof.conf_text.strip():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "wireguard profile not found"})
                return
            site = self._site_config()
            tunnel = sanitize_tunnel_name(site.vpn.tunnel_name or wg_prof.tunnel_name)
            user_tag = sanitize_tunnel_name(wg_prof.name, default=tunnel)
            self._send_bytes(
                HTTPStatus.OK,
                "text/plain; charset=utf-8",
                (wg_prof.conf_text.strip() + "\n").encode("utf-8"),
                extra_headers={"Content-Disposition": f'attachment; filename="{tunnel}-{user_tag}.conf"'},
            )

        def _handle_admin_account_toggle(self) -> None:
            sess = self._current_session()
            if self._is_login_active() and (sess is None or not sess.get("is_admin")):
                self._send_html(HTTPStatus.FORBIDDEN, "Přístup odepřen", "<div class='card'><h1>Přístup odepřen</h1></div>", active_nav="accounts")
                return
            try:
                raw_body = self._read_body(max_bytes=4096).decode("utf-8")
                form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
                uid = validate_user_id((form.get("user_id") or [""])[0])
            except (UnicodeDecodeError, ValueError):
                self._send_html(HTTPStatus.BAD_REQUEST, "Neplatné ID", "<div class='card'><h1>Neplatné ID uživatele</h1></div>", active_nav="accounts")
                return
            existing = registry.get_user(uid)
            if existing is not None:
                registry.set_enabled(uid, not existing.enabled)
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/accounts")
            self.end_headers()

        def _handle_admin_account_employment(self) -> None:
            sess = self._current_session()
            if self._is_login_active() and (sess is None or not sess.get("is_admin")):
                self._send_html(HTTPStatus.FORBIDDEN, "Přístup odepřen", "<div class='card'><h1>Přístup odepřen</h1></div>", active_nav="accounts")
                return
            try:
                raw_body = self._read_body(max_bytes=4096).decode("utf-8")
                form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
                email_val = (form.get("email") or [""])[0].strip().lower()
                emp_raw = (form.get("employment_type") or [""])[0].strip().lower()
                if not email_val or emp_raw not in ("hpp", "dpp", "auto"):
                    raise ValueError("invalid employment_type or email")
            except (UnicodeDecodeError, ValueError):
                self._send_html(HTTPStatus.BAD_REQUEST, "Neplatný požadavek", "<div class='card'><h1>Neplatný požadavek</h1></div>", active_nav="accounts")
                return
            account_meta_store.set_employment_type(email_val, None if emp_raw == "auto" else emp_raw)
            if emp_raw in ("hpp", "dpp"):
                for u in registry.list_users():
                    u_email = (u.email or "").strip().lower()
                    if u_email and (u_email == email_val or _emails_same_local(email_val, u_email)):
                        u.employment_type = emp_raw
                        if emp_raw == "dpp":
                            u.calendar_enabled = False
                        elif not u.worksheet_name.strip():
                            u.worksheet_name = u.display_name.split()[-1] if u.display_name.strip() else u.user_id
                        registry.save_user(u)
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/accounts")
            self.end_headers()

        def _handle_login_form(self, error_msg: str = "", next_url: str = "/", status: int = HTTPStatus.OK) -> None:
            site = self._site_config()
            err_html = f"<div class='card' style='border-color:#EE4037'><strong>Chyba:</strong> {html.escape(error_msg)}</div>" if error_msg else ""
            wiki_label = html.escape(site.wiki_name or "Interní Wiki / BookStack")
            hint = (
                "<p><small class='muted'>Zatím nejsou importované žádné účty z BookStacku.</small></p>"
                if not auth_store.has_accounts()
                else f"<p><small class='muted'>Použij svůj e-mail (nebo jméno) a heslo z <strong>{wiki_label}</strong>.</small></p>"
            )
            title_esc = html.escape(site.org_name or "DDM P6")
            light_logo, dark_logo = self._brand_logo_urls()
            pic_lg = _render_logo_picture(light_logo, dark_logo, css_class="brand-logo-lg", alt="HWLab")
            lg_wrap_cls = "login-logo no-pill" if dark_logo else "login-logo"
            login_logo = f"<div style='text-align:center'><span class='{lg_wrap_cls}'>{pic_lg}</span></div>" if pic_lg else ""
            conn_card = _build_connection_card(site)
            body = (
                "<div style='max-width:460px;margin:3.5rem auto'>"
                f"{err_html}"
                "<div class='card'>"
                f"{login_logo}"
                f"<h1 style='text-align:center'>{title_esc} Docházka</h1>"
                f"{hint}"
                "<form method='post' action='/login'>"
                f"<input type='hidden' name='next' value='{html.escape(next_url)}'>"
                "<label for='identifier'>E-mail nebo jméno</label>"
                "<input id='identifier' name='identifier' required autocomplete='username' autofocus>"
                "<label for='password'>Heslo</label>"
                "<input id='password' name='password' type='password' required autocomplete='current-password'>"
                "<p style='margin-top:1.25rem'><button class='btn' type='submit' style='width:100%'>Přihlásit se</button></p>"
                "</form>"
                "</div>"
                "<p style='text-align:center;margin:0.75rem 0'><a href='/cert'>🔐 Instalace HTTPS certifikátu &amp; lokální síť →</a></p>"
                f"{conn_card}"
                "</div>"
            )
            self._send_html(status, "Přihlášení", body, show_nav=False)

        def _handle_login_submit(self) -> None:
            try:
                raw_body = self._read_body(max_bytes=16 * 1024).decode("utf-8")
                form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
            except (UnicodeDecodeError, ValueError):
                self._handle_login_form("Neplatný požadavek.", status=HTTPStatus.BAD_REQUEST)
                return
            identifier = (form.get("identifier") or [""])[0].strip()
            password = (form.get("password") or [""])[0]
            next_url = self._safe_next((form.get("next") or ["/"])[0].strip())

            account = auth_store.authenticate(identifier, password)
            if account is None:
                self._handle_login_form("Neplatné jméno/e-mail nebo heslo.", next_url=next_url, status=HTTPStatus.UNAUTHORIZED)
                return

            tok = sessions.create_token(account)
            secure = self.headers.get("X-Forwarded-Proto", "").lower() == "https"
            cookie = f"dochazka_session={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={sessions.ttl_seconds}"
            if secure:
                cookie += "; Secure"
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Set-Cookie", cookie)
            self.send_header("Location", next_url)
            self.end_headers()

        def _handle_logout(self) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Set-Cookie", "dochazka_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
            self.send_header("Location", "/login")
            self.end_headers()

        def _handle_admin_plan_form(self, message: str = "", error_msg: str = "", status: int = HTTPStatus.OK) -> None:
            sess = self._current_session()
            if self._is_login_active() and (sess is None or not sess.get("is_admin")):
                self._send_html(
                    HTTPStatus.FORBIDDEN,
                    "Přístup odepřen",
                    "<div class='card'><h1>Přístup odepřen</h1><p>Nahrání společného plánu směn může provést pouze administrátor.</p></div>",
                )
                return
            info_html = ""
            if shared_plan_path.is_file():
                try:
                    emp_sheets = list_employee_sheets(shared_plan_path)
                    info_html = (
                        f"<p><span class='badge ok'>Nahráno</span> "
                        f"Dostupných listů zaměstnanců: <strong>{len(emp_sheets)}</strong></p>"
                    )
                except Exception as exc:  # noqa: BLE001
                    info_html = f"<p><span class='badge err'>Chyba čtení</span> {html.escape(str(exc))}</p>"
            else:
                info_html = "<p><span class='badge warn'>Zatím nenahráno</span></p>"

            msg_html = f"<div class='card' style='border-color:#00A95D'>{html.escape(message)}</div>" if message else ""
            err_html = f"<div class='card' style='border-color:#EE4037'><strong>Chyba:</strong> {html.escape(error_msg)}</div>" if error_msg else ""
            code_field = (
                "<label for='enroll_code'>Zvací kód týmu</label>"
                "<input id='enroll_code' name='enroll_code' type='password' required autocomplete='off'>"
                if (cfg.team.enroll_code and not self._is_login_active())
                else ""
            )
            site = self._site_config()
            if site_config_path.is_file():
                vpn_state = f"VPN ({html.escape(site.vpn.protocol)}): zapnuto" if site.vpn.enabled else "VPN: vypnuto"
                portal_disp = html.escape(site.portal_url or "—")
                cert_disp = html.escape(site.cert_url or "—")
                site_info_html = (
                    f"<p><span class='badge ok'>Nahráno</span> {vpn_state} | "
                    f"Portál: <code>{portal_disp}</code> | Certifikát: <code>{cert_disp}</code></p>"
                )
            else:
                site_info_html = "<p><span class='badge warn'>Zatím nenahráno</span> (používají se výchozí hodnoty bez VPN odkazů)</p>"

            gen_allowed = set(cfg.team.allowed_sources)
            gen_src_catalog = [
                ("home_assistant", "Home Assistant Mobile App (Wi-Fi senzor)"),
                ("ha_tracker", "Home Assistant Tracker (person / device_tracker / BLE)"),
                ("multi", "Kombinace všeho (LAN MAC + NFC + HA)"),
                ("lan_mac", "LAN / DHCP MAC adresa"),
                ("nfc", "NFC čip / karta"),
                ("mqtt", "MQTT události"),
                ("webhook", "Mobilní webhook (iOS / Android)"),
            ]
            gen_src_opts = "".join(
                f"<option value='{code}'>{html.escape(lbl)}</option>"
                for code, lbl in gen_src_catalog
                if (not gen_allowed or code in gen_allowed)
            )
            gen_ws_block = "<label for='gen_worksheet'>List v Excelu / plánu směn</label><input id='gen_worksheet' name='worksheet_name' required placeholder='Novak'>"
            if shared_plan_path.is_file():
                try:
                    gen_sheets = list_employee_sheets(shared_plan_path)
                    if gen_sheets:
                        opts = ["<option value=''>-- vyberte ze společného plánu --</option>"] + [
                            f"<option value='{html.escape(s)}'>{html.escape(s)}</option>" for s in gen_sheets
                        ]
                        gen_ws_block = (
                            "<label for='gen_ws_sel'>List v Excelu / plánu směn</label>"
                            f"<select id='gen_ws_sel' name='worksheet_select'>{''.join(opts)}</select>"
                            "<input id='gen_worksheet' name='worksheet_name' placeholder='nebo zadejte ručně (např. Novak)'>"
                        )
                except Exception:  # noqa: BLE001
                    pass
            gen_ha_opts = ["<option value=''>-- vyberte HA entitu (volitelné) --</option>"]
            for item in _safe_try_ha_entities(cfg):
                eid = html.escape(item["entity_id"])
                lbl = html.escape(f"{item['entity_id']} ({item['friendly_name']} | {item['state']})")
                gen_ha_opts.append(f"<option value='{eid}'>{lbl}</option>")
            gen_auth_block = ""
            if cfg.team.shared_auth_user_id:
                lbl_esc = html.escape(cfg.team.shared_auth_label)
                gen_auth_block = (
                    "<label for='gen_auth'>Připojení k Microsoft 365</label>"
                    "<select id='gen_auth' name='auth_mode'>"
                    f"<option value='shared'>Svěřuji zápis {lbl_esc} (sdílený účet – jen Excel)</option>"
                    "<option value='own'>Vlastní Microsoft 365 (osobní Outlook kalendář + Excel)</option>"
                    "</select>"
                )
            else:
                gen_auth_block = (
                    "<label for='gen_auth'>Připojení k Microsoft 365</label>"
                    "<select id='gen_auth' name='auth_mode'>"
                    "<option value='own'>Vlastní Microsoft 365 (osobní Outlook kalendář + Excel)</option>"
                    "</select>"
                )
            gen_enroll_chk = (
                "<label><input type='checkbox' name='include_enroll_code' value='1' checked> Přiložit zvací kód týmu (pro automatický import přes AI agenta)</label>"
                if cfg.team.enroll_code
                else ""
            )
            gen_wifi_pw_chk = (
                "<label><input type='checkbox' name='include_wifi_password' value='1' checked> Přiložit heslo pracovní Wi-Fi (pro automatické připojení ve skriptu)</label>"
                if site.local_wifi_password
                else ""
            )
            wg_profiles = wg_store.list_profiles()
            wg_badge_html = (
                f"<p><span class='badge ok'>Spárováno {len(wg_profiles)} WireGuard profilů</span> (uloženo v <code>data/wireguard_profiles.json</code>)</p>"
                if wg_profiles
                else "<p><span class='badge warn'>Žádné spárované WireGuard profily</span> (spusť <code>server/scripts/sync-wireguard-users.sh</code>)</p>"
            )
            gen_vpn_chk = (
                "<label><input type='checkbox' name='include_vpn_profile' value='1' checked> Přiložit osobní WireGuard VPN profil + auto-přepínání</label>"
                if wg_profiles
                else ""
            )
            bs_accounts = auth_store.list_accounts()
            bs_select_html = ""
            if bs_accounts:
                bs_opts = ["<option value=''>-- volitelně spárovat s BookStack účtem --</option>"]
                for acc in bs_accounts:
                    em_esc = html.escape(acc.email)
                    nm_esc = html.escape(f"{acc.name} ({acc.email})")
                    bs_opts.append(f"<option value='{em_esc}'>{nm_esc}</option>")
                bs_select_html = (
                    "<label for='gen_bs_email'>BookStack účet (pro automatické spárování WireGuard profilu)</label>"
                    f"<select id='gen_bs_email' name='bookstack_email'>{''.join(bs_opts)}</select>"
                )

            body = (
                f"{msg_html}{err_html}"
                "<div class='card'>"
                "<h1>Společný plán pracovní doby (.xlsx)</h1>"
                "<p>Admin nahraje <strong>jeden společný soubor</strong> se všemi zaměstnanci. "
                "Systém automaticky přiřadí odpovídající list stávajícím i novým uživatelům.</p>"
                f"{info_html}"
                "<form method='post' action='/admin/plan' enctype='multipart/form-data'>"
                f"{code_field}"
                "<label for='shared_xlsx'>Soubor Pracovní doba (.xlsx)</label>"
                "<input id='shared_xlsx' name='shared_xlsx' type='file' accept='.xlsx' required>"
                "<p style='margin-top:1rem'><button class='btn' type='submit'>Nahrát a spárovat uživatele</button></p>"
                "</form>"
                "</div>"
                "<div class='card'>"
                "<h2>📦 Vygenerovat konfigurační soubor pro člena týmu / AI agenta</h2>"
                "<p>Vytvoří <code>&lt;user_id&gt;.enroll.json</code> s údaji o portálu, certifikátu, WireGuard VPN i nastavení uživatele. "
                "Uživateli stačí tento soubor + návod (<code>client/README.md</code>) nebo AI agent (<code>AGENTS.md</code>). "
                "<small class='muted'>Serverová tajemství (<code>HA_TOKEN</code>, session klíč) se nikdy neexportují.</small></p>"
                f"{wg_badge_html}"
                "<form method='post' action='/admin/generate-config'>"
                f"{code_field}"
                f"{bs_select_html}"
                "<div class='grid'>"
                "<div><label for='gen_uid'>Krátké ID (<code>user_id</code>)</label><input id='gen_uid' name='user_id' required pattern='[a-z0-9][a-z0-9_-]{1,31}' placeholder='jan_novak'></div>"
                "<div><label for='gen_name'>Celé jméno</label><input id='gen_name' name='display_name' placeholder='Jan Novák'></div>"
                "</div>"
                f"{gen_ws_block}"
                f"{gen_auth_block}"
                f"<label for='gen_source'>Detekce přítomnosti</label><select id='gen_source' name='source'>{gen_src_opts}</select>"
                f"<label for='gen_ha_sel'>Home Assistant entita (volitelné)</label><select id='gen_ha_sel' name='ha_entity_select'>{''.join(gen_ha_opts)}</select>"
                "<input id='gen_ha' name='ha_entity_id' placeholder='nebo ruční ID entity (např. sensor.telefon_wifi_connection)'>"
                "<div class='grid'>"
                f"<div><label for='gen_bonus'>Denní přípočet / bonus (h, 0 = vypnuto)</label><input id='gen_bonus' name='bonus_hours' type='number' step='0.25' min='0' max='12' value='{cfg.hours.bonus_hours:g}'></div>"
                f"<div><label for='gen_max_h'>Max hodin/den do Excelu</label><input id='gen_max_h' name='max_hours_per_day' type='number' min='1' max='24' value='{cfg.hours.max_hours_per_day}'></div>"
                "</div>"
                "<div class='checks'>"
                f"<label><input type='checkbox' name='bonus_on_non_working_days' value='1'{' checked' if cfg.hours.bonus_on_non_working_days else ''}> Přičítat bonus i o víkendech a svátcích</label>"
                "<label><input type='checkbox' name='include_site' value='1' checked> Přiložit URL portálu, certifikát a VPN nastavení</label>"
                f"{gen_wifi_pw_chk}"
                f"{gen_vpn_chk}"
                f"{gen_enroll_chk}"
                "</div>"
                "<p style='margin-top:1rem'><button class='btn' type='submit'>Vygenerovat a stáhnout .enroll.json</button></p>"
                "</form>"
                "</div>"
                "<div class='card'>"
                "<h2>⚙️ Nastavení portálu a VPN ze souboru (site_config.json)</h2>"
                "<p>Nahraj privátní konfigurační soubor s interními adresami, nastavením WireGuard VPN a odkazem na lokální certifikát. "
                "Soubor se uloží mimo Git pouze do <code>data/site_config.json</code> (práva <code>0600</code>).</p>"
                f"{site_info_html}"
                "<form method='post' action='/admin/site' enctype='multipart/form-data'>"
                f"{code_field}"
                "<label for='site_config_file'>Soubor site_config.json</label>"
                "<input id='site_config_file' name='site_config_file' type='file' accept='.json' required>"
                "<p style='margin-top:1rem'><button class='btn' type='submit'>Uložit nastavení portálu a VPN</button></p>"
                "</form>"
                "</div>"
            )
            self._send_html(status, "Plán & nastavení", body, active_nav="admin")

        def _handle_admin_generate_config(self) -> None:
            sess = self._current_session()
            if self._is_login_active() and (sess is None or not sess.get("is_admin")):
                self._send_html(HTTPStatus.FORBIDDEN, "Přístup odepřen", "<div class='card'><h1>Přístup odepřen</h1></div>")
                return
            try:
                raw_body = self._read_body(max_bytes=32 * 1024).decode("utf-8")
                form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
            except (UnicodeDecodeError, ValueError):
                self._handle_admin_plan_form(error_msg="Neplatný požadavek.", status=HTTPStatus.BAD_REQUEST)
                return

            def gfield(name: str, default: str = "") -> str:
                vals = form.get(name)
                return vals[0].strip() if vals else default

            if cfg.team.enroll_code and not self._is_login_active():
                provided = gfield("enroll_code")
                if not hmac.compare_digest(provided, cfg.team.enroll_code):
                    self._handle_admin_plan_form(error_msg="Neplatný zvací kód týmu.", status=HTTPStatus.FORBIDDEN)
                    return

            try:
                user_id = validate_user_id(gfield("user_id"))
            except ValueError as exc:
                self._handle_admin_plan_form(error_msg=str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            worksheet_name = gfield("worksheet_name") or gfield("worksheet_select")
            if not worksheet_name:
                self._handle_admin_plan_form(error_msg="Vyplňte nebo vyberte list v Excelu.", status=HTTPStatus.BAD_REQUEST)
                return

            source = gfield("source", cfg.team.allowed_sources[0] if cfg.team.allowed_sources else "home_assistant").lower()
            if cfg.team.allowed_sources and source not in cfg.team.allowed_sources:
                source = cfg.team.allowed_sources[0]
            auth_mode = gfield("auth_mode", "own").lower()
            if auth_mode not in ("own", "shared") or (auth_mode == "shared" and not cfg.team.shared_auth_user_id):
                auth_mode = "own"
            ha_entity = gfield("ha_entity_id") or gfield("ha_entity_select")

            include_site = bool(form.get("include_site"))
            include_enroll_code = bool(form.get("include_enroll_code"))
            include_wifi_password = bool(form.get("include_wifi_password"))
            include_vpn_profile = bool(form.get("include_vpn_profile"))
            bookstack_email = gfield("bookstack_email")
            site = self._site_config()

            wg_profile = None
            if include_vpn_profile:
                wg_profile = wg_store.find_for_user(
                    email=bookstack_email,
                    display_name=gfield("display_name"),
                    user_id=user_id,
                )

            try:
                raw_gen_bonus = gfield("bonus_hours", str(cfg.hours.bonus_hours)).replace(",", ".")
                gen_bonus = float(raw_gen_bonus)
                if gen_bonus < 0 or gen_bonus > 12:
                    raise ValueError("bonus_hours")
                gen_max_h = int(gfield("max_hours_per_day", str(cfg.hours.max_hours_per_day)))
                if gen_max_h < 1 or gen_max_h > 24:
                    raise ValueError("max_hours_per_day")
            except ValueError:
                self._handle_admin_plan_form(error_msg="Neplatná hodnota pro bonus (0–12 h) nebo denní maximum (1–24 h).", status=HTTPStatus.BAD_REQUEST)
                return
            gen_bonus_nw = bool(form.get("bonus_on_non_working_days"))
            user_data: dict[str, Any] = {
                "user_id": user_id,
                "display_name": gfield("display_name"),
                "email": bookstack_email,
                "worksheet_name": worksheet_name,
                "source": source,
                "ha_entity_id": ha_entity,
                "ha_active_states": list(cfg.presence.ha_active_states),
                "wifi_ssids": list(cfg.wifi.ssids),
                "auth_mode": auth_mode,
                "bonus_hours": round(gen_bonus, 2),
                "bonus_items": list(cfg.hours.bonus_items) if gen_bonus == cfg.hours.bonus_hours else [],
                "bonus_on_non_working_days": gen_bonus_nw,
                "max_hours_per_day": gen_max_h,
            }
            package = _build_user_enroll_package(
                cfg,
                site,
                user_data,
                tz_name=cfg.scheduler.timezone,
                include_site=include_site,
                include_enroll_code=include_enroll_code,
                include_wifi_password=include_wifi_password,
                wg_profile=wg_profile,
            )
            payload = (json.dumps(package, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                payload,
                extra_headers={"Content-Disposition": f'attachment; filename="{user_id}.enroll.json"'},
            )

        def _find_my_wg_profile(self, sess: dict[str, Any] | None) -> WireGuardProfile | None:
            if sess is None:
                return None
            return wg_store.find_for_user(
                email=str(sess.get("email") or ""),
                display_name=str(sess.get("name") or ""),
            )

        def _handle_my_vpn_conf(self) -> None:
            sess = self._current_session()
            if sess is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
                return
            wg_prof = self._find_my_wg_profile(sess)
            if wg_prof is None or not wg_prof.conf_text.strip():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no wireguard profile mapped for this account"})
                return
            site = self._site_config()
            tunnel = sanitize_tunnel_name(site.vpn.tunnel_name or wg_prof.tunnel_name)
            payload = (wg_prof.conf_text.strip() + "\n").encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                "text/plain; charset=utf-8",
                payload,
                extra_headers={"Content-Disposition": f'attachment; filename="{tunnel}.conf"'},
            )

        def _handle_my_vpn_installer_cmd(self) -> None:
            sess = self._current_session()
            if sess is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
                return
            wg_prof = self._find_my_wg_profile(sess)
            if wg_prof is None or not wg_prof.conf_text.strip():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no wireguard profile mapped for this account"})
                return
            site = self._site_config()
            tunnel = sanitize_tunnel_name(site.vpn.tunnel_name or wg_prof.tunnel_name)
            slug = sanitize_tunnel_name(wg_prof.name, default="user").lower()
            cert_url = _safe_http_url(site.cert_crt_url) or (
                f"{_safe_http_url(site.cert_url)}/{site.cert.crt_filename}" if _safe_http_url(site.cert_url) else ""
            )
            payload = _build_windows_vpn_installer_cmd(
                tunnel_name=tunnel,
                conf_text=wg_prof.conf_text,
                wifi_ssid=site.local_wifi_name,
                wifi_password=site.local_wifi_password,
                cert_crt_url=cert_url,
                download_url=site.vpn.download_url,
            )
            self._send_bytes(
                HTTPStatus.OK,
                "application/octet-stream",
                payload,
                extra_headers={"Content-Disposition": f'attachment; filename="install-{tunnel}-{slug}.cmd"'},
            )

        def _handle_my_vpn_installer_sh(self) -> None:
            sess = self._current_session()
            if sess is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
                return
            wg_prof = self._find_my_wg_profile(sess)
            if wg_prof is None or not wg_prof.conf_text.strip():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no wireguard profile mapped for this account"})
                return
            site = self._site_config()
            tunnel = sanitize_tunnel_name(site.vpn.tunnel_name or wg_prof.tunnel_name)
            slug = sanitize_tunnel_name(wg_prof.name, default="user").lower()
            cert_url = _safe_http_url(site.cert_crt_url) or (
                f"{_safe_http_url(site.cert_url)}/{site.cert.crt_filename}" if _safe_http_url(site.cert_url) else ""
            )
            payload = _build_unix_vpn_installer_sh(
                tunnel_name=tunnel,
                conf_text=wg_prof.conf_text,
                wifi_ssid=site.local_wifi_name,
                wifi_password=site.local_wifi_password,
                cert_crt_url=cert_url,
            )
            self._send_bytes(
                HTTPStatus.OK,
                "text/x-shellscript; charset=utf-8",
                payload,
                extra_headers={"Content-Disposition": f'attachment; filename="install-{tunnel}-{slug}.sh"'},
            )

        def _handle_my_enroll_json(self) -> None:
            sess = self._current_session()
            if sess is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
                return
            sess_email = str(sess.get("email") or "").strip().lower()
            sess_name = str(sess.get("name") or "").strip()
            wg_prof = self._find_my_wg_profile(sess)

            # Match existing attendance profile strictly to the signed-in user (supports .cz/.eu same local-part)
            matched_user: UserProfile | None = None
            name_key = normalize_match_key(sess_name)
            local_key = normalize_match_key(sess_email.split("@", 1)[0]) if "@" in sess_email else ""
            local_slug = re.sub(r"[^a-z0-9_-]+", "_", local_key).strip("_-") if local_key else ""
            for u in registry.list_users():
                if not _emails_compatible(sess_email, u.email):
                    continue
                if sess_email and u.email and u.email.lower() == sess_email:
                    matched_user = u
                    break
                if sess_email and u.email and _emails_same_local(sess_email, u.email):
                    matched_user = u
                    break
                u_key = normalize_match_key(u.display_name)
                if name_key and len(name_key.split()) >= 2 and u_key == name_key:
                    matched_user = u
                    break
                if local_slug and normalize_match_key(u.user_id) == local_slug:
                    matched_user = u
                    break

            if matched_user is not None:
                uid = matched_user.user_id
                user_data: dict[str, Any] = {
                    "user_id": matched_user.user_id,
                    "display_name": matched_user.display_name or sess_name,
                    "email": matched_user.email or sess_email,
                    "worksheet_name": matched_user.worksheet_name,
                    "source": matched_user.source,
                    "ha_entity_id": matched_user.ha_entity_id,
                    "ha_active_states": list(matched_user.ha_active_states),
                    "wifi_ssids": list(matched_user.wifi_ssids),
                    "auth_mode": matched_user.auth_mode,
                    "bonus_hours": matched_user.bonus_hours,
                    "bonus_items": list(matched_user.bonus_items),
                    "bonus_on_non_working_days": matched_user.bonus_on_non_working_days,
                    "max_hours_per_day": matched_user.max_hours_per_day,
                }
            else:
                raw_slug = re.sub(r"[^a-z0-9_-]+", "_", local_key or name_key or "user").strip("_") or "user"
                uid = raw_slug[:32]
                default_src = cfg.team.allowed_sources[0] if cfg.team.allowed_sources else "home_assistant"
                user_data = {
                    "user_id": uid,
                    "display_name": sess_name,
                    "email": sess_email,
                    "worksheet_name": "",
                    "source": default_src,
                    "ha_entity_id": "",
                    "ha_active_states": list(cfg.presence.ha_active_states),
                    "wifi_ssids": list(cfg.wifi.ssids),
                    "auth_mode": "shared" if cfg.team.shared_auth_user_id else "own",
                    "bonus_hours": cfg.hours.bonus_hours,
                    "bonus_items": list(cfg.hours.bonus_items),
                    "bonus_on_non_working_days": cfg.hours.bonus_on_non_working_days,
                    "max_hours_per_day": cfg.hours.max_hours_per_day,
                }

            site = self._site_config()
            package = _build_user_enroll_package(
                cfg,
                site,
                user_data,
                tz_name=cfg.scheduler.timezone,
                include_site=True,
                include_enroll_code=True,
                include_wifi_password=True,
                wg_profile=wg_prof,
            )
            payload = (json.dumps(package, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                payload,
                extra_headers={"Content-Disposition": f'attachment; filename="{uid}.enroll.json"'},
            )

        def _handle_admin_site_submit(self) -> None:
            sess = self._current_session()
            if self._is_login_active() and (sess is None or not sess.get("is_admin")):
                self._send_html(HTTPStatus.FORBIDDEN, "Přístup odepřen", "<div class='card'><h1>Přístup odepřen</h1></div>")
                return
            content_type = self.headers.get("Content-Type", "")
            try:
                if content_type.lower().startswith("multipart/form-data"):
                    raw_bytes = self._read_body(max_bytes=1024 * 1024)
                    fields, files = _parse_multipart_form(content_type, raw_bytes)
                    upload = files.get("site_config_file")
                    if not upload or not upload[1]:
                        raise ValueError("Vyberte soubor site_config.json.")
                    payload = json.loads(upload[1].decode("utf-8"))
                else:
                    fields = {}
                    raw_bytes = self._read_body(max_bytes=1024 * 1024)
                    payload = json.loads(raw_bytes.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Soubor site_config.json musí obsahovat JSON objekt.")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._handle_admin_plan_form(error_msg=str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            if cfg.team.enroll_code and not self._is_login_active():
                provided = str(fields.get("enroll_code") or "")
                if not hmac.compare_digest(provided, cfg.team.enroll_code):
                    self._handle_admin_plan_form(error_msg="Neplatný zvací kód týmu.", status=HTTPStatus.FORBIDDEN)
                    return

            try:
                saved = save_site_config_file(payload, site_config_path)
            except ValueError as exc:
                self._handle_admin_plan_form(error_msg=str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            vpn_lbl = f"zapnuto ({saved.vpn.protocol})" if saved.vpn.enabled else "vypnuto"
            self._handle_admin_plan_form(message=f"Nastavení portálu uloženo (data/site_config.json). VPN: {vpn_lbl}.")

        def _handle_admin_plan_submit(self) -> None:
            sess = self._current_session()
            if self._is_login_active() and (sess is None or not sess.get("is_admin")):
                self._send_html(HTTPStatus.FORBIDDEN, "Přístup odepřen", "<div class='card'><h1>Přístup odepřen</h1></div>")
                return
            content_type = self.headers.get("Content-Type", "")
            try:
                if not content_type.lower().startswith("multipart/form-data"):
                    raise ValueError("Očekáván formulář multipart/form-data.")
                raw_bytes = self._read_body(max_bytes=10 * 1024 * 1024)
                fields, files = _parse_multipart_form(content_type, raw_bytes)
            except ValueError as exc:
                self._handle_admin_plan_form(error_msg=str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            if cfg.team.enroll_code and not self._is_login_active():
                if not hmac.compare_digest(fields.get("enroll_code", ""), cfg.team.enroll_code):
                    self._handle_admin_plan_form(error_msg="Neplatný zvací kód týmu.", status=HTTPStatus.FORBIDDEN)
                    return

            upload = files.get("shared_xlsx")
            if not upload or not upload[1]:
                self._handle_admin_plan_form(error_msg="Vyberte soubor .xlsx.", status=HTTPStatus.BAD_REQUEST)
                return

            try:
                emp_sheets = list_employee_sheets(upload[1])
                if not emp_sheets:
                    raise ValueError("V souboru nebyly nalezeny žádné viditelné listy zaměstnanců.")
                shared_plan_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = shared_plan_path.with_suffix(".xlsx.tmp")
                tmp.write_bytes(upload[1])
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, shared_plan_path)
                try:
                    os.chmod(shared_plan_path, 0o600)
                except OSError:
                    pass
                res = sync_users_from_shared_plan(shared_plan_path, registry)
            except ValueError as exc:
                self._handle_admin_plan_form(error_msg=str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            msg = (
                f"Společný plán uložen: {res['total_sheets']} listů zaměstnanců, "
                f"spárováno uživatelů: {len(res['matched_users'])}."
            )
            self._handle_admin_plan_form(message=msg)

        def _handle_dashboard(self) -> None:
            all_users = registry.list_users()
            users = [u for u in all_users if u.employment_type != "dpp"]
            dpp_users = [u for u in all_users if u.employment_type == "dpp"]
            notice = ""
            if not cfg.team.enroll_code:
                notice = (
                    "<div class='card' style='border-color:#F79420'>"
                    "<strong>Upozornění:</strong> Není nastavený zvací kód <code>TEAM_ENROLL_CODE</code>. "
                    "Doporučujeme ho nastavit v <code>.env</code>, aby se nemohl přihlásit nikdo mimo tým."
                    "</div>"
                )

            rows_html: list[str] = []
            shortfall_alerts: list[str] = []
            shortfall_js_users: list[str] = []
            today = datetime.now(tz).date()
            for u in users:
                if u.auth_mode == "shared":
                    ms_ok = registry.has_effective_token(u, cfg)
                    lbl = html.escape(cfg.team.shared_auth_label)
                    ms_badge = f"<span class='badge ok'>Sdílený ({lbl})</span>" if ms_ok else f"<span class='badge warn'>Sdílený ({lbl}, čeká)</span>"
                else:
                    ms_ok = registry.has_token_cache(u.user_id)
                    ms_badge = "<span class='badge ok'>MS365 OK</span>" if ms_ok else "<span class='badge warn'>Čeká na přihlášení</span>"
                active_badge = "<span class='badge ok'>Aktivní</span>" if u.enabled else "<span class='badge err'>Vypnuto</span>"
                user_cfg = build_user_config(cfg, u, registry)
                store = AttendanceStore(registry.user_log_path(u.user_id))
                day_rec = store.get_day(today)
                last_sync = day_rec.get("last_sync") if isinstance(day_rec.get("last_sync"), dict) else None
                sync_text = (
                    f"{html.escape(str(last_sync.get('synced_at', '')))} ({html.escape(str(last_sync.get('hours', 0)))} h)"
                    if last_sync
                    else "—"
                )
                carry = store.get_carryover_in(today)
                rep = compute_monthly_shortfall(
                    cfg=user_cfg,
                    store=store,
                    ideal_week=u.ideal_week,
                    year=today.year,
                    month=today.month,
                    today=today,
                )
                if u.enabled:
                    shortfall_js_users.append(u.user_id)
                if u.enabled and rep["has_shortfall"]:
                    hours_badge = f"<span class='badge warn'>Chybí {rep['topup_total_hours']:g} h</span>"
                    shortfall_alerts.append(
                        f"<li><strong>{html.escape(u.display_name or u.user_id)}</strong>: "
                        f"{rep['actual_to_date_hours']:g} / {rep['expected_to_date_hours']:g} h "
                        f"(dorovnat +{rep['topup_total_hours']:g} h v {len(rep['deficient_days'])} dnech) "
                        f"— <a href='/enroll/{urllib.parse.quote(u.user_id)}#topup'><strong>Dorovnat jedním klikem →</strong></a></li>"
                    )
                else:
                    hours_badge = "<span class='badge ok'>Minimum OK</span>"
                hours_cell = (
                    f"{rep['actual_to_date_hours']:g} / {rep['expected_to_date_hours']:g} h"
                    f"<br>{hours_badge}"
                )
                plan_badge = _format_plan_badge(u.ideal_week)
                extras: list[str] = []
                if u.mac_addresses:
                    extras.append(f"MAC: {len(u.mac_addresses)}")
                if u.nfc_tags:
                    extras.append(f"NFC: {len(u.nfc_tags)}")
                extras_html = (
                    f"<br><small class='muted'>{html.escape(' | '.join(extras))}</small>"
                    if extras
                    else ""
                )
                display = html.escape(u.display_name or u.user_id)
                email = html.escape(u.email)
                sheet = html.escape(u.worksheet_name)
                src = html.escape(u.source)
                uid_esc = html.escape(u.user_id)
                rows_html.append(
                    f"<tr>"
                    f"<td><a href='/enroll/{urllib.parse.quote(u.user_id)}'><strong>{display}</strong></a>"
                    f"{'<br><small class=\"muted\">' + email + '</small>' if email else ''}</td>"
                    f"<td><code>{uid_esc}</code></td>"
                    f"<td>{sheet}{'<br><small class=\"muted\">' + plan_badge + '</small>' if plan_badge else ''}</td>"
                    f"<td>{src}{extras_html}</td>"
                    f"<td>{hours_cell}</td>"
                    f"<td>{ms_badge} {active_badge}</td>"
                    f"<td>{sync_text}<br><small class='muted'>přenos: {carry:g} h</small></td>"
                    f"</tr>"
                )

            alert_card = ""
            if shortfall_alerts:
                alert_card = (
                    "<div class='card' style='border-color:#F79420;background:#FBB1421A'>"
                    "<h2>⚠️ Nedostatek hodin v měsíci "
                    f"{html.escape(today.strftime('%Y-%m'))}</h2>"
                    f"<ul>{''.join(shortfall_alerts)}</ul>"
                    "<p><button id='enable-notif-btn' class='btn secondary' type='button'>🔔 Povolit prohlížečová upozornění</button> "
                    "<small id='notif-status' class='muted'></small></p>"
                    "</div>"
                )

            table_html = (
                "<table><thead><tr><th>Jméno</th><th>ID</th><th>List Excel</th><th>Zdroj</th><th>Hodiny měsíc</th><th>Stav</th><th>Poslední sync</th></tr></thead>"
                f"<tbody>{''.join(rows_html)}</tbody></table>"
                if rows_html
                else "<p>Zatím není zaregistrován žádný člen týmu. Klikněte na tlačítko níže pro přihlášení.</p>"
            )

            users_js = json.dumps(shortfall_js_users)
            notif_script = (
                "<script>"
                "(function(){"
                f"const USERS={users_js};"
                "const btn=document.getElementById('enable-notif-btn');"
                "const st=document.getElementById('notif-status');"
                "function updStatus(){if(!st||!('Notification' in window))return;"
                "st.textContent=Notification.permission==='granted'?'Upozornění povolena':(Notification.permission==='denied'?'Blokováno v prohlížeči':'');}"
                "if(btn){btn.addEventListener('click',async()=>{if(!('Notification' in window)){if(st)st.textContent='Prohlížeč nepodporuje Notification API.';return;}await Notification.requestPermission();updStatus();checkAll();});updStatus();}"
                "async function checkAll(){if(!('Notification' in window)||Notification.permission!=='granted')return;"
                "const day=new Date().toISOString().slice(0,10);"
                "for(const uid of USERS){try{const r=await fetch('/api/users/'+encodeURIComponent(uid)+'/shortfall');if(!r.ok)continue;const d=await r.json();if(!d.has_shortfall)continue;"
                "const key='ds_notif_'+uid+'_'+d.month+'_'+day+'_'+d.topup_total_hours;if(localStorage.getItem(key))continue;localStorage.setItem(key,'1');"
                "const n=new Notification('Docházka DDM P6 – chybí '+d.topup_total_hours+' h ('+uid+')',{body:'Měsíc '+d.month+': '+d.actual_to_date_hours+'/'+d.expected_to_date_hours+' h. Kliknutím dorovnáte dny podle ideálního týdne.',tag:'dochazka-'+uid+'-'+d.month});"
                "n.onclick=()=>{window.focus();location.href='/enroll/'+encodeURIComponent(uid)+'#topup';n.close();};"
                "}catch(e){}}}"
                "checkAll();setInterval(checkAll,15*60*1000);"
                "})();"
                "</script>"
            )

            site = self._site_config()
            sess = self._current_session()
            my_wg = self._find_my_wg_profile(sess)

            enabled_users = [u for u in users if u.enabled]
            quick_log_card = ""
            if enabled_users:
                # Pre-select the signed-in user in the quick-log dropdown if matched
                default_u = enabled_users[0]
                if sess is not None:
                    sess_email = str(sess.get("email") or "").strip().lower()
                    sess_name = normalize_match_key(str(sess.get("name") or ""))
                    for cand_u in enabled_users:
                        if sess_email and cand_u.email and (
                            cand_u.email.lower() == sess_email or _emails_same_local(sess_email, cand_u.email)
                        ):
                            default_u = cand_u
                            break
                        if sess_name and len(sess_name.split()) >= 2 and normalize_match_key(cand_u.display_name) == sess_name:
                            default_u = cand_u
                            break

                user_opts = "".join(
                    f"<option value='{html.escape(u.user_id)}'{' selected' if u.user_id == default_u.user_id else ''}>"
                    f"{html.escape(u.display_name or u.user_id)} ({html.escape(u.worksheet_name)})</option>"
                    for u in enabled_users
                )
                planned_h, start_h, start_m, _span = ideal_week_day_plan(
                    default_u.ideal_week,
                    today,
                    default_hours=8.0,
                    default_start_hour=cfg.hours.default_start_hour,
                )
                def_start = f"{start_h:02d}:{start_m:02d}"
                dur_h = planned_h if planned_h > 0 else 8.0
                end_total_m = min(23 * 60 + 59, start_h * 60 + start_m + int(round(dur_h * 60)))
                def_end = f"{end_total_m // 60:02d}:{end_total_m % 60:02d}"
                def_split = _split_bonus_for_form(default_u.bonus_hours, default_u.bonus_items)
                secret_block = (
                    ""
                    if self._is_login_active()
                    else "<div><label for='ql-secret'>Zvací kód týmu / token</label><input id='ql-secret' type='password' autocomplete='off' placeholder='TEAM_ENROLL_CODE nebo token'></div>"
                )
                ql_user_meta_js = json.dumps(
                    {
                        u.user_id: {
                            "split": _split_bonus_for_form(u.bonus_hours, u.bonus_items),
                            "max": u.max_hours_per_day,
                            "step": cfg.hours.rounding_step,
                        }
                        for u in enabled_users
                    },
                    ensure_ascii=False,
                )
                quick_log_card = (
                    "<div id='quick-log' class='card'>"
                    "<h2>⚡ Zapsat docházku</h2>"
                    "<span class='sec-label'>V práci (zapíše se do Outlook kalendáře i do výkazu)</span>"
                    "<div class='grid'>"
                    f"<div><label for='ql-user'>Zaměstnanec</label><select id='ql-user'>{user_opts}</select></div>"
                    f"<div><label for='ql-date'>Datum</label><input id='ql-date' type='date' value='{today.isoformat()}'></div>"
                    f"<div><label for='ql-start'>Od</label><input id='ql-start' type='time' value='{def_start}'></div>"
                    f"<div><label for='ql-end'>Do</label><input id='ql-end' type='time' value='{def_end}'></div>"
                    "<div><label for='ql-hours'>Nebo hodiny v práci</label><input id='ql-hours' type='number' step='0.5' min='0' max='24' placeholder='0 = jen mimo prac.'></div>"
                    "</div>"
                    "<span class='sec-label'>Mimo pracoviště (zapíše se jen do výkazu, NE do Outlooku)</span>"
                    "<div class='grid'>"
                    f"<div><label for='ql-wfh'>Práce z domova / WFH (h)</label><input id='ql-wfh' type='number' step='0.25' min='0' max='12' value='{def_split['wfh']:g}'></div>"
                    f"<div><label for='ql-commute'>Dojíždění / commute (h)</label><input id='ql-commute' type='number' step='0.25' min='0' max='12' value='{def_split['commute']:g}'></div>"
                    f"<div><label for='ql-ooo'>Mimo pracoviště / příprava (h)</label><input id='ql-ooo' type='number' step='0.25' min='0' max='12' value='{def_split['ooo']:g}'></div>"
                    f"<div><label for='ql-other'>Jiné (h)</label><input id='ql-other' type='number' step='0.25' min='0' max='12' value='{def_split['custom_hours']:g}'></div>"
                    "</div>"
                    "<div class='grid'>"
                    "<div><label for='ql-note'>Poznámka (nepovinné)</label><input id='ql-note' placeholder='např. kroužek, příprava'></div>"
                    f"{secret_block}"
                    "</div>"
                    "<div id='ql-preview' class='live-preview'></div>"
                    "<p style='margin-top:0.9rem;margin-bottom:0'>"
                    "<button id='ql-save-btn' class='btn' type='button'>⚡ Zapsat docházku</button>"
                    "</p>"
                    "<div id='ql-out' class='status-msg'></div>"
                    "</div>"
                    "<script>"
                    "(function(){"
                    f"const USER_META={ql_user_meta_js};"
                    f"const STEP={cfg.hours.rounding_step};"
                    "const uSel=document.getElementById('ql-user');"
                    "const sEl=document.getElementById('ql-start');"
                    "const eEl=document.getElementById('ql-end');"
                    "const hEl=document.getElementById('ql-hours');"
                    "const wfhEl=document.getElementById('ql-wfh');"
                    "const comEl=document.getElementById('ql-commute');"
                    "const oooEl=document.getElementById('ql-ooo');"
                    "const othEl=document.getElementById('ql-other');"
                    "const pv=document.getElementById('ql-preview');"
                    "const out=document.getElementById('ql-out');"
                    "const sec=document.getElementById('ql-secret');"
                    "function num(el){if(!el)return 0;const v=parseFloat((el.value||'').replace(',','.'));return v>0?v:0;}"
                    "function physHours(){const hrRaw=hEl?hEl.value.trim():'';if(hrRaw!==''){const v=parseFloat(hrRaw.replace(',','.'));return v>=0?v:0;}if(!sEl||!eEl||!sEl.value||!eEl.value)return 0;const [sh,sm]=sEl.value.split(':').map(Number);const [eh,em]=eEl.value.split(':').map(Number);const d=(eh*60+em-(sh*60+sm))/60;return d>0?d:0;}"
                    "function rnd(x){return Math.floor(x/STEP+0.5)*STEP;}"
                    "function updPrev(){const info=USER_META[uSel.value]||{max:12};const p=physHours();const off=num(wfhEl)+num(comEl)+num(oooEl)+num(othEl);const tot=rnd(p+off);const cal=p>0?(Math.round(p*100)/100+' h ('+sEl.value+'–'+eEl.value+')'):'nic (jen mimo pracoviště)';const over=tot>info.max?' · přenos +'+(Math.round((tot-info.max)*100)/100)+' h':'';pv.textContent='Outlook: '+cal+'  |  Výkaz: '+Math.min(info.max,tot)+' h'+over;}"
                    "function syncUser(){const info=USER_META[uSel.value];if(!info)return;const sp=info.split||{};if(wfhEl)wfhEl.value=sp.wfh||0;if(comEl)comEl.value=sp.commute||0;if(oooEl)oooEl.value=sp.ooo||0;if(othEl)othEl.value=sp.custom_hours||0;updPrev();}"
                    "for(const el of [sEl,eEl,hEl,wfhEl,comEl,oooEl,othEl]){if(el)el.addEventListener('input',updPrev);}"
                    "if(uSel)uSel.addEventListener('change',syncUser);"
                    "updPrev();"
                    "try{const s=sessionStorage.getItem('ds_secret');if(s&&sec)sec.value=s;}catch(e){}"
                    "if(sec)sec.addEventListener('change',()=>{try{sessionStorage.setItem('ds_secret',sec.value);}catch(e){}});"
                    "function showMsg(cls,text){out.className='status-msg show '+cls;out.textContent=text;}"
                    "document.getElementById('ql-save-btn').addEventListener('click',async()=>{showMsg('','Ukládám docházku…');"
                    "const uid=uSel.value;const hrRaw=hEl.value.trim();"
                    "const body={date:document.getElementById('ql-date').value,start_time:sEl.value,end_time:hrRaw!==''?'':eEl.value,hours:hrRaw!==''?parseFloat(hrRaw.replace(',','.')):null,wfh_hours:num(wfhEl),commute_hours:num(comEl),ooo_hours:num(oooEl),other_hours:num(othEl),note:document.getElementById('ql-note').value,write_calendar:true,write_excel:true,dry_run:false};"
                    "const h={'Content-Type':'application/json'};const tok=sec?sec.value.trim():'';if(tok)h['Authorization']='Bearer '+tok;"
                    "try{const r=await fetch('/api/users/'+encodeURIComponent(uid)+'/log-hours',{method:'POST',headers:h,body:JSON.stringify(body)});"
                    "const d=await r.json();if(!r.ok){showMsg('err','Chyba: '+(d.error||'Nepodařilo se uložit.'));return;}"
                    "const warn=(d.warnings&&d.warnings.length)?(' · ⚠ '+d.warnings[0]):'';"
                    "showMsg(warn?'warn':'ok','✓ '+(d.summary_text||'Uloženo.')+warn);"
                    "setTimeout(()=>location.reload(),1400);}catch(e){showMsg('err','Chyba připojení: '+e);}});"
                    "})();"
                    "</script>"
                )
            via_vpn_req = self._is_request_via_vpn(my_wg, site)
            wg_peer_status = (
                wg_status_store.get_for_address(my_wg.address)
                if my_wg is not None
                else None
            )
            vpn_connected_now = via_vpn_req or bool(wg_peer_status and wg_peer_status.connected_now)
            vpn_activated = vpn_connected_now or bool(wg_peer_status and wg_peer_status.has_connected)
            client_ip = self._client_ip()

            net_label = html.escape(site.local_network_label or "Lokální síť")
            if vpn_connected_now:
                ip_suffix = f" ({html.escape(client_ip)})" if via_vpn_req and client_ip else ""
                net_label += f" · <span class='badge ok'>🔒 VPN aktivní{ip_suffix}</span>"
            elif vpn_activated:
                net_label += " · <span class='badge ok'>✓ VPN nastavená</span>"
            elif site.vpn.enabled:
                net_label += f" · {html.escape(site.vpn.protocol or 'VPN')}"

            my_bundle_card = ""
            if not vpn_activated and sess is not None and my_wg is not None:
                wg_addr = html.escape(my_wg.address or "—")
                my_bundle_card = (
                    "<div id='vpn-activate' class='card' style='border-color:#EE4037'>"
                    "<h2>🔐 Aktivace VPN (1 kliknutí)</h2>"
                    f"<p>Napárováno na tvůj účet (<strong>{html.escape(my_wg.name)}</strong>, IP <code>{wg_addr}</code>). "
                    "Instalační soubor automaticky nastaví WireGuard, certifikát i auto-přepínání (VYP na pracovní Wi-Fi, ZAP mimo práci).</p>"
                    "<div style='display:flex;gap:0.65rem;flex-wrap:wrap;margin-bottom:0.5rem'>"
                    "<a class='btn' id='vpn-btn-win' href='/api/me/install-vpn.cmd'>⬇ Aktivovat VPN – Windows (.cmd)</a>"
                    "<a class='btn secondary' id='vpn-btn-unix' href='/api/me/install-vpn.sh'>⬇ Aktivovat VPN – Linux / macOS (.sh)</a>"
                    "</div>"
                    "<details style='margin-top:0.6rem'><summary><small class='muted'>Další možnosti (mobilní .conf, ruční .enroll.json)</small></summary>"
                    "<p style='display:flex;gap:0.5rem;flex-wrap:wrap;margin:0.6rem 0 0'>"
                    "<a class='btn secondary sm' href='/api/me/vpn.conf'>⬇ WireGuard profil (.conf)</a>"
                    "<a class='btn secondary sm' href='/api/me/enroll.json'>⬇ Celý .enroll.json</a>"
                    "</p></details>"
                    "<script>(function(){const ua=navigator.userAgent||'';if(/Linux|Macintosh|Mac OS/.test(ua)&&!/Windows/.test(ua)){const u=document.getElementById('vpn-btn-unix');const w=document.getElementById('vpn-btn-win');if(u&&w){u.classList.remove('secondary');w.classList.add('secondary');}}})();</script>"
                    "</div>"
                )

            # Hide generic VPN guide when user already has VPN active/activated or sees the 1-click #vpn-activate card
            conn_card = "" if (vpn_activated or my_bundle_card) else _build_connection_card(site)

            dpp_team_card = ""
            if dpp_users:
                dpp_dash_rows = "".join(
                    "<tr>"
                    f"<td><a href='/enroll/{urllib.parse.quote(u.user_id)}'><strong>{html.escape(u.display_name or u.user_id)}</strong></a>"
                    f"{'<br><small class=\"muted\">' + html.escape(u.email) + '</small>' if u.email else ''}</td>"
                    f"<td><code>{html.escape(u.user_id)}</code></td>"
                    "<td><span class='badge'>DPP · mimo HPP výkaz</span></td>"
                    "</tr>"
                    for u in dpp_users
                )
                dpp_team_card = (
                    "<div id='dpp-team' class='card'>"
                    "<h2>DPP zaměstnanci (mimo HPP výkaz)</h2>"
                    "<p style='margin-top:0'><small class='muted'>Pro DPP je HPP výkaz, plán směn i upozornění na chybějící hodiny vypnuté.</small></p>"
                    "<table><thead><tr><th>Jméno</th><th>ID</th><th>Režim</th></tr></thead>"
                    f"<tbody>{dpp_dash_rows}</tbody></table>"
                    "</div>"
                )

            body = (
                f"{notice}"
                f"{my_bundle_card}"
                f"{quick_log_card}"
                f"{alert_card}"
                "<div class='card'>"
                "<h1>Přehled týmu</h1>"
                f"<p><small class='muted'>{net_label} · denní sync v <strong>{html.escape(cfg.scheduler.sync_time)}</strong> "
                f"({html.escape(cfg.scheduler.timezone)})</small></p>"
                f"{table_html}"
                "<p style='margin-top:1rem'><a class='btn' href='/enroll'>+ Přihlásit se do docházky</a></p>"
                "</div>"
                f"{dpp_team_card}"
                f"{conn_card}"
                f"{notif_script}"
            )
            self._send_html(HTTPStatus.OK, "Přehled týmu", body, active_nav="dashboard")

        def _handle_enroll_form(self, error_msg: str = "", status: int = HTTPStatus.OK) -> None:
            ha_entities = _safe_try_ha_entities(cfg)
            options_html = ["<option value=''>-- vyberte ze seznamu nebo zadejte níže --</option>"]
            for item in ha_entities:
                eid = html.escape(item["entity_id"])
                label = html.escape(f"{item['entity_id']} ({item['friendly_name']} | stav: {item['state']})")
                options_html.append(f"<option value='{eid}'>{label}</option>")

            allowed = set(cfg.team.allowed_sources)
            ha_only = bool(allowed) and allowed.issubset({"home_assistant", "ha_tracker"})

            source_catalog = [
                ("home_assistant", "Home Assistant Mobile App (Wi-Fi senzor)"),
                ("ha_tracker", "Home Assistant Tracker (person / device_tracker / BLE)"),
                ("multi", "Kombinace všeho (doporučeno: LAN MAC + NFC + HA)"),
                ("lan_mac", "LAN / DHCP MAC adresa (bez aplikace v mobilu)"),
                ("nfc", "NFC čip / karta u vchodu"),
                ("mqtt", "MQTT události"),
                ("webhook", "Mobilní webhook (iOS Zkratky / MacroDroid)"),
            ]
            src_options_html = "".join(
                f"<option value='{code}'>{html.escape(label)}</option>"
                for code, label in source_catalog
                if (not allowed or code in allowed)
            )

            lan_field_html = ""
            if not ha_only:
                lan_devices = _safe_try_lan_devices(cfg)
                lan_options_html = ["<option value=''>-- vyberte zařízení v síti (ARP/DHCP) --</option>"]
                for dev in lan_devices:
                    mac_esc = html.escape(dev["mac"])
                    mac_raw = dev["mac"]
                    extra = f"{dev['ip']}" + (f" / {dev['hostname']}" if dev.get("hostname") else "")
                    lan_options_html.append(f"<option value='{mac_esc}'>{html.escape(mac_raw + ' (' + extra + ')')}</option>")
                lan_field_html = (
                    "<label for='lan_mac_select'>Vybrat zařízení v lokální síti (volitelné)</label>"
                    f"<select id='lan_mac_select' name='lan_mac_select'>{''.join(lan_options_html)}</select>"
                )

            shared_sheets: list[str] = []
            if shared_plan_path.is_file():
                try:
                    shared_sheets = list_employee_sheets(shared_plan_path)
                except Exception:  # noqa: BLE001
                    shared_sheets = []

            if shared_sheets:
                ws_opts = ["<option value=''>-- vyberte svůj list ze společného plánu --</option>"]
                for sname in shared_sheets:
                    esc_s = html.escape(sname)
                    ws_opts.append(f"<option value='{esc_s}'>{esc_s}</option>")
                worksheet_block = (
                    "<label for='worksheet_select'>Váš list v Excelu / plánu směn</label>"
                    f"<select id='worksheet_select' name='worksheet_select'>{''.join(ws_opts)}</select>"
                    "<input id='worksheet_name' name='worksheet_name' placeholder='nebo zadejte ručně (např. Novak)'>"
                )
            else:
                worksheet_block = (
                    "<label for='worksheet_name'>Název vašeho listu v Excelu (přesně jako záložka ve výkazu)</label>"
                    "<input id='worksheet_name' name='worksheet_name' required placeholder='Novak'>"
                )

            auth_mode_block = ""
            if cfg.team.shared_auth_user_id:
                lbl_esc = html.escape(cfg.team.shared_auth_label)
                auth_mode_block = (
                    "<label for='auth_mode'>Připojení k Microsoft 365</label>"
                    "<select id='auth_mode' name='auth_mode'>"
                    f"<option value='shared'>Svěřuji zápis {lbl_esc} (bez přihlašování M365 – zapisuje do mého listu ve výkazu)</option>"
                    "<option value='own'>Připojit vlastní účet Microsoft 365 (Outlook kalendář + výkaz)</option>"
                    "</select>"
                )

            err_html = f"<div class='card' style='border-color:#EE4037'><strong>Chyba:</strong> {html.escape(error_msg)}</div>" if error_msg else ""
            code_field = (
                "<label for='enroll_code'>Zvací kód týmu</label>"
                "<input id='enroll_code' name='enroll_code' type='password' required autocomplete='off'>"
                if (cfg.team.enroll_code and not self._is_login_active())
                else ""
            )
            ssids_default = html.escape(", ".join(cfg.wifi.ssids))
            ha_top_block = (
                "<label for='ha_entity_select'>Home Assistant senzor přítomnosti</label>"
                f"<select id='ha_entity_select' name='ha_entity_select'>{''.join(options_html)}</select>"
                if ha_only
                else ""
            )
            ha_states_default = html.escape(", ".join(cfg.presence.ha_active_states))
            ha_adv_block = (
                "<label for='ha_entity_id'>Ruční ID HA entity</label>"
                "<input id='ha_entity_id' name='ha_entity_id' placeholder='sensor.telefon_wifi_connection'>"
                "<label for='ha_active_states'>Aktivní stavy pro <code>ha_tracker</code></label>"
                f"<input id='ha_active_states' name='ha_active_states' value='{ha_states_default}'>"
                if ha_only
                else (
                    "<label for='mac_addresses'>MAC adresy zařízení (oddělené čárkou)</label>"
                    "<input id='mac_addresses' name='mac_addresses' placeholder='aa:bb:cc:dd:ee:01'>"
                    "<label for='nfc_tags'>UID NFC karet / čipů (oddělené čárkou)</label>"
                    "<input id='nfc_tags' name='nfc_tags' placeholder='04:a1:b2:c3:d4:e5:f6'>"
                    "<label for='ha_entity_select'>Home Assistant senzor / tracker</label>"
                    f"<select id='ha_entity_select' name='ha_entity_select'>{''.join(options_html)}</select>"
                    "<label for='ha_entity_id'>…nebo ruční ID entity</label>"
                    "<input id='ha_entity_id' name='ha_entity_id' placeholder='sensor.telefon_wifi_connection'>"
                    "<label for='ha_active_states'>Aktivní stavy pro <code>ha_tracker</code></label>"
                    f"<input id='ha_active_states' name='ha_active_states' value='{ha_states_default}'>"
                )
            )
            plan_note = (
                "<small class='muted'>Admin už nahrál společný plán – tvůj list se načte automaticky. Jinak můžeš nahrát vlastní:</small>"
                if shared_sheets
                else ""
            )
            import_code_field = (
                "<label for='imp_enroll_code'>Zvací kód týmu</label>"
                "<input id='imp_enroll_code' name='enroll_code' type='password' autocomplete='off'>"
                if (cfg.team.enroll_code and not self._is_login_active())
                else ""
            )
            import_card = (
                "<details class='card'><summary>📄 Rychlá registrace z konfiguračního souboru (.json)</summary>"
                "<p>Můžeš nahrát připravený <code>enroll.json</code> s citlivými údaji (bez vyplňování formuláře). "
                "Administrátor může nahrát i dávkový soubor s polem <code>users</code>.</p>"
                "<form method='post' action='/enroll/import' enctype='multipart/form-data'>"
                f"{import_code_field}"
                "<label for='enroll_file'>Konfigurační soubor (.json)</label>"
                "<input id='enroll_file' name='enroll_file' type='file' accept='.json' required>"
                "<p style='display:flex;gap:0.5rem;flex-wrap:wrap;margin-top:1rem'>"
                "<button class='btn' type='submit'>Importovat konfiguraci</button>"
                "<a class='btn secondary' href='/enroll/template.json'>Stáhnout šablonu (.json)</a>"
                "</p></form></details>"
            )
            conn_card = _build_connection_card(self._site_config())
            body = (
                f"{err_html}"
                "<div class='card'>"
                "<h1>Registrace do docházky</h1>"
                "<form method='post' action='/enroll' enctype='multipart/form-data'>"
                f"{code_field}"
                "<label for='user_id'>Krátké ID (např. <code>jan_novak</code>)</label>"
                "<input id='user_id' name='user_id' required pattern='[a-z0-9][a-z0-9_-]{1,31}' placeholder='jan_novak'>"
                "<label for='display_name'>Celé jméno</label>"
                "<input id='display_name' name='display_name' placeholder='Jan Novák'>"
                "<label for='employment_type'>Typ pracovního poměru</label>"
                "<select id='employment_type' name='employment_type'>"
                "<option value='hpp'>HPP (hlavní pracovní poměr – výkaz, plán směn, upozornění)</option>"
                "<option value='dpp'>DPP (dohoda o provedení práce – mimo HPP výkaz)</option>"
                "</select>"
                f"{worksheet_block}"
                f"{auth_mode_block}"
                "<label for='source'>Detekce přítomnosti</label>"
                f"<select id='source' name='source'>{src_options_html}</select>"
                f"{ha_top_block}"
                f"{lan_field_html}"
                f"<label for='ideal_week_xlsx'>Plán pracovní doby – vlastní .xlsx (volitelné)</label>{plan_note}"
                "<input id='ideal_week_xlsx' name='ideal_week_xlsx' type='file' accept='.xlsx'>"
                "<details class='adv'><summary>Pokročilé nastavení</summary>"
                f"{ha_adv_block}"
                "<label for='wifi_ssids'>Názvy pracovní Wi-Fi (oddělené čárkou)</label>"
                f"<input id='wifi_ssids' name='wifi_ssids' value='{ssids_default}'>"
                + _render_bonus_fields_html(
                    "enr",
                    cfg.hours.bonus_hours,
                    cfg.hours.bonus_items,
                    cfg.hours.bonus_on_non_working_days,
                    cfg.hours.max_hours_per_day,
                    skip_weekends_and_holidays=cfg.hours.skip_weekends_and_holidays,
                )
                + "<label for='ideal_week_sheet'>Název listu v nahraném .xlsx (výchozí: shodný s listem Excel)</label>"
                "<input id='ideal_week_sheet' name='ideal_week_sheet' placeholder='ponechte prázdné pro stejný název'>"
                "<label for='ideal_week'>…nebo vložit plán jako JSON</label>"
                "<textarea id='ideal_week' name='ideal_week' rows='4' placeholder='{ ... }'></textarea>"
                "</details>"
                "<p style='margin-top:1.25rem'><button class='btn' type='submit'>Uložit registraci</button></p>"
                "</form>"
                "</div>"
                f"{import_card}"
                f"{conn_card}"
            )
            self._send_html(status, "Přihlášení člena týmu", body, active_nav="enroll")

        def _handle_enroll_template_json(self) -> None:
            if not self._require_login_api():
                return
            default_source = cfg.team.allowed_sources[0] if cfg.team.allowed_sources else "home_assistant"
            template = {
                "user_id": "jan_novak",
                "display_name": "Jan Novák",
                "email": "",
                "worksheet_name": "Novak",
                "source": default_source,
                "ha_entity_id": "sensor.telefon_wifi_connection",
                "ha_active_states": list(cfg.presence.ha_active_states),
                "wifi_ssids": list(cfg.wifi.ssids),
                "auth_mode": "shared" if cfg.team.shared_auth_user_id else "own",
                "bonus_hours": cfg.hours.bonus_hours,
                "bonus_items": list(cfg.hours.bonus_items),
                "bonus_on_non_working_days": cfg.hours.bonus_on_non_working_days,
                "max_hours_per_day": cfg.hours.max_hours_per_day,
            }
            payload = (json.dumps(template, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                payload,
                extra_headers={"Content-Disposition": 'attachment; filename="enroll-template.json"'},
            )

        def _handle_enroll_import_form(self) -> None:
            content_type = self.headers.get("Content-Type", "")
            fields: dict[str, str] = {}
            try:
                if content_type.lower().startswith("multipart/form-data"):
                    raw_bytes = self._read_body(max_bytes=1024 * 1024)
                    fields, files = _parse_multipart_form(content_type, raw_bytes)
                    upload = files.get("enroll_file")
                    if not upload or not upload[1]:
                        raise ValueError("Vyberte konfigurační soubor .json.")
                    payload = json.loads(upload[1].decode("utf-8"))
                else:
                    raw_bytes = self._read_body(max_bytes=1024 * 1024)
                    payload = json.loads(raw_bytes.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Konfigurační soubor musí obsahovat JSON objekt.")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._handle_enroll_form(f"Chyba importu JSON: {exc}", status=HTTPStatus.BAD_REQUEST)
                return

            if cfg.team.enroll_code and not self._is_login_active():
                provided = str(fields.get("enroll_code") or payload.get("enroll_code") or "").strip()
                if not provided or not hmac.compare_digest(provided, cfg.team.enroll_code):
                    self._handle_enroll_form("Neplatný zvací kód týmu.", status=HTTPStatus.FORBIDDEN)
                    return

            sess = self._current_session()
            allow_batch = (not self._is_login_active()) or bool(sess and sess.get("is_admin"))
            try:
                profiles = enroll_users_from_payload(
                    payload,
                    cfg,
                    registry,
                    shared_plan_path=shared_plan_path,
                    allow_batch=allow_batch,
                )
            except PermissionError as exc:
                self._handle_enroll_form(str(exc), status=HTTPStatus.FORBIDDEN)
                return
            except ValueError as exc:
                self._handle_enroll_form(str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            if len(profiles) == 1:
                profile = profiles[0]
                if profile.auth_mode == "own" and cfg.auth.client_id and not cfg.auth.client_id.startswith("<"):
                    try:
                        flows.start_flow(profile)
                    except Exception as exc:  # noqa: BLE001
                        self._handle_enroll_form(f"Profil importován, ale nepodařilo se spustit přihlášení MS365: {exc}")
                        return
                self.send_response(HTTPStatus.SEE_OTHER)
                self.send_header("Location", f"/enroll/{urllib.parse.quote(profile.user_id)}?new=1")
                self.end_headers()
                return

            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.end_headers()

        def _handle_enroll_import_api(self) -> None:
            try:
                raw_bytes = self._read_body(max_bytes=1024 * 1024)
                payload = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else {}
                if not isinstance(payload, dict):
                    raise ValueError("JSON must be an object.")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            sess = self._current_session()
            bearer_ok = self._has_valid_api_bearer()
            body_code = str(payload.get("enroll_code") or "").strip()
            code_ok = bool(cfg.team.enroll_code and body_code and hmac.compare_digest(body_code, cfg.team.enroll_code))
            if self._is_login_active() and sess is None and not bearer_ok and not code_ok:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
                return
            if cfg.team.enroll_code and not self._is_login_active() and not bearer_ok and not code_ok:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid or missing enroll code"})
                return

            allow_batch = (not self._is_login_active()) or bearer_ok or code_ok or bool(sess and sess.get("is_admin"))
            try:
                profiles = enroll_users_from_payload(
                    payload,
                    cfg,
                    registry,
                    shared_plan_path=shared_plan_path,
                    allow_batch=allow_batch,
                )
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            resp: dict[str, Any] = {"ok": True, "enrolled": [p.user_id for p in profiles]}
            if (
                bool(payload.get("start_login"))
                and len(profiles) == 1
                and profiles[0].auth_mode == "own"
                and cfg.auth.client_id
                and not cfg.auth.client_id.startswith("<")
            ):
                try:
                    resp["device_flow"] = flows.start_flow(profiles[0])
                except Exception as exc:  # noqa: BLE001
                    resp["device_flow"] = {"status": "error", "error": str(exc)}
            self._send_json(HTTPStatus.OK, resp)

        def _handle_enroll_submit(self) -> None:
            content_type = self.headers.get("Content-Type", "")
            uploaded_files: dict[str, tuple[str, bytes]] = {}
            text_fields: dict[str, str] = {}

            try:
                if content_type.lower().startswith("multipart/form-data"):
                    raw_bytes = self._read_body(max_bytes=5 * 1024 * 1024)
                    text_fields, uploaded_files = _parse_multipart_form(content_type, raw_bytes)
                else:
                    raw_body = self._read_body().decode("utf-8")
                    form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
                    text_fields = {k: (v[0].strip() if v else "") for k, v in form.items()}
            except (UnicodeDecodeError, ValueError) as exc:
                self._handle_enroll_form(str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            def field(name: str, default: str = "") -> str:
                val = text_fields.get(name)
                return val.strip() if val is not None else default

            if cfg.team.enroll_code and not self._is_login_active():
                provided = field("enroll_code")
                if not hmac.compare_digest(provided, cfg.team.enroll_code):
                    self._handle_enroll_form("Neplatný zvací kód týmu.", status=HTTPStatus.FORBIDDEN)
                    return

            try:
                user_id = validate_user_id(field("user_id"))
            except ValueError as exc:
                self._handle_enroll_form(str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            employment_type = normalize_employment_type(field("employment_type"), default="hpp")
            worksheet_name = field("worksheet_name") or field("worksheet_select")
            if not worksheet_name and employment_type != "dpp":
                self._handle_enroll_form("Vyplňte název listu v Excelu.", status=HTTPStatus.BAD_REQUEST)
                return

            if worksheet_name:
                ws_conflicts = registry.find_worksheet_conflicts(worksheet_name, exclude_user_id=user_id)
                if ws_conflicts:
                    other_labels = ", ".join(f"{u.display_name or u.user_id} ({u.user_id})" for u in ws_conflicts)
                    self._handle_enroll_form(
                        f"List '{worksheet_name}' už používá jiný uživatel ({other_labels}). "
                        "Vyberte prosím svůj vlastní jedinečný list v Excelu (např. při stejném příjmení).",
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return

            source = field("source", "home_assistant").lower()
            if cfg.team.allowed_sources and source not in cfg.team.allowed_sources:
                source = cfg.team.allowed_sources[0]
            elif source not in VALID_SOURCES or source == "windows_wifi":
                source = "home_assistant"

            auth_mode = field("auth_mode", "own").lower()
            if auth_mode not in ("own", "shared"):
                auth_mode = "own"
            if auth_mode == "shared" and not cfg.team.shared_auth_user_id:
                auth_mode = "own"

            ha_entity = field("ha_entity_id") or field("ha_entity_select")
            default_ssid_str = ", ".join(cfg.wifi.ssids) or "work-wifi"
            ssids = [s.strip() for s in field("wifi_ssids", default_ssid_str).split(",") if s.strip()] or list(cfg.wifi.ssids) or ["work-wifi"]
            default_states_str = ", ".join(cfg.presence.ha_active_states) or "home, on"
            ha_active_states = [s.strip() for s in field("ha_active_states", default_states_str).split(",") if s.strip()] or list(cfg.presence.ha_active_states) or ["home", "on"]

            raw_macs = ", ".join(x for x in (field("mac_addresses"), field("lan_mac_select")) if x)
            try:
                mac_addresses = parse_mac_list(raw_macs)
                nfc_tags = parse_tag_list(field("nfc_tags"))
            except ValueError as exc:
                self._handle_enroll_form(str(exc), status=HTTPStatus.BAD_REQUEST)
                return

            existing = registry.get_user(user_id)
            try:
                bonus_hours, bonus_items = _parse_bonus_from_form(
                    field,
                    text_fields,
                    existing.bonus_hours if existing else cfg.hours.bonus_hours,
                    existing.bonus_items if existing else cfg.hours.bonus_items,
                )
                max_hours = int(field("max_hours_per_day", str(cfg.hours.max_hours_per_day)))
                if max_hours < 1 or max_hours > 24:
                    raise ValueError("Maximum hodin za den musí být v rozsahu 1 až 24 h.")
            except ValueError as exc:
                self._handle_enroll_form(f"Neplatné nastavení hodin/bonusu: {exc}", status=HTTPStatus.BAD_REQUEST)
                return

            if "bonus_flags_present" in text_fields:
                bonus_on_non_working = bool(text_fields.get("bonus_on_non_working_days"))
                skip_wh = bool(text_fields.get("skip_weekends_and_holidays"))
            else:
                bonus_on_non_working = existing.bonus_on_non_working_days if existing else cfg.hours.bonus_on_non_working_days
                skip_wh = existing.skip_weekends_and_holidays if existing else cfg.hours.skip_weekends_and_holidays

            ideal_week_obj: dict[str, Any] | None = None
            xlsx_upload = uploaded_files.get("ideal_week_xlsx")
            if xlsx_upload and xlsx_upload[1]:
                target_sheet = field("ideal_week_sheet") or worksheet_name
                try:
                    ideal_week_obj = parse_ideal_week_xlsx_bytes(xlsx_upload[1], target_sheet)
                except ValueError as exc:
                    self._handle_enroll_form(f"Chyba při načítání .xlsx plánu pracovní doby: {exc}", status=HTTPStatus.BAD_REQUEST)
                    return
            else:
                ideal_week_raw = field("ideal_week")
                if ideal_week_raw:
                    try:
                        parsed_iw = json.loads(ideal_week_raw)
                        if not isinstance(parsed_iw, dict):
                            raise ValueError("JSON musí být objekt.")
                        ideal_week_obj = parsed_iw
                    except (json.JSONDecodeError, ValueError) as exc:
                        self._handle_enroll_form(f"Neplatný JSON pro ideální týden: {exc}", status=HTTPStatus.BAD_REQUEST)
                        return
                elif shared_plan_path.is_file():
                    try:
                        ideal_week_obj = parse_ideal_week_xlsx_bytes(shared_plan_path.read_bytes(), worksheet_name)
                    except ValueError:
                        ideal_week_obj = None

            profile = UserProfile(
                user_id=user_id,
                display_name=field("display_name") or (existing.display_name if existing else ""),
                email=existing.email if existing else "",
                enabled=True,
                source=source,
                ha_entity_id=ha_entity,
                webhook_token=existing.webhook_token if existing else generate_webhook_token(),
                worksheet_name=worksheet_name,
                wifi_ssids=ssids,
                bonus_hours=0.0 if employment_type == "dpp" else max(0.0, bonus_hours),
                bonus_items=[] if employment_type == "dpp" else bonus_items,
                max_hours_per_day=max(1, max_hours),
                skip_weekends_and_holidays=skip_wh,
                bonus_on_non_working_days=bonus_on_non_working,
                calendar_enabled=False if (auth_mode == "shared" or employment_type == "dpp") else cfg.calendar.enabled,
                calendar_subject=cfg.calendar.subject,
                ideal_week=None if employment_type == "dpp" else (ideal_week_obj if ideal_week_obj is not None else (existing.ideal_week if existing else None)),
                mac_addresses=mac_addresses if mac_addresses else (existing.mac_addresses if existing else []),
                nfc_tags=nfc_tags if nfc_tags else (existing.nfc_tags if existing else []),
                ha_active_states=ha_active_states,
                auth_mode=auth_mode,
                employment_type=employment_type,
            )
            registry.save_user(profile)
            if profile.email:
                account_meta_store.set_employment_type(profile.email, employment_type)

            if auth_mode == "own" and cfg.auth.client_id and not cfg.auth.client_id.startswith("<"):
                try:
                    flows.start_flow(profile)
                except Exception as exc:  # noqa: BLE001
                    self._handle_enroll_form(f"Profil uložen, ale nepodařilo se spustit přihlášení MS365: {exc}")
                    return

            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", f"/enroll/{urllib.parse.quote(user_id)}?new=1")
            self.end_headers()

        def _handle_pkce_start(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_html(HTTPStatus.BAD_REQUEST, "Neplatné ID", "<div class='card'><h1>Neplatné ID uživatele</h1></div>")
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_html(HTTPStatus.NOT_FOUND, "Nenalezeno", "<div class='card'><h1>Uživatel nenalezen</h1></div>")
                return
            try:
                flows.start_pkce_flow(profile)
            except Exception as exc:  # noqa: BLE001
                with flows._lock:  # noqa: SLF001
                    flows._flows[user_id] = {"status": "error", "error": str(exc)}  # noqa: SLF001
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", f"/enroll/{urllib.parse.quote(user_id)}")
            self.end_headers()

        def _handle_pkce_complete(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_html(HTTPStatus.BAD_REQUEST, "Neplatné ID", "<div class='card'><h1>Neplatné ID uživatele</h1></div>")
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_html(HTTPStatus.NOT_FOUND, "Nenalezeno", "<div class='card'><h1>Uživatel nenalezen</h1></div>")
                return
            try:
                raw_body = self._read_body(max_bytes=16 * 1024).decode("utf-8")
                form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
                callback_url = (form.get("callback_url") or [""])[0].strip()
                flows.complete_pkce_flow(profile, callback_url)
            except Exception as exc:  # noqa: BLE001
                with flows._lock:  # noqa: SLF001
                    flows._flows[user_id] = {"status": "error", "error": str(exc)}  # noqa: SLF001
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", f"/enroll/{urllib.parse.quote(user_id)}")
            self.end_headers()

        def _handle_enroll_settings_submit(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_html(HTTPStatus.BAD_REQUEST, "Neplatné ID", "<div class='card'><h1>Neplatné ID uživatele</h1></div>")
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_html(HTTPStatus.NOT_FOUND, "Nenalezeno", "<div class='card'><h1>Uživatel nenalezen</h1></div>")
                return
            try:
                raw_body = self._read_body(max_bytes=32 * 1024).decode("utf-8")
                form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
                text_fields = {k: (v[0].strip() if v else "") for k, v in form.items()}
            except (UnicodeDecodeError, ValueError) as exc:
                self._handle_enroll_detail(user_id, settings_error=str(exc))
                return

            def sfield(name: str, default: str = "") -> str:
                val = text_fields.get(name)
                return val.strip() if val is not None else default

            if cfg.team.enroll_code and not self._is_login_active():
                provided = sfield("enroll_code")
                if not hmac.compare_digest(provided, cfg.team.enroll_code):
                    self._handle_enroll_detail(user_id, settings_error="Neplatný zvací kód týmu.")
                    return

            try:
                bonus_hours, bonus_items = _parse_bonus_from_form(
                    sfield,
                    text_fields,
                    profile.bonus_hours,
                    profile.bonus_items,
                )
                max_hours = int(sfield("max_hours_per_day", str(profile.max_hours_per_day)))
                if max_hours < 1 or max_hours > 24:
                    raise ValueError("Maximum hodin za den musí být v rozsahu 1 až 24 h.")
            except ValueError as exc:
                self._handle_enroll_detail(user_id, settings_error=str(exc))
                return

            profile.bonus_hours = bonus_hours
            profile.bonus_items = bonus_items
            profile.max_hours_per_day = max_hours
            if "employment_type" in text_fields and text_fields["employment_type"]:
                new_emp = normalize_employment_type(text_fields["employment_type"], default=profile.employment_type)
                profile.employment_type = new_emp
                if new_emp == "dpp":
                    profile.calendar_enabled = False
                elif not profile.worksheet_name.strip():
                    profile.worksheet_name = profile.display_name.split()[-1] if profile.display_name.strip() else profile.user_id
                if profile.email:
                    account_meta_store.set_employment_type(profile.email, new_emp)
            if "bonus_flags_present" in text_fields:
                profile.bonus_on_non_working_days = bool(text_fields.get("bonus_on_non_working_days"))
                profile.skip_weekends_and_holidays = bool(text_fields.get("skip_weekends_and_holidays"))
            registry.save_user(profile)
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", f"/enroll/{urllib.parse.quote(user_id)}?saved=hours")
            self.end_headers()

        def _handle_enroll_detail(
            self,
            raw_user_id: str,
            show_token: bool = False,
            saved_flag: str = "",
            settings_error: str = "",
        ) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_html(HTTPStatus.BAD_REQUEST, "Neplatné ID", "<div class='card'><h1>Neplatné ID uživatele</h1></div>")
                return

            profile = registry.get_user(user_id)
            if profile is None:
                self._send_html(HTTPStatus.NOT_FOUND, "Nenalezeno", "<div class='card'><h1>Uživatel nenalezen</h1></div>")
                return

            ms_ok = registry.has_effective_token(profile, cfg)
            flow = flows.get_status(user_id)
            pkce = flows.get_pkce_status(user_id) if hasattr(flows, "get_pkce_status") else {"status": "idle"}
            uid_esc = html.escape(user_id)
            uid_q_path = urllib.parse.quote(user_id)
            name_esc = html.escape(profile.display_name or profile.user_id)
            sheet_esc = html.escape(profile.worksheet_name)

            pkce_block = ""
            if profile.auth_mode == "own" and not ms_ok and flow.get("status") != "completed":
                if pkce.get("status") == "pkce_pending":
                    auth_uri_esc = html.escape(str(pkce.get("auth_uri", "")))
                    pkce_block = (
                        "<div style='margin-top:1rem;padding-top:0.8rem;border-top:1px dashed #8886'>"
                        "<h3 style='margin:0 0 0.4rem'>Přihlášení přes prohlížeč (PKCE)</h3>"
                        f"<p>1. <a class='btn' href='{auth_uri_esc}' target='_blank' rel='noopener'>Otevřít Microsoft přihlášení ↗</a></p>"
                        "<p>2. Po přihlášení se prohlížeč přesměruje na <code>http://localhost/?code=...</code> "
                        "(nevadí, že stránka nepůjde načíst). Zkopíruj <strong>celou adresu</strong> z adresního řádku a vlož ji sem:</p>"
                        f"<form method='post' action='/enroll/{uid_q_path}/pkce-complete'>"
                        "<input name='callback_url' required placeholder='http://localhost/?code=...&amp;state=...'>"
                        "<p style='margin-top:0.6rem'><button class='btn' type='submit'>Dokončit připojení</button></p>"
                        "</form></div>"
                    )
                else:
                    pkce_block = (
                        "<div style='margin-top:1rem;padding-top:0.8rem;border-top:1px dashed #8886'>"
                        "<p><small class='muted'>Blokuje správce Microsoft 365 přihlášení přes Device Code?</small></p>"
                        f"<form method='post' action='/enroll/{uid_q_path}/pkce-start' style='margin:0'>"
                        "<button class='btn secondary' type='submit'>Přihlásit přes prohlížeč (PKCE)</button>"
                        "</form></div>"
                    )

            if profile.auth_mode == "shared":
                lbl_esc = html.escape(cfg.team.shared_auth_label)
                status_text = "Sdílený účet připojen ✅" if ms_ok else "Sdílený účet čeká na přihlášení správce"
                border_col = "#00A95D" if ms_ok else "#F79420"
                auth_block = (
                    f"<div class='card' style='border-color:{border_col}'>"
                    f"<h2>{status_text}</h2>"
                    f"<p>Zápis do výkazu je svěřen <strong>{lbl_esc}</strong> (zapisuje pouze do vašeho listu <strong>{sheet_esc}</strong>, nikoliv do osobního kalendáře správce).</p>"
                    "</div>"
                )
            elif pkce.get("status") == "pkce_pending":
                auth_block = (
                    "<div id='ms-status' class='card' style='border-color:#EE4037'>"
                    "<h2>Krok 2: Připojte svůj účet Microsoft 365 (PKCE)</h2>"
                    f"{pkce_block}"
                    "</div>"
                )
            elif flow.get("status") == "pending":
                code_esc = html.escape(str(flow.get("user_code", "")))
                uri_esc = html.escape(str(flow.get("verification_uri", "https://microsoft.com/devicelogin")))
                auth_block = (
                    "<div id='ms-status' class='card' style='border-color:#EE4037'>"
                    "<h2>Krok 2: Připojte svůj účet Microsoft 365</h2>"
                    f"<p>1. Otevřete <a href='{uri_esc}' target='_blank' rel='noopener'>{uri_esc}</a></p>"
                    f"<p>2. Zadejte kód: <span class='code-box'>{code_esc}</span></p>"
                    "<p><small class='muted'>Stránka se automaticky obnoví, jakmile přihlášení dokončíte.</small></p>"
                    f"{pkce_block}"
                    "</div>"
                    f"<script>setInterval(async()=>{{try{{const r=await fetch('/api/enroll/{uid_esc}/status');const d=await r.json();if(d.flow_status==='completed'||d.flow_status==='error'||d.ms_connected)location.reload();}}catch(e){{}}}},3000);</script>"
                )
            elif ms_ok or flow.get("status") == "completed":
                email_esc = html.escape(profile.email or str(flow.get("email", "")))
                auth_block = (
                    "<div class='card' style='border-color:#00A95D'>"
                    "<h2>Microsoft 365 připojeno ✅</h2>"
                    f"<p>Účet: <strong>{name_esc}</strong> ({email_esc})</p>"
                    "</div>"
                )
            elif flow.get("status") == "error":
                err_esc = html.escape(str(flow.get("error", "")))
                auth_block = (
                    "<div class='card' style='border-color:#EE4037'>"
                    "<h2>Chyba při přihlášení Microsoft 365</h2>"
                    f"<p>{err_esc}</p>"
                    f"<p><a class='btn secondary' href='/enroll'>Zkusit znovu</a></p>"
                    f"{pkce_block}"
                    "</div>"
                )
            else:
                auth_block = (
                    "<div class='card' style='border-color:#F79420'>"
                    "<h2>Microsoft 365 čeká na připojení</h2>"
                    "<p>Přihlaste se přes CLI (<code>dochazka.py login --user "
                    f"{uid_esc}</code>) nebo tlačítkem níže.</p>"
                    f"{pkce_block}"
                    "</div>"
                )

            webhook_block = ""
            if profile.source == "webhook":
                if show_token:
                    tok = html.escape(profile.webhook_token)
                    host_hdr = html.escape(self.headers.get("Host") or f"localhost:{cfg.team.web_port}")
                    sample_ssid = html.escape(profile.wifi_ssids[0] if profile.wifi_ssids else (cfg.wifi.ssids[0] if cfg.wifi.ssids else "Work-WiFi"))
                    webhook_block = (
                        "<div class='card'>"
                        "<h2>Nastavení mobilního webhooku (uložte si token!)</h2>"
                        "<p>Token se z bezpečnostních důvodů zobrazuje pouze bezprostředně po registraci:</p>"
                        f"<pre>Authorization: Bearer {tok}</pre>"
                        "<p><strong>Příchod na pracovní Wi-Fi (MacroDroid / Tasker / iOS Zkratky):</strong></p>"
                        f"<pre>curl -X POST http://{host_hdr}/api/webhook/{uid_esc}/checkin \\\n"
                        f"  -H \"Authorization: Bearer {tok}\" \\\n"
                        "  -H \"Content-Type: application/json\" \\\n"
                        f"  -d '{{\"ssid\":\"{sample_ssid}\"}}'</pre>"
                        "<p><strong>Odchod z pracovní Wi-Fi:</strong></p>"
                        f"<pre>curl -X POST http://{host_hdr}/api/webhook/{uid_esc}/checkout \\\n"
                        f"  -H \"Authorization: Bearer {tok}\"</pre>"
                        "</div>"
                    )
                else:
                    webhook_block = (
                        "<div class='card'><h2>Webhook je aktivní</h2>"
                        "<p><small class='muted'>Pro zobrazení tokenu znovu odešlete formulář na <a href='/enroll'>/enroll</a>.</small></p></div>"
                    )

            ideal_week_card = _build_ideal_week_card(profile.ideal_week)
            presence_items: list[str] = []
            if profile.mac_addresses:
                presence_items.append(
                    f"<li><strong>MAC adresy (LAN/DHCP):</strong> {html.escape(', '.join(profile.mac_addresses))}</li>"
                )
            if profile.nfc_tags:
                presence_items.append(
                    f"<li><strong>NFC tagy:</strong> {html.escape(', '.join(profile.nfc_tags))}</li>"
                )
            if profile.ha_entity_id:
                presence_items.append(
                    f"<li><strong>HA entita:</strong> <code>{html.escape(profile.ha_entity_id)}</code> "
                    f"(stavy: {html.escape(', '.join(profile.ha_active_states))})</li>"
                )
            presence_card = (
                "<div class='card'><h2>Metody detekce přítomnosti</h2><ul>"
                + "".join(presence_items)
                + "</ul></div>"
                if presence_items
                else ""
            )
            today = datetime.now(tz).date()
            cur_month = today.strftime("%Y-%m")
            user_cfg = build_user_config(cfg, profile, registry)
            store = AttendanceStore(registry.user_log_path(user_id))
            shortfall = compute_monthly_shortfall(
                cfg=user_cfg,
                store=store,
                ideal_week=profile.ideal_week,
                year=today.year,
                month=today.month,
                today=today,
            )
            def_rows: list[str] = []
            for item in shortfall["deficient_days"][:31]:
                def_rows.append(
                    f"<tr>"
                    f"<td>{html.escape(item['date'])}</td>"
                    f"<td>{html.escape(item['weekday_cz'])}</td>"
                    f"<td>{item['planned_hours']:g} h</td>"
                    f"<td>{item['actual_hours']:g} h</td>"
                    f"<td><strong>{item['topup_to_hours']:g} h</strong></td>"
                    f"<td>+{item['delta_hours']:g} h</td>"
                    f"</tr>"
                )
            def_table = (
                "<table><thead><tr><th>Datum</th><th>Den</th><th>Plán</th><th>Aktuálně</th><th>Dorovnat na</th><th>Rozdíl</th></tr></thead>"
                f"<tbody>{''.join(def_rows)}</tbody></table>"
                if def_rows
                else "<p><span class='badge ok'>Všechny pracovní dny k dnešku splňují minimum.</span></p>"
            )
            uid_q = urllib.parse.quote(user_id)
            secret_input_html = (
                ""
                if self._is_login_active()
                else (
                    "<label for='action-secret'>Zvací kód týmu / osobní webhook token (nutný pro zápis)</label>"
                    "<input id='action-secret' type='password' autocomplete='off' placeholder='TEAM_ENROLL_CODE nebo webhook token'>"
                )
            )
            topup_card = (
                "<div id='topup' class='card' style='border-color:" + ("#F79420" if shortfall["has_shortfall"] else "#00A95D") + "'>"
                f"<h2>Měsíční minimum hodin ({html.escape(cur_month)})</h2>"
                f"<p>Odpracováno: <strong>{shortfall['actual_to_date_hours']:g} h</strong> | "
                f"Minimum k dnešku: <strong>{shortfall['expected_to_date_hours']:g} h</strong> | "
                f"Fond měsíce: <strong>{shortfall['monthly_target_hours']:g} h</strong> | "
                f"K dorovnání: <strong>+{shortfall['topup_total_hours']:g} h</strong></p>"
                f"{def_table}"
                f"{secret_input_html}"
                "<p style='display:flex;flex-wrap:wrap;gap:0.5rem;margin-top:0.8rem;margin-bottom:0'>"
                f"<button id='topup-run-btn' class='btn' type='button'>⚡ Dorovnat chybějící dny (+{shortfall['topup_total_hours']:g} h)</button>"
                "<button id='notif-btn' class='btn secondary' type='button'>🔔 Upozornění v prohlížeči</button>"
                "</p>"
                "<div id='topup-out' class='status-msg'></div>"
                "</div>"
            )
            cal_card = (
                "<details id='calendar-sync' class='card'><summary>Zpětný zápis do Outlook kalendáře &amp; kontrola duplicit</summary>"
                f"<p><small class='muted'>Zpracuje celý rok <strong>{today.year}</strong> najednou "
                f"(od <code>{today.year}-01-01</code> do <code>{today.year}-12-31</code>).</small></p>"
                "<p style='display:flex;flex-wrap:wrap;gap:0.5rem;margin-top:0.8rem;margin-bottom:0'>"
                "<button id='bf-run-btn' class='btn' type='button'>Zapsat dny z výkazu do Outlooku</button>"
                "<button id='ded-run-btn' class='btn secondary' type='button'>Smazat nalezené duplicity</button>"
                "</p>"
                "<div id='cal-out' class='status-msg'></div>"
                "</details>"
            )
            planned_d, start_dh, start_dm, _dspan = ideal_week_day_plan(
                profile.ideal_week,
                today,
                default_hours=8.0,
                default_start_hour=user_cfg.hours.default_start_hour,
            )
            def_sd = f"{start_dh:02d}:{start_dm:02d}"
            dur_dm = min(23 * 60 + 59, start_dh * 60 + start_dm + int(round((planned_d if planned_d > 0 else 8.0) * 60)))
            def_ed = f"{dur_dm // 60:02d}:{dur_dm % 60:02d}"
            bonus_detail_str = format_bonus_detail(profile.bonus_hours, profile.bonus_items)
            lh_split = _split_bonus_for_form(profile.bonus_hours, profile.bonus_items)
            manual_card = (
                "<div id='log-hours' class='card'>"
                "<h2>⚡ Zapsat docházku</h2>"
                "<span class='sec-label'>V práci (zapíše se do Outlook kalendáře i do výkazu)</span>"
                "<div class='grid'>"
                f"<div><label for='lh-date'>Datum</label><input id='lh-date' type='date' value='{today.isoformat()}'></div>"
                f"<div><label for='lh-start'>Od</label><input id='lh-start' type='time' value='{def_sd}'></div>"
                f"<div><label for='lh-end'>Do</label><input id='lh-end' type='time' value='{def_ed}'></div>"
                "<div><label for='lh-hours'>Nebo hodiny v práci</label><input id='lh-hours' type='number' step='0.5' min='0' max='24' placeholder='0 = jen mimo prac.'></div>"
                "</div>"
                "<span class='sec-label'>Mimo pracoviště (zapíše se jen do výkazu, NE do Outlooku)</span>"
                "<div class='grid'>"
                f"<div><label for='lh-wfh'>Práce z domova / WFH (h)</label><input id='lh-wfh' type='number' step='0.25' min='0' max='12' value='{lh_split['wfh']:g}'></div>"
                f"<div><label for='lh-commute'>Dojíždění / commute (h)</label><input id='lh-commute' type='number' step='0.25' min='0' max='12' value='{lh_split['commute']:g}'></div>"
                f"<div><label for='lh-ooo'>Mimo pracoviště / příprava (h)</label><input id='lh-ooo' type='number' step='0.25' min='0' max='12' value='{lh_split['ooo']:g}'></div>"
                f"<div><label for='lh-other'>Jiné (h)</label><input id='lh-other' type='number' step='0.25' min='0' max='12' value='{lh_split['custom_hours']:g}'></div>"
                "</div>"
                "<div><label for='lh-note'>Poznámka (nepovinné)</label><input id='lh-note' placeholder='volitelná poznámka'></div>"
                "<div id='lh-preview' class='live-preview'></div>"
                "<p style='margin-top:0.9rem;margin-bottom:0'>"
                "<button id='lh-save-btn' class='btn' type='button'>⚡ Zapsat docházku</button>"
                "</p>"
                "<div id='lh-out' class='status-msg'></div>"
                "</div>"
            )
            presence_details = (
                f"<details class='card'><summary>Nastavení detekce přítomnosti ({html.escape(profile.source)})</summary>"
                + presence_card.replace("<div class='card'><h2>Metody detekce přítomnosti</h2>", "").replace("</div>", "")
                + "</details>"
                if presence_card
                else ""
            )
            ideal_details = (
                f"<details class='card'><summary>Plán pracovní doby (ideální týden)</summary>"
                + ideal_week_card.replace("<div class='card'><h2>Plán pracovní doby (ideální týden)</h2>", "").replace("</div>", "")
                + "</details>"
                if ideal_week_card
                else ""
            )
            webhook_wrapped = (
                webhook_block
                if (show_token or not webhook_block)
                else f"<details class='card'><summary>Mobilní webhook</summary>{webhook_block.replace('<div class=\'card\'>', '').replace('</div>', '')}</details>"
            )
            actions_js = (
                "<script>"
                "(function(){"
                f"const UID={json.dumps(user_id)};"
                f"const MONTH={json.dumps(cur_month)};"
                f"const YEAR={today.year};"
                f"const MAX_H={profile.max_hours_per_day};"
                f"const STEP={cfg.hours.rounding_step};"
                "const secEl=document.getElementById('action-secret');"
                "try{const saved=sessionStorage.getItem('ds_secret');if(saved&&secEl)secEl.value=saved;}catch(e){}"
                "if(secEl)secEl.addEventListener('change',()=>{try{sessionStorage.setItem('ds_secret',secEl.value);}catch(e){}});"
                "function getHeaders(){const h={'Content-Type':'application/json'};const s=secEl?secEl.value.trim():'';if(s)h['Authorization']='Bearer '+s;return h;}"
                "function showMsg(el,cls,text){if(!el)return;el.className='status-msg show '+cls;el.textContent=text;}"
                "async function callSimple(url,body,outEl,fmtOk,reloadOnOk){showMsg(outEl,'','Pracuji…');try{const r=await fetch(url,{method:'POST',headers:getHeaders(),body:JSON.stringify(body)});const d=await r.json();if(!r.ok){showMsg(outEl,'err','Chyba: '+(d.error||'Požadavek selhal.'));return;}const msg=fmtOk(d);const w=(d.warnings&&d.warnings.length)?(' · ⚠ '+d.warnings[0]):'';showMsg(outEl,w?'warn':'ok',msg+w);if(reloadOnOk){setTimeout(()=>location.reload(),1400);}}catch(e){showMsg(outEl,'err','Chyba připojení: '+e);}}"
                "const nb=document.getElementById('notif-btn');"
                "if(nb)nb.addEventListener('click',async()=>{if(!('Notification' in window)){showMsg(document.getElementById('topup-out'),'warn','Prohlížeč nepodporuje upozornění.');return;}const p=await Notification.requestPermission();showMsg(document.getElementById('topup-out'),p==='granted'?'ok':'warn',p==='granted'?'✓ Upozornění v prohlížeči jsou zapnutá.':'Upozornění nebyla povolena.');});"
                "const tr=document.getElementById('topup-run-btn');"
                "const to=document.getElementById('topup-out');"
                "if(tr)tr.addEventListener('click',()=>callSimple('/api/users/'+encodeURIComponent(UID)+'/topup',{month:MONTH,dry_run:false},to,(d)=>'✓ Dorovnáno '+d.topped_up_days+' dní (+'+d.total_added_hours+' h).',true));"
                "const co=document.getElementById('cal-out');"
                "const br=document.getElementById('bf-run-btn');"
                "const dr=document.getElementById('ded-run-btn');"
                "if(br)br.addEventListener('click',()=>callSimple('/api/users/'+encodeURIComponent(UID)+'/backfill-calendar',{year:YEAR,dry_run:false},co,(d)=>'✓ Outlook doplněn: vytvořeno '+d.created+', přeskočeno '+(d.skipped_existing+d.skipped_duplicate)+'.',false));"
                "if(dr)dr.addEventListener('click',()=>callSimple('/api/users/'+encodeURIComponent(UID)+'/dedupe-calendar',{year:YEAR,apply:true},co,(d)=>'✓ Kontrola duplicit: nalezeno '+d.duplicate_groups+' skupin, smazáno '+d.deleted+'.',false));"
                "const lo=document.getElementById('lh-out');"
                "const sEl=document.getElementById('lh-start');"
                "const eEl=document.getElementById('lh-end');"
                "const hEl=document.getElementById('lh-hours');"
                "const wfhEl=document.getElementById('lh-wfh');"
                "const comEl=document.getElementById('lh-commute');"
                "const oooEl=document.getElementById('lh-ooo');"
                "const othEl=document.getElementById('lh-other');"
                "const pv=document.getElementById('lh-preview');"
                "function num(el){if(!el)return 0;const v=parseFloat((el.value||'').replace(',','.'));return v>0?v:0;}"
                "function physH(){const hrRaw=hEl?hEl.value.trim():'';if(hrRaw!==''){const v=parseFloat(hrRaw.replace(',','.'));return v>=0?v:0;}if(!sEl||!eEl||!sEl.value||!eEl.value)return 0;const [sh,sm]=sEl.value.split(':').map(Number);const [eh,em]=eEl.value.split(':').map(Number);const d=(eh*60+em-(sh*60+sm))/60;return d>0?d:0;}"
                "function updPv(){if(!pv)return;const p=physH();const off=num(wfhEl)+num(comEl)+num(oooEl)+num(othEl);const tot=Math.floor((p+off)/STEP+0.5)*STEP;const cal=p>0?(Math.round(p*100)/100+' h ('+sEl.value+'–'+eEl.value+')'):'nic (jen mimo pracoviště)';const over=tot>MAX_H?' · přenos +'+(Math.round((tot-MAX_H)*100)/100)+' h':'';pv.textContent='Outlook: '+cal+'  |  Výkaz: '+Math.min(MAX_H,tot)+' h'+over;}"
                "for(const el of [sEl,eEl,hEl,wfhEl,comEl,oooEl,othEl]){if(el)el.addEventListener('input',updPv);}"
                "updPv();"
                "const lhs=document.getElementById('lh-save-btn');"
                "if(lhs)lhs.addEventListener('click',()=>{const hr=hEl.value.trim();const body={date:document.getElementById('lh-date').value,start_time:sEl.value,end_time:hr!==''?'':eEl.value,hours:hr!==''?parseFloat(hr.replace(',','.')):null,wfh_hours:num(wfhEl),commute_hours:num(comEl),ooo_hours:num(oooEl),other_hours:num(othEl),note:document.getElementById('lh-note').value,write_calendar:true,write_excel:true,dry_run:false};callSimple('/api/users/'+encodeURIComponent(UID)+'/log-hours',body,lo,(d)=>'✓ '+(d.summary_text||'Uloženo.'),true);});"
                "})();"
                "</script>"
            )

            saved_banner = ""
            if saved_flag == "hours":
                saved_banner = (
                    "<div class='card' style='border-color:#00A95D'>"
                    "<strong>Uloženo:</strong> Nastavení přípočtu (bonusu) a denních limitů bylo aktualizováno."
                    "</div>"
                )
            elif settings_error:
                saved_banner = (
                    "<div class='card' style='border-color:#EE4037'>"
                    f"<strong>Chyba nastavení:</strong> {html.escape(settings_error)}"
                    "</div>"
                )

            settings_code_field = (
                "<label for='set_enroll_code'>Zvací kód týmu</label>"
                "<input id='set_enroll_code' name='enroll_code' type='password' required autocomplete='off'>"
                if (cfg.team.enroll_code and not self._is_login_active())
                else ""
            )
            settings_open = " open" if settings_error else ""
            bonus_settings_card = (
                f"<details id='bonus-settings' class='card'{settings_open}>"
                f"<summary>⚙️ Nastavení přípočtu (bonus: {html.escape(bonus_detail_str)}) a denního limitu</summary>"
                "<p><small class='muted'>Nastavte si přípočet za práci z domova (WFH), dojíždění (commute), práci mimo pracoviště "
                "nebo vlastní položku. Pro vypnutí bonusu nastavte všechny položky na <code>0</code>.</small></p>"
                f"<form method='post' action='/enroll/{uid_q_path}/settings'>"
                f"{settings_code_field}"
                + _render_bonus_fields_html(
                    "prof",
                    profile.bonus_hours,
                    profile.bonus_items,
                    profile.bonus_on_non_working_days,
                    profile.max_hours_per_day,
                    skip_weekends_and_holidays=profile.skip_weekends_and_holidays,
                )
                + "<p style='margin-top:1rem'><button class='btn' type='submit'>Uložit nastavení přípočtu</button></p>"
                "</form></details>"
            )

            emp_badge = (
                "<span class='badge'>DPP</span>"
                if profile.employment_type == "dpp"
                else "<span class='badge ok'>HPP</span>"
            )
            if profile.employment_type == "dpp":
                dpp_info_card = (
                    "<div id='dpp-profile-info' class='card'>"
                    "<h2>DPP účet – mimo HPP výkaz</h2>"
                    "<p>U tohoto účtu je HPP výkaz (SharePoint Excel), plán pracovní doby i upozornění na chybějící hodiny vypnuté. "
                    "V Infranetu se spravuje pouze účet a VPN.</p>"
                    f"<form method='post' action='/enroll/{uid_q_path}/settings' style='margin-top:0.75rem'>"
                    f"{settings_code_field}"
                    "<input type='hidden' name='employment_type' value='hpp'>"
                    "<button class='btn secondary' type='submit'>Přepnout zpět na HPP</button>"
                    "</form></div>"
                )
                body = (
                    f"{saved_banner}"
                    "<div class='card'>"
                    f"<h1>Profil: {name_esc} (<code>{uid_esc}</code>) {emp_badge}</h1>"
                    f"<p>Režim: <strong>DPP (mimo HPP výkaz)</strong> | Zdroj: <strong>{html.escape(profile.source)}</strong></p>"
                    "</div>"
                    f"{dpp_info_card}"
                    f"{presence_details}"
                    "<p><a class='btn secondary' href='/'>← Zpět na přehled týmu</a></p>"
                )
                self._send_html(HTTPStatus.OK, f"Registrace {user_id}", body)
                return

            body = (
                f"{saved_banner}"
                "<div class='card'>"
                f"<h1>Profil: {name_esc} (<code>{uid_esc}</code>) {emp_badge}</h1>"
                f"<p>List v Excelu: <strong>{sheet_esc}</strong> | Zdroj: <strong>{html.escape(profile.source)}</strong> | "
                f"Přípočet: <strong>{html.escape(bonus_detail_str)}</strong> | Max/den: <strong>{profile.max_hours_per_day} h</strong></p>"
                "</div>"
                f"{auth_block if flow.get('status') == 'pending' else ''}"
                f"{manual_card}"
                f"{bonus_settings_card}"
                f"{topup_card}"
                f"{cal_card}"
                f"{presence_details}"
                f"{ideal_details}"
                f"{'' if flow.get('status') == 'pending' else auth_block}"
                f"{webhook_wrapped}"
                "<p><a class='btn secondary' href='/'>← Zpět na přehled týmu</a></p>"
                f"{actions_js}"
            )
            self._send_html(HTTPStatus.OK, f"Registrace {user_id}", body)

        def _handle_enroll_status_api(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid user_id"})
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return
            flow = flows.get_status(user_id)
            self._send_json(
                HTTPStatus.OK,
                {
                    "enrolled": True,
                    "user_id": profile.user_id,
                    "display_name": profile.display_name,
                    "email": profile.email,
                    "ms_connected": registry.has_token_cache(user_id),
                    "flow_status": flow.get("status", "idle"),
                    "user_code": flow.get("user_code", ""),
                    "verification_uri": flow.get("verification_uri", ""),
                    "error": flow.get("error", ""),
                },
            )

        def _authorize_user_action(self, profile: UserProfile) -> bool:
            if self._current_session() is not None:
                return True
            provided = (
                _parse_bearer_token(self.headers.get("Authorization", ""))
                or self.headers.get("X-Enroll-Code", "").strip()
            )
            if not provided:
                return False
            if cfg.team.enroll_code and hmac.compare_digest(provided, cfg.team.enroll_code):
                return True
            if profile.webhook_token and hmac.compare_digest(provided, profile.webhook_token):
                return True
            return False

        def _try_user_graph_client(self, user_cfg: AppConfig) -> GraphClient | None:
            if not user_cfg.auth.token_cache_path.is_file():
                return None
            try:
                auth = GraphAuth(user_cfg.auth)
                token = auth.acquire_token(interactive_ok=False)
                return GraphClient(token)
            except Exception:  # noqa: BLE001
                return None

        def _handle_user_shortfall_api(self, raw_user_id: str, month_param: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
                year, month, _first, _last = parse_month_bounds(month_param or None, today=datetime.now(tz).date())
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return
            if profile.employment_type == "dpp":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "user_id": user_id,
                        "employment_type": "dpp",
                        "month": f"{year:04d}-{month:02d}",
                        "has_shortfall": False,
                        "actual_to_date_hours": 0.0,
                        "expected_to_date_hours": 0.0,
                        "monthly_target_hours": 0.0,
                        "topup_total_hours": 0.0,
                        "deficient_days": [],
                    },
                )
                return
            user_cfg = build_user_config(cfg, profile, registry)
            store = AttendanceStore(registry.user_log_path(user_id))
            report = compute_monthly_shortfall(
                cfg=user_cfg,
                store=store,
                ideal_week=profile.ideal_week,
                year=year,
                month=month,
                today=datetime.now(tz).date(),
            )
            report["user_id"] = user_id
            self._send_json(HTTPStatus.OK, report)

        def _handle_user_settings_get_api(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid user_id"})
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return
            if not self._authorize_user_action(profile):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "user_id": profile.user_id,
                    "bonus_hours": profile.bonus_hours,
                    "bonus_items": list(profile.bonus_items),
                    "bonus_summary": format_bonus_detail(profile.bonus_hours, profile.bonus_items),
                    "bonus_on_non_working_days": profile.bonus_on_non_working_days,
                    "skip_weekends_and_holidays": profile.skip_weekends_and_holidays,
                    "max_hours_per_day": profile.max_hours_per_day,
                    "employment_type": profile.employment_type,
                },
            )

        def _handle_user_settings_post_api(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid user_id"})
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return
            if not self._authorize_user_action(profile):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid or missing enroll code / token"})
                return
            try:
                raw = self._read_body(max_bytes=16 * 1024)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(payload, dict):
                    raise ValueError("JSON must be an object.")
                if "bonus_items" in payload:
                    new_items = normalize_bonus_items(payload.get("bonus_items"))
                    new_hours = resolve_bonus_hours(payload.get("bonus_hours"), new_items)
                    if new_hours > 12:
                        raise ValueError("Celkový denní přípočet (bonus) nesmí překročit 12 h.")
                    profile.bonus_items = new_items
                    profile.bonus_hours = new_hours
                elif "bonus_hours" in payload:
                    raw_bh = payload.get("bonus_hours")
                    val = float(raw_bh if raw_bh is not None and str(raw_bh).strip() != "" else 0.0)
                    if val < 0 or val > 12:
                        raise ValueError("bonus_hours musí být v rozsahu 0 až 12 h.")
                    profile.bonus_items = []
                    profile.bonus_hours = round(val, 2)
                if "bonus_on_non_working_days" in payload:
                    profile.bonus_on_non_working_days = bool(payload.get("bonus_on_non_working_days"))
                if "skip_weekends_and_holidays" in payload:
                    profile.skip_weekends_and_holidays = bool(payload.get("skip_weekends_and_holidays"))
                if "max_hours_per_day" in payload:
                    mh = int(payload.get("max_hours_per_day"))
                    if mh < 1 or mh > 24:
                        raise ValueError("max_hours_per_day musí být v rozsahu 1 až 24 h.")
                    profile.max_hours_per_day = mh
                if "employment_type" in payload:
                    new_emp = normalize_employment_type(payload.get("employment_type"), default=profile.employment_type)
                    profile.employment_type = new_emp
                    if new_emp == "dpp":
                        profile.calendar_enabled = False
                    elif not profile.worksheet_name.strip():
                        profile.worksheet_name = profile.display_name.split()[-1] if profile.display_name.strip() else profile.user_id
                    if profile.email:
                        account_meta_store.set_employment_type(profile.email, new_emp)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            saved = registry.save_user(profile)
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "user_id": saved.user_id,
                    "bonus_hours": saved.bonus_hours,
                    "bonus_items": list(saved.bonus_items),
                    "bonus_summary": format_bonus_detail(saved.bonus_hours, saved.bonus_items),
                    "bonus_on_non_working_days": saved.bonus_on_non_working_days,
                    "skip_weekends_and_holidays": saved.skip_weekends_and_holidays,
                    "max_hours_per_day": saved.max_hours_per_day,
                    "employment_type": saved.employment_type,
                },
            )

        def _handle_user_log_hours_api(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid user_id"})
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return
            if not self._authorize_user_action(profile):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid or missing enroll code / token"})
                return
            try:
                raw = self._read_body(max_bytes=16 * 1024)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(payload, dict):
                    raise ValueError("JSON must be an object.")
                raw_date = str(payload.get("date") or "").strip()
                target_date = date.fromisoformat(raw_date) if raw_date else datetime.now(tz).date()
                raw_hours = payload.get("hours")
                hours_val = float(raw_hours) if (raw_hours is not None and str(raw_hours).strip() != "") else None
                start_time = str(payload.get("start_time") or "").strip()
                end_time = str(payload.get("end_time") or "").strip()
                raw_bonus = payload.get("bonus_hours")
                bonus_override: float | None = (
                    float(raw_bonus)
                    if (raw_bonus is not None and str(raw_bonus).strip() != "")
                    else None
                )
                bonus_items_override: list[dict[str, Any]] | None = None
                part_keys = ("wfh_hours", "commute_hours", "ooo_hours", "other_hours")
                if "bonus_items" in payload and isinstance(payload.get("bonus_items"), list):
                    bonus_items_override = normalize_bonus_items(payload.get("bonus_items"))
                    bonus_override = resolve_bonus_hours(0.0, bonus_items_override)
                    if bonus_override > 12:
                        raise ValueError("Součet hodin mimo pracoviště nesmí překročit 12 h.")
                elif any(k in payload for k in part_keys):
                    def _pnum(key: str) -> float:
                        rv = payload.get(key)
                        if rv is None or str(rv).strip() == "":
                            return 0.0
                        fv = float(str(rv).replace(",", "."))
                        if fv < 0 or fv > 12:
                            raise ValueError(f"{key} musí být v rozsahu 0 až 12 h.")
                        return round(fv, 2)

                    raw_parts: list[dict[str, Any]] = []
                    for key, label in (
                        ("wfh_hours", BONUS_CAT_WFH),
                        ("commute_hours", BONUS_CAT_COMMUTE),
                        ("ooo_hours", BONUS_CAT_OOO),
                        ("other_hours", str(payload.get("other_label") or "Ostatní přípočet").strip()[:60] or "Ostatní přípočet"),
                    ):
                        pv = _pnum(key)
                        if pv > 0:
                            raw_parts.append({"label": label, "hours": pv})
                    bonus_items_override = normalize_bonus_items(raw_parts)
                    bonus_override = resolve_bonus_hours(0.0, bonus_items_override)
                    if bonus_override > 12:
                        raise ValueError("Součet hodin mimo pracoviště nesmí překročit 12 h.")
                excel_mode = str(payload.get("excel_mode") or "auto").strip().lower()
                note = str(payload.get("note") or "").strip()
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            user_cfg = build_user_config(cfg, profile, registry)
            store = AttendanceStore(registry.user_log_path(user_id))
            client = self._try_user_graph_client(user_cfg)
            try:
                result = log_manual_work_entry(
                    cfg=user_cfg,
                    store=store,
                    target_date=target_date,
                    start_time=start_time,
                    end_time=end_time,
                    hours=hours_val,
                    excel_mode=excel_mode,
                    bonus_hours_override=bonus_override,
                    bonus_items_override=bonus_items_override,
                    note=note,
                    ideal_week=profile.ideal_week,
                    write_calendar=bool(payload.get("write_calendar", True)),
                    write_excel=bool(payload.get("write_excel", True)),
                    dry_run=bool(payload.get("dry_run", False)),
                    client=client,
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            result["user_id"] = user_id
            self._send_json(HTTPStatus.OK, result)

        def _handle_user_topup_api(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid user_id"})
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return
            if not self._authorize_user_action(profile):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid or missing enroll code / token"})
                return
            try:
                raw = self._read_body(max_bytes=16 * 1024)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(payload, dict):
                    raise ValueError("JSON must be an object.")
                year, month, _first, _last = parse_month_bounds(
                    str(payload.get("month") or "") or None,
                    today=datetime.now(tz).date(),
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            user_cfg = build_user_config(cfg, profile, registry)
            store = AttendanceStore(registry.user_log_path(user_id))
            client = self._try_user_graph_client(user_cfg)
            result = apply_monthly_topup(
                cfg=user_cfg,
                store=store,
                ideal_week=profile.ideal_week,
                year=year,
                month=month,
                today=datetime.now(tz).date(),
                dry_run=bool(payload.get("dry_run", False)),
                skip_excel=bool(payload.get("skip_excel", False)),
                skip_calendar=bool(payload.get("skip_calendar", False)),
                client=client,
            )
            result["user_id"] = user_id
            self._send_json(HTTPStatus.OK, result)

        def _handle_user_backfill_calendar_api(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid user_id"})
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return
            if not self._authorize_user_action(profile):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid or missing enroll code / token"})
                return
            try:
                raw = self._read_body(max_bytes=16 * 1024)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(payload, dict):
                    raise ValueError("JSON must be an object.")
                today_d = datetime.now(tz).date()
                month_raw = str(payload.get("month") or "").strip()
                if month_raw:
                    _y, _m, start_d, end_d = parse_month_bounds(month_raw, today=today_d)
                else:
                    _y, start_d, end_d = parse_year_bounds(payload.get("year"), today=today_d)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            user_cfg = build_user_config(cfg, profile, registry)
            client = self._try_user_graph_client(user_cfg)
            if client is None:
                self._send_json(
                    HTTPStatus.PRECONDITION_FAILED,
                    {"error": "Microsoft 365 není připojen (chybí token cache). Nejprve se přihlaste přes /enroll."},
                )
                return
            try:
                result = backfill_calendar_from_excel(
                    client=client,
                    excel_cfg=user_cfg.excel,
                    calendar_cfg=user_cfg.calendar,
                    start_date=start_d,
                    end_date=end_d,
                    ideal_week=profile.ideal_week,
                    default_start_hour=user_cfg.hours.default_start_hour,
                    update_existing=bool(payload.get("update_existing", False)),
                    dry_run=bool(payload.get("dry_run", False)),
                )
            except GraphApiError as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)

        def _handle_user_dedupe_calendar_api(self, raw_user_id: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid user_id"})
                return
            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return
            if not self._authorize_user_action(profile):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid or missing enroll code / token"})
                return
            try:
                raw = self._read_body(max_bytes=16 * 1024)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(payload, dict):
                    raise ValueError("JSON must be an object.")
                today_d = datetime.now(tz).date()
                month_raw = str(payload.get("month") or "").strip()
                if month_raw:
                    _y, _m, start_d, end_d = parse_month_bounds(month_raw, today=today_d)
                else:
                    _y, start_d, end_d = parse_year_bounds(payload.get("year"), today=today_d)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            user_cfg = build_user_config(cfg, profile, registry)
            client = self._try_user_graph_client(user_cfg)
            if client is None:
                self._send_json(
                    HTTPStatus.PRECONDITION_FAILED,
                    {"error": "Microsoft 365 není připojen (chybí token cache). Nejprve se přihlaste přes /enroll."},
                )
                return
            try:
                result = dedupe_calendar_events(
                    client=client,
                    start_date=start_d,
                    end_date=end_d,
                    calendar_cfg=user_cfg.calendar,
                    apply=bool(payload.get("apply", False)),
                )
            except GraphApiError as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)

        def _handle_nfc_scan(self) -> None:
            expected_secret = cfg.presence.nfc_secret or cfg.team.enroll_code
            if not expected_secret:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "NFC endpoint requires NFC_WEBHOOK_SECRET or TEAM_ENROLL_CODE"},
                )
                return

            provided = _parse_bearer_token(self.headers.get("Authorization", "")) or self.headers.get("X-NFC-Secret", "").strip()
            if not provided or not hmac.compare_digest(provided, expected_secret):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "invalid or missing secret"})
                return

            try:
                raw = self._read_body(max_bytes=16 * 1024)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(payload, dict):
                    raise ValueError("JSON must be an object.")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid json payload"})
                return

            tag_id = str(payload.get("tag_id") or payload.get("uid") or "").strip()
            if not tag_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing tag_id"})
                return

            action = str(payload.get("action") or "toggle").strip().lower()
            reader = str(payload.get("reader") or "nfc").strip()
            now_local = datetime.now(tz).replace(tzinfo=None)
            try:
                result = dispatch_nfc_scan(
                    registry=registry,
                    tag_id=tag_id,
                    now_local=now_local,
                    action=action,
                    reader=reader,
                    debounce_seconds=cfg.presence.nfc_debounce_seconds,
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            status = HTTPStatus.OK if result.get("ok") else HTTPStatus.NOT_FOUND
            self._send_json(status, result)

        def _handle_webhook(self, raw_user_id: str, action: str) -> None:
            try:
                user_id = validate_user_id(raw_user_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid user_id"})
                return

            profile = registry.get_user(user_id)
            if profile is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "user not found"})
                return

            token = _parse_bearer_token(self.headers.get("Authorization", ""))
            if not token or not hmac.compare_digest(token, profile.webhook_token):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid or missing bearer token"})
                return

            payload: dict[str, Any] = {}
            try:
                raw = self._read_body(max_bytes=16 * 1024)
                if raw:
                    parsed_json = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed_json, dict):
                        payload = parsed_json
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json payload"})
                return

            now_local = datetime.now(tz).replace(tzinfo=None)
            ssid = str(payload.get("ssid") or (profile.wifi_ssids[0] if profile.wifi_ssids else (cfg.wifi.ssids[0] if cfg.wifi.ssids else "Work-WiFi"))).strip()
            store = AttendanceStore(registry.user_log_path(user_id))

            effective_action = action
            if action == "state":
                connected = bool(payload.get("connected", False))
                effective_action = "checkin" if connected else "checkout"

            if effective_action == "checkin":
                rec = store.record_checkin(now_local, ssid=ssid)
            else:
                rec = store.record_checkout(now_local, ssid=ssid)

            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "user_id": user_id,
                    "action": effective_action,
                    "date": now_local.date().isoformat(),
                    "timestamp": now_local.replace(microsecond=0).isoformat(),
                    "open_checkin": rec.get("open_checkin"),
                    "sessions": rec.get("sessions", []),
                },
            )

    return ThreadingHTTPServer((bind_host, bind_port), Handler)
