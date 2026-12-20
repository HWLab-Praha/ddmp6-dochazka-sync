from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

_NAME_RE = re.compile(r"^\s*(?:Name|Název)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_STATE_RE = re.compile(r"^\s*(?:State|Stav)\s*:\s*(.+?)\s*$", re.IGNORECASE)
# Strictly match SSID line, never "BSSID" or "AP BSSID"
_SSID_RE = re.compile(r"^\s*SSID\s*:\s*(.*?)\s*$", re.IGNORECASE)

_CONNECTED_STATES = frozenset({"connected", "připojeno", "pripojeno"})

_EVENT_SSID_RE = re.compile(r"(?:SSID|Název sítě)\s*:\s*([^\r\n]+)", re.IGNORECASE)


@dataclass
class WifiInterface:
    name: str
    state: str
    ssid: str

    @property
    def is_connected(self) -> bool:
        return self.state.strip().lower() in _CONNECTED_STATES


def _decode_command_output(raw: bytes) -> str:
    for enc in ("utf-8", "cp852", "cp1250"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_netsh_wlan_output(text: str) -> list[WifiInterface]:
    interfaces: list[WifiInterface] = []
    current_name = ""
    current_state = ""
    current_ssid = ""

    def flush() -> None:
        if current_name or current_state or current_ssid:
            interfaces.append(
                WifiInterface(
                    name=current_name.strip(),
                    state=current_state.strip(),
                    ssid=current_ssid.strip(),
                )
            )

    for line in text.splitlines():
        name_match = _NAME_RE.match(line)
        if name_match:
            flush()
            current_name = name_match.group(1)
            current_state = ""
            current_ssid = ""
            continue

        state_match = _STATE_RE.match(line)
        if state_match:
            current_state = state_match.group(1)
            continue

        ssid_match = _SSID_RE.match(line)
        if ssid_match:
            current_ssid = ssid_match.group(1)

    flush()
    return interfaces


def get_connected_ssids() -> list[str]:
    result = subprocess.run(
        ["netsh", "wlan", "show", "interfaces"],
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    output = _decode_command_output(result.stdout or b"")
    if result.returncode != 0 and not output.strip():
        return []
    return [iface.ssid for iface in parse_netsh_wlan_output(output) if iface.is_connected and iface.ssid]


def matches_target_wifi(ssid: str, targets: list[str], match_mode: str = "substring") -> bool:
    ssid_norm = ssid.strip().lower()
    if not ssid_norm:
        return False
    mode = match_mode.strip().lower()
    for target in targets:
        target_norm = target.strip().lower()
        if not target_norm:
            continue
        if mode == "exact":
            if ssid_norm == target_norm:
                return True
        else:
            if target_norm in ssid_norm:
                return True
    return False


def find_matching_ssid(connected_ssids: list[str], targets: list[str], match_mode: str = "substring") -> str | None:
    for ssid in connected_ssids:
        if matches_target_wifi(ssid, targets, match_mode=match_mode):
            return ssid
    return None


def _parse_event_timestamp(raw_value: object) -> datetime | None:
    if not raw_value:
        return None
    text = str(raw_value).strip()
    # Handle PowerShell /Date(1234567890000)/ JSON format
    ms_match = re.match(r"^/Date\((-?\d+)\)/$", text)
    if ms_match:
        ms = int(ms_match.group(1))
        return datetime.fromtimestamp(ms / 1000.0)
    # Handle ISO 8601
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def parse_wlan_eventlog_entries(
    entries: list[dict[str, object]],
    target_date: date,
    targets: list[str],
    match_mode: str = "substring",
    now: datetime | None = None,
) -> list[tuple[datetime, datetime, str]]:
    if not entries:
        return []

    parsed: list[tuple[datetime, int, str]] = []
    for entry in entries:
        ts = _parse_event_timestamp(entry.get("TimeCreated"))
        if ts is None:
            continue
        try:
            event_id = int(entry.get("Id", 0))
        except (TypeError, ValueError):
            continue
        msg = str(entry.get("Message") or "")
        ssid_match = _EVENT_SSID_RE.search(msg)
        ssid = ssid_match.group(1).strip() if ssid_match else ""
        if not matches_target_wifi(ssid, targets, match_mode=match_mode):
            continue
        parsed.append((ts, event_id, ssid))

    parsed.sort(key=lambda item: item[0])

    end_of_day = datetime.combine(target_date, time(23, 59, 59))
    cap_end = min(now, end_of_day) if (now is not None and target_date == now.date()) else end_of_day

    intervals: list[tuple[datetime, datetime, str]] = []
    active_start: datetime | None = None
    active_ssid: str = ""

    for ts, event_id, ssid in parsed:
        if event_id == 8001:  # Connected
            if active_start is None:
                active_start = ts
                active_ssid = ssid
        elif event_id == 8003:  # Disconnected
            if active_start is not None:
                if ts > active_start:
                    intervals.append((active_start, min(ts, end_of_day), active_ssid))
                active_start = None
                active_ssid = ""

    if active_start is not None and cap_end > active_start:
        intervals.append((active_start, cap_end, active_ssid))

    return intervals


def read_wlan_eventlog_intervals(
    target_date: date,
    targets: list[str],
    match_mode: str = "substring",
) -> list[tuple[datetime, datetime, str]]:
    start_iso = datetime.combine(target_date, time.min).isoformat()
    end_iso = datetime.combine(target_date + timedelta(days=1), time.min).isoformat()

    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$start = [datetime]::Parse('{start_iso}'); "
        f"$end = [datetime]::Parse('{end_iso}'); "
        "try { "
        "$events = Get-WinEvent -FilterHashtable @{"
        "LogName='Microsoft-Windows-WLAN-AutoConfig/Operational'; "
        "Id=8001,8003; StartTime=$start; EndTime=$end} -ErrorAction Stop; "
        "$events | Select-Object @{Name='TimeCreated';Expression={$_.TimeCreated.ToString('o')}}, Id, Message "
        "| ConvertTo-Json -Depth 2 -Compress "
        "} catch { "
        "if ($_.Exception.Message -match 'No events were found|nebyly nalezeny žádné události') { Write-Output '[]' } "
        "else { Write-Output '[]' } "
        "}"
    )

    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw_text = _decode_command_output(result.stdout or b"").strip()
    if not raw_text:
        return []

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return []

    if isinstance(payload, dict):
        entries = [payload]
    elif isinstance(payload, list):
        entries = [item for item in payload if isinstance(item, dict)]
    else:
        return []

    return parse_wlan_eventlog_entries(
        entries=entries,
        target_date=target_date,
        targets=targets,
        match_mode=match_mode,
        now=datetime.now(),
    )
