from __future__ import annotations

import base64
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta
from typing import Any

import msal
import requests

from .config import AuthConfig, CalendarConfig, ExcelConfig

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
EXCEL_EPOCH = date(1899, 12, 30)

_CZECH_MONTHS: dict[str, int] = {
    "leden": 1,
    "ledna": 1,
    "únor": 2,
    "unor": 2,
    "února": 2,
    "unora": 2,
    "březen": 3,
    "brezen": 3,
    "března": 3,
    "brezna": 3,
    "duben": 4,
    "dubna": 4,
    "květen": 5,
    "kveten": 5,
    "května": 5,
    "kvetna": 5,
    "červen": 6,
    "cerven": 6,
    "června": 6,
    "cervna": 6,
    "červenec": 7,
    "cervenec": 7,
    "července": 7,
    "cervence": 7,
    "srpen": 8,
    "srpna": 8,
    "září": 9,
    "zari": 9,
    "říjen": 10,
    "rijen": 10,
    "října": 10,
    "rijna": 10,
    "listopad": 11,
    "listopadu": 11,
    "prosinec": 12,
    "prosince": 12,
}

_ISO_DATE_RE = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$")
_DMY_DATE_RE = re.compile(r"^\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})\s*$")
_DM_DATE_RE = re.compile(r"^\s*(\d{1,2})\.\s*(\d{1,2})\.\s*$")
_MONTH_TOKEN_RE = re.compile(
    r"\b(leden|ledna|únor|unor|února|unora|březen|brezen|března|brezna|"
    r"duben|dubna|květen|kveten|května|kvetna|červen|cerven|června|cervna|"
    r"červenec|cervenec|července|cervence|srpen|srpna|září|zari|"
    r"říjen|rijen|října|rijna|listopad|listopadu|prosinec|prosince)\b",
    re.IGNORECASE,
)


def encode_sharepoint_url(share_url: str) -> str:
    encoded = base64.urlsafe_b64encode(share_url.encode("utf-8")).decode("ascii").rstrip("=")
    return f"u!{encoded}"


def col_letter_to_index(col: str) -> int:
    cleaned = col.strip().upper()
    if not cleaned or not cleaned.isalpha():
        raise ValueError(f"Neplatné označení sloupce Excelu: {col!r}")
    idx = 0
    for ch in cleaned:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def index_to_col_letter(idx: int) -> str:
    if idx < 0:
        raise ValueError(f"Index sloupce nesmí být záporný: {idx}")
    letters: list[str] = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def excel_serial_to_date(serial: int | float) -> date | None:
    if isinstance(serial, bool):
        return None
    if not isinstance(serial, (int, float)):
        return None
    # Plausible range for modern Excel dates (~1980 to ~2100)
    if serial < 29221 or serial > 73050:
        return None
    try:
        return EXCEL_EPOCH + timedelta(days=int(serial))
    except OverflowError:
        return None


def _parse_cell_date(cell: Any, target_year: int) -> date | None:
    if cell is None or cell == "":
        return None

    as_serial = excel_serial_to_date(cell)
    if as_serial is not None:
        return as_serial

    if isinstance(cell, str):
        text = cell.strip()
        m_iso = _ISO_DATE_RE.match(text)
        if m_iso:
            try:
                return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            except ValueError:
                return None

        m_dmy = _DMY_DATE_RE.match(text)
        if m_dmy:
            try:
                return date(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)))
            except ValueError:
                return None

        m_dm = _DM_DATE_RE.match(text)
        if m_dm:
            try:
                return date(target_year, int(m_dm.group(2)), int(m_dm.group(1)))
            except ValueError:
                return None

    return None


def _detect_month_in_row(row: list[Any]) -> int | None:
    for cell in row:
        if not isinstance(cell, str):
            continue
        match = _MONTH_TOKEN_RE.search(cell)
        if match:
            token = match.group(1).lower()
            if token in _CZECH_MONTHS:
                return _CZECH_MONTHS[token]
    return None


def _extract_day_number(cell: Any) -> int | None:
    if isinstance(cell, bool):
        return None
    if isinstance(cell, int) and 1 <= cell <= 31:
        return cell
    if isinstance(cell, float) and cell.is_integer() and 1 <= int(cell) <= 31:
        return int(cell)
    if isinstance(cell, str):
        text = cell.strip()
        if text.isdigit():
            val = int(text)
            if 1 <= val <= 31:
                return val
        m = re.match(r"^(\d{1,2})\.$", text)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 31:
                return val
    return None


def find_date_row(
    values: list[list[Any]],
    target_date: date,
    date_col_index: int = 0,
    row_offset: int = 1,
) -> int | None:
    """Return the 1-based Excel row number matching target_date, or None."""
    if not values:
        return None

    candidate_cols = [date_col_index]
    if date_col_index + 1 >= 0:
        candidate_cols.append(date_col_index + 1)
    if date_col_index - 1 >= 0:
        candidate_cols.append(date_col_index - 1)

    # Pass 1: exact Excel serial date or explicit date string in primary col (then adjacent cols)
    for col_idx in candidate_cols:
        for i, row in enumerate(values):
            if col_idx >= len(row):
                continue
            parsed = _parse_cell_date(row[col_idx], target_year=target_date.year)
            if parsed == target_date:
                return row_offset + i

    # Pass 2: vertical Czech month-header + day-number layout
    current_month: int | None = None
    for i, row in enumerate(values):
        detected_month = _detect_month_in_row(row)
        if detected_month is not None:
            current_month = detected_month
            continue
        if current_month == target_date.month and date_col_index < len(row):
            day_num = _extract_day_number(row[date_col_index])
            if day_num == target_date.day:
                return row_offset + i

    return None


def _clean_excel_hours(value: float | int) -> int | float:
    r = round(float(value), 2)
    return int(round(r)) if abs(r - round(r)) < 1e-9 else r


class GraphApiError(RuntimeError):
    """Raised when a Microsoft Graph API call fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GraphAuth:
    def __init__(self, auth_cfg: AuthConfig) -> None:
        self.cfg = auth_cfg
        self._cache = msal.SerializableTokenCache()
        self._load_cache()
        self._app: msal.PublicClientApplication | None = None

    def _load_cache(self) -> None:
        if self.cfg.token_cache_path.is_file():
            try:
                self._cache.deserialize(self.cfg.token_cache_path.read_text(encoding="utf-8"))
            except OSError:
                pass

    def _save_cache(self) -> None:
        if self._cache.has_state_changed:
            self.cfg.token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cfg.token_cache_path.write_text(self._cache.serialize(), encoding="utf-8")

    def _get_app(self) -> msal.PublicClientApplication:
        if not self.cfg.client_id:
            raise GraphApiError(
                "V config.json chybí 'auth.client_id' (ID aplikace z Microsoft Entra ID). "
                "Postupujte podle README.md a vyplňte client_id nebo proměnnou prostředí AZURE_CLIENT_ID."
            )
        if not self.cfg.tenant_id:
            raise GraphApiError("V config.json chybí 'auth.tenant_id'.")
        if self._app is None:
            authority = f"https://login.microsoftonline.com/{self.cfg.tenant_id}"
            self._app = msal.PublicClientApplication(
                client_id=self.cfg.client_id,
                authority=authority,
                token_cache=self._cache,
            )
        return self._app

    def _extract_token(self, result: dict[str, Any] | None) -> str:
        if not result or "access_token" not in result:
            err = (result or {}).get("error_description") or (result or {}).get("error") or "Neznámá chyba MSAL"
            raise GraphApiError(f"Nepodařilo se získat přihlašovací token: {err}")
        self._save_cache()
        return str(result["access_token"])

    def acquire_token(self, interactive_ok: bool = False, use_device_code: bool = False) -> str:
        app = self._get_app()
        accounts = app.get_accounts()
        if accounts:
            silent = app.acquire_token_silent(self.cfg.scopes, account=accounts[0])
            if silent and "access_token" in silent:
                self._save_cache()
                return str(silent["access_token"])

        if not interactive_ok:
            raise GraphApiError(
                "Chybí platný OAuth token v cache. Spusťte nejprve: python dochazka.py login"
            )

        if use_device_code:
            flow = app.initiate_device_flow(scopes=self.cfg.scopes)
            if "user_code" not in flow:
                raise GraphApiError(f"Nepodařilo se zahájit device-code přihlášení: {flow}")
            print(flow["message"], flush=True)
            result = app.acquire_token_by_device_flow(flow)
        else:
            result = app.acquire_token_interactive(scopes=self.cfg.scopes)

        return self._extract_token(result)

    def login(self, use_device_code: bool = False) -> dict[str, Any]:
        app = self._get_app()
        if use_device_code:
            flow = app.initiate_device_flow(scopes=self.cfg.scopes)
            if "user_code" not in flow:
                raise GraphApiError(f"Nepodařilo se zahájit device-code přihlášení: {flow}")
            print(flow["message"], flush=True)
            result = app.acquire_token_by_device_flow(flow)
        else:
            result = app.acquire_token_interactive(scopes=self.cfg.scopes)

        self._extract_token(result)
        return dict(result.get("id_token_claims") or {})


def sync_marker(target_date: date) -> str:
    return f"[dochazka-sync:{target_date.isoformat()}]"


class GraphClient:
    def __init__(self, access_token: str, session: requests.Session | None = None, timeout: int = 30) -> None:
        self.access_token = access_token
        self.timeout = timeout
        self.session = session or requests.Session()

    def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        allow_not_found: bool = False,
        max_retries: int = 3,
    ) -> dict[str, Any] | None:
        url = path_or_url if path_or_url.startswith("http") else f"{GRAPH_BASE_URL}{path_or_url}"
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)

        for attempt in range(max_retries):
            response = self.session.request(
                method=method,
                url=url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=self.timeout,
            )
            if response.status_code in (423, 429, 503, 504) and attempt < max_retries - 1:
                retry_after = response.headers.get("Retry-After")
                delay = float(retry_after) if (retry_after and retry_after.isdigit()) else float(2 ** attempt)
                time.sleep(min(delay, 15.0))
                continue

            if allow_not_found and response.status_code == 404:
                return None

            if not response.ok:
                detail = response.text[:500] if response.text else response.reason
                raise GraphApiError(
                    f"Microsoft Graph {method} {url} selhalo ({response.status_code}): {detail}",
                    status_code=response.status_code,
                )

            if response.status_code == 204 or not response.content:
                return {}
            return response.json()

        raise GraphApiError(f"Microsoft Graph {method} {url} selhalo po {max_retries} pokusech.")

    def get_me(self) -> dict[str, Any]:
        return self._request("GET", "/me") or {}

    def resolve_sharepoint_file(self, share_url: str) -> dict[str, Any]:
        encoded = encode_sharepoint_url(share_url)
        data = self._request("GET", f"/shares/{encoded}/driveItem") or {}
        parent = data.get("parentReference") or {}
        drive_id = parent.get("driveId")
        item_id = data.get("id")
        if not drive_id or not item_id:
            raise GraphApiError(f"Odpověď pro SharePoint odkaz neobsahuje driveId/id: {data}")
        return {
            "drive_id": str(drive_id),
            "item_id": str(item_id),
            "name": str(data.get("name", "")),
            "web_url": str(data.get("webUrl", "")),
        }

    def list_worksheets(self, drive_id: str, item_id: str) -> list[str]:
        data = self._request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/worksheets") or {}
        return [str(ws.get("name", "")) for ws in data.get("value", []) if ws.get("name")]

    def _worksheet_path(self, drive_id: str, item_id: str, worksheet_name: str) -> str:
        ws_enc = urllib.parse.quote(worksheet_name, safe="")
        return f"/drives/{drive_id}/items/{item_id}/workbook/worksheets('{ws_enc}')"

    def get_worksheet_used_range(self, drive_id: str, item_id: str, worksheet_name: str) -> dict[str, Any]:
        ws_path = self._worksheet_path(drive_id, item_id, worksheet_name)
        data = self._request("GET", f"{ws_path}/usedRange(valuesOnly=false)") or {}
        return {
            "address": str(data.get("address", "")),
            "row_index": int(data.get("rowIndex", 0)),
            "column_index": int(data.get("columnIndex", 0)),
            "row_count": int(data.get("rowCount", 0)),
            "column_count": int(data.get("columnCount", 0)),
            "values": data.get("values") or [],
            "formulas": data.get("formulas") or [],
        }

    def get_cell_formula(self, drive_id: str, item_id: str, worksheet_name: str, address: str) -> Any:
        ws_path = self._worksheet_path(drive_id, item_id, worksheet_name)
        data = self._request("GET", f"{ws_path}/range(address='{address}')") or {}
        formulas = data.get("formulas") or [[None]]
        if formulas and formulas[0]:
            return formulas[0][0]
        return None

    def patch_cell_value(
        self,
        drive_id: str,
        item_id: str,
        worksheet_name: str,
        address: str,
        value: Any,
        protect_formulas: bool = True,
    ) -> dict[str, Any]:
        if protect_formulas:
            existing_formula = self.get_cell_formula(drive_id, item_id, worksheet_name, address)
            if isinstance(existing_formula, str) and existing_formula.strip().startswith("="):
                raise GraphApiError(
                    f"Buňka {worksheet_name}!{address} obsahuje vzorec ({existing_formula}) — "
                    "zápis byl zablokován ochranou vzorců (protect_formulas=true)."
                )
        ws_path = self._worksheet_path(drive_id, item_id, worksheet_name)
        return (
            self._request(
                "PATCH",
                f"{ws_path}/range(address='{address}')",
                json_body={"values": [[value]]},
            )
            or {}
        )

    def update_attendance_row(
        self,
        drive_id: str,
        item_id: str,
        worksheet_name: str,
        row_num: int,
        start_dt: datetime,
        end_dt: datetime,
        total_hours: float | int,
        excel_cfg: ExcelConfig,
        note_text: str = "",
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        updates: list[tuple[str, Any]] = []
        if excel_cfg.hours_col:
            updates.append((f"{excel_cfg.hours_col}{row_num}", _clean_excel_hours(total_hours)))
        if excel_cfg.start_col:
            updates.append((f"{excel_cfg.start_col}{row_num}", start_dt.strftime(excel_cfg.time_format)))
        if excel_cfg.end_col:
            updates.append((f"{excel_cfg.end_col}{row_num}", end_dt.strftime(excel_cfg.time_format)))
        if excel_cfg.note_col and note_text:
            updates.append((f"{excel_cfg.note_col}{row_num}", note_text))

        if not updates:
            raise GraphApiError(
                "Není nastaven žádný cílový sloupec v config.json (excel.hours_col / start_col / end_col). "
                "Spusťte nejprve 'python dochazka.py inspect' a doplňte sloupce do config.json."
            )

        results: list[dict[str, Any]] = []
        for address, value in updates:
            if dry_run:
                results.append({"address": f"{worksheet_name}!{address}", "value": value, "dry_run": True})
            else:
                self.patch_cell_value(
                    drive_id=drive_id,
                    item_id=item_id,
                    worksheet_name=worksheet_name,
                    address=address,
                    value=value,
                    protect_formulas=excel_cfg.protect_formulas,
                )
                results.append({"address": f"{worksheet_name}!{address}", "value": value, "dry_run": False})
        return results

    def _find_marked_calendar_events(self, target_date: date, marker: str, timezone: str) -> list[dict[str, Any]]:
        start_iso = f"{target_date.isoformat()}T00:00:00"
        end_iso = f"{(target_date + timedelta(days=1)).isoformat()}T00:00:00"
        data = self._request(
            "GET",
            "/me/calendarView",
            params={
                "startDateTime": start_iso,
                "endDateTime": end_iso,
                "$select": "id,subject,body,bodyPreview,start,end",
                "$top": 50,
            },
            extra_headers={"Prefer": f'outlook.timezone="{timezone}"'},
        ) or {}
        matches: list[dict[str, Any]] = []
        for event in data.get("value", []):
            body = event.get("body") or {}
            content = str(body.get("content", ""))
            preview = str(event.get("bodyPreview", ""))
            if (marker in content or marker in preview) and event.get("id"):
                matches.append(event)
        matches.sort(key=lambda ev: str((ev.get("start") or {}).get("dateTime", "")))
        return matches

    def _find_marked_calendar_event(self, target_date: date, marker: str, timezone: str) -> str | None:
        matches = self._find_marked_calendar_events(target_date, marker, timezone)
        return str(matches[0]["id"]) if matches else None

    def list_calendar_events_range(
        self,
        start_date: date,
        end_date: date,
        timezone: str = "Europe/Prague",
    ) -> list[dict[str, Any]]:
        """Fetch all calendar events across [start_date, end_date] following @odata.nextLink."""
        start_iso = f"{start_date.isoformat()}T00:00:00"
        end_iso = f"{(end_date + timedelta(days=1)).isoformat()}T00:00:00"
        next_url: str | None = "/me/calendarView"
        params: dict[str, Any] | None = {
            "startDateTime": start_iso,
            "endDateTime": end_iso,
            "$select": "id,subject,body,bodyPreview,start,end,location",
            "$top": 100,
        }
        headers = {"Prefer": f'outlook.timezone="{timezone}"'}
        events: list[dict[str, Any]] = []
        while next_url:
            data = self._request("GET", next_url, params=params, extra_headers=headers) or {}
            params = None  # nextLink already embeds query parameters
            for item in data.get("value", []):
                if isinstance(item, dict) and item.get("id"):
                    events.append(item)
            raw_next = data.get("@odata.nextLink")
            next_url = str(raw_next) if raw_next else None
        return events

    def delete_calendar_event(self, event_id: str) -> None:
        self._request("DELETE", f"/me/events/{urllib.parse.quote(event_id, safe='')}")

    def create_calendar_event_from_window(
        self,
        start_dt: datetime,
        end_dt: datetime,
        subject: str,
        body_text: str,
        calendar_cfg: CalendarConfig,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "subject": subject,
            "start": {
                "dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": calendar_cfg.timezone,
            },
            "end": {
                "dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": calendar_cfg.timezone,
            },
            "showAs": calendar_cfg.show_as,
            "body": {
                "contentType": "text",
                "content": body_text,
            },
        }
        if calendar_cfg.location:
            payload["location"] = {"displayName": calendar_cfg.location}
        return self._request("POST", "/me/events", json_body=payload) or {}

    def update_calendar_event_from_window(
        self,
        event_id: str,
        start_dt: datetime,
        end_dt: datetime,
        subject: str,
        body_text: str,
        calendar_cfg: CalendarConfig,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "subject": subject,
            "start": {
                "dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": calendar_cfg.timezone,
            },
            "end": {
                "dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": calendar_cfg.timezone,
            },
            "showAs": calendar_cfg.show_as,
            "body": {
                "contentType": "text",
                "content": body_text,
            },
        }
        if calendar_cfg.location:
            payload["location"] = {"displayName": calendar_cfg.location}
        return (
            self._request(
                "PATCH",
                f"/me/events/{urllib.parse.quote(event_id, safe='')}",
                json_body=payload,
            )
            or {}
        )

    def sync_physical_calendar_sessions(
        self,
        target_date: date,
        sessions: list[tuple[datetime, datetime, str]],
        calendar_cfg: CalendarConfig,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        base_marker = sync_marker(target_date)
        results: list[dict[str, Any]] = []

        if dry_run:
            for idx, (start_dt, end_dt, ssid) in enumerate(sessions, start=1):
                duration_min = max(0, int(round((end_dt - start_dt).total_seconds() / 60.0)))
                results.append(
                    {
                        "action": "dry_run",
                        "index": idx,
                        "start": start_dt.strftime("%H:%M"),
                        "end": end_dt.strftime("%H:%M"),
                        "duration_minutes": duration_min,
                        "ssid": ssid,
                        "subject": calendar_cfg.subject,
                    }
                )
            return results

        existing = self._find_marked_calendar_events(target_date, base_marker, calendar_cfg.timezone)

        for idx, (start_dt, end_dt, ssid) in enumerate(sessions, start=1):
            duration_min = max(0, int(round((end_dt - start_dt).total_seconds() / 60.0)))
            hours_part, mins_part = divmod(duration_min, 60)
            session_marker = f"[dochazka-sync:{target_date.isoformat()}#{idx}]"
            body_text = (
                f"Fyzická přítomnost v práci.\n"
                f"Wi-Fi síť: {ssid}\n"
                f"Čas: {start_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M')} "
                f"({hours_part} h {mins_part:02d} min / {duration_min} min)\n"
                f"{base_marker} {session_marker}"
            )
            payload: dict[str, Any] = {
                "subject": calendar_cfg.subject,
                "start": {
                    "dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                    "timeZone": calendar_cfg.timezone,
                },
                "end": {
                    "dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                    "timeZone": calendar_cfg.timezone,
                },
                "showAs": calendar_cfg.show_as,
                "body": {
                    "contentType": "text",
                    "content": body_text,
                },
            }
            if calendar_cfg.location:
                payload["location"] = {"displayName": calendar_cfg.location}

            if idx - 1 < len(existing):
                event_id = str(existing[idx - 1]["id"])
                updated = self._request(
                    "PATCH",
                    f"/me/events/{urllib.parse.quote(event_id, safe='')}",
                    json_body=payload,
                ) or {}
                results.append(
                    {
                        "action": "updated",
                        "id": str(updated.get("id", event_id)),
                        "start": start_dt.strftime("%H:%M"),
                        "end": end_dt.strftime("%H:%M"),
                        "duration_minutes": duration_min,
                    }
                )
            else:
                created = self._request("POST", "/me/events", json_body=payload) or {}
                results.append(
                    {
                        "action": "created",
                        "id": str(created.get("id", "")),
                        "start": start_dt.strftime("%H:%M"),
                        "end": end_dt.strftime("%H:%M"),
                        "duration_minutes": duration_min,
                    }
                )

        # Clean up stale excess events if session count decreased on re-sync
        for stale in existing[len(sessions) :]:
            stale_id = str(stale["id"])
            self._request("DELETE", f"/me/events/{urllib.parse.quote(stale_id, safe='')}")
            results.append({"action": "deleted", "id": stale_id})

        return results

    def upsert_calendar_event(
        self,
        target_date: date,
        start_dt: datetime,
        end_dt: datetime,
        total_hours: float | int,
        connected_minutes: float,
        ssid: str,
        calendar_cfg: CalendarConfig,
        existing_event_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        marker = sync_marker(target_date)
        body_text = (
            f"Automaticky zapsaná docházka.\n"
            f"Wi-Fi síť: {ssid}\n"
            f"Čas na Wi-Fi: {connected_minutes:.0f} min ({connected_minutes / 60.0:.2f} h)\n"
            f"Vykázáno celkem (+bonus, max cap): {_clean_excel_hours(total_hours):g} h\n"
            f"{marker}"
        )
        payload: dict[str, Any] = {
            "subject": calendar_cfg.subject,
            "start": {
                "dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": calendar_cfg.timezone,
            },
            "end": {
                "dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": calendar_cfg.timezone,
            },
            "showAs": calendar_cfg.show_as,
            "body": {
                "contentType": "text",
                "content": body_text,
            },
        }
        if calendar_cfg.location:
            payload["location"] = {"displayName": calendar_cfg.location}

        if dry_run:
            return {
                "action": "dry_run",
                "id": existing_event_id,
                "payload": payload,
            }

        event_id = existing_event_id
        if event_id:
            updated = self._request(
                "PATCH",
                f"/me/events/{urllib.parse.quote(event_id, safe='')}",
                json_body=payload,
                allow_not_found=True,
            )
            if updated is not None:
                return {"action": "updated", "id": str(updated.get("id", event_id)), "event": updated}

        found_id = self._find_marked_calendar_event(target_date, marker, calendar_cfg.timezone)
        if found_id:
            updated = self._request(
                "PATCH",
                f"/me/events/{urllib.parse.quote(found_id, safe='')}",
                json_body=payload,
            ) or {}
            return {"action": "updated", "id": str(updated.get("id", found_id)), "event": updated}

        created = self._request("POST", "/me/events", json_body=payload) or {}
        return {"action": "created", "id": str(created.get("id", "")), "event": created}
