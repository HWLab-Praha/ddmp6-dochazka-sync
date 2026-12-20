from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests

from .config import HomeAssistantConfig
from .wifi import matches_target_wifi

_NON_CONNECTED_STATES = frozenset(
    {
        "",
        "none",
        "null",
        "unknown",
        "unavailable",
        "<not connected>",
        "not connected",
        "<unknown ssid>",
    }
)
DEFAULT_TRACKER_ACTIVE_STATES = ["home", "on", "true", "connected"]


class HomeAssistantError(RuntimeError):
    """Raised when querying Home Assistant REST API fails or is misconfigured."""


def parse_ha_timestamp(raw: Any, tz: ZoneInfo) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(tz).replace(tzinfo=None)


def _is_matching_ha_state(state: str, targets: list[str], match_mode: str) -> bool:
    cleaned = state.strip()
    if cleaned.lower() in _NON_CONNECTED_STATES:
        return False
    return matches_target_wifi(cleaned, targets, match_mode=match_mode)


def extract_matching_intervals_from_history(
    history_states: list[dict[str, Any]],
    target_date: date,
    targets: list[str],
    match_mode: str,
    tz: ZoneInfo,
    max_dropout_minutes: int = 2,
    now_local: datetime | None = None,
) -> list[tuple[datetime, datetime, str]]:
    if not history_states:
        return []

    day_start = datetime.combine(target_date, time.min)
    day_end = datetime.combine(target_date, time(23, 59, 59))
    cap_end = day_end
    if now_local is not None and target_date == now_local.date():
        cap_end = min(now_local.replace(tzinfo=None), day_end)

    events: list[tuple[datetime, str]] = []
    for item in history_states:
        if not isinstance(item, dict):
            continue
        ts = parse_ha_timestamp(item.get("last_changed") or item.get("last_updated"), tz)
        if ts is None:
            continue
        state = str(item.get("state") or "")
        events.append((ts, state))

    if not events:
        return []

    events.sort(key=lambda pair: pair[0])

    raw_intervals: list[tuple[datetime, datetime, str]] = []
    active_start: datetime | None = None
    active_ssid: str = ""

    for ts, state in events:
        effective_ts = max(ts, day_start)
        if effective_ts > cap_end:
            break

        if _is_matching_ha_state(state, targets, match_mode):
            if active_start is None:
                active_start = effective_ts
                active_ssid = state.strip()
        else:
            if active_start is not None:
                if effective_ts > active_start:
                    raw_intervals.append((active_start, effective_ts, active_ssid))
                active_start = None
                active_ssid = ""

    if active_start is not None and cap_end > active_start:
        raw_intervals.append((active_start, cap_end, active_ssid))

    if not raw_intervals:
        return []

    # Merge adjacent matching intervals separated by short dropouts (e.g. AP roaming / phone sleep)
    dropout_delta = timedelta(minutes=max(0, int(max_dropout_minutes)))
    merged: list[tuple[datetime, datetime, str]] = [raw_intervals[0]]
    for start, end, ssid in raw_intervals[1:]:
        prev_start, prev_end, prev_ssid = merged[-1]
        if start - prev_end <= dropout_delta:
            merged[-1] = (prev_start, max(prev_end, end), prev_ssid or ssid)
        else:
            merged.append((start, end, ssid))

    return merged


class HomeAssistantClient:
    def __init__(
        self,
        cfg: HomeAssistantConfig,
        session: requests.Session | None = None,
        timeout: int = 30,
    ) -> None:
        self.cfg = cfg
        self.timeout = timeout
        self.session = session or requests.Session()

    def _validate_base(self) -> None:
        if not self.cfg.url:
            raise HomeAssistantError(
                "Chybí adresa Home Assistantu (HA_URL nebo home_assistant.url v config.json)."
            )
        if not self.cfg.token:
            raise HomeAssistantError(
                "Chybí Long-Lived Access Token pro Home Assistant (HA_TOKEN nebo home_assistant.token v config.json)."
            )

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self._validate_base()
        url = f"{self.cfg.url.rstrip('/')}{path}"
        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
        }
        try:
            response = self.session.get(
                url,
                params=params,
                headers=headers,
                verify=self.cfg.verify_ssl,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise HomeAssistantError(f"Nelze se připojit k Home Assistantu ({url}): {exc}") from exc

        if response.status_code == 401:
            raise HomeAssistantError(
                "Home Assistant odmítl token (401 Unauthorized). Zkontrolujte HA_TOKEN (Long-Lived Access Token)."
            )
        if response.status_code == 404:
            raise HomeAssistantError(
                f"Home Assistant vrátil 404 pro {url}. Zkontrolujte entity_id a zda je zapnutý 'recorder'/'history'."
            )
        if not response.ok:
            detail = response.text[:400] if response.text else response.reason
            raise HomeAssistantError(f"Home Assistant API chyba ({response.status_code}): {detail}")

        return response.json()

    def get_entity_state(self, entity_id: str) -> dict[str, Any]:
        data = self._get(f"/api/states/{entity_id}")
        return data if isinstance(data, dict) else {}

    def discover_wifi_entities(self) -> list[dict[str, str]]:
        states = self._get("/api/states")
        if not isinstance(states, list):
            return []

        results: list[tuple[int, dict[str, str]]] = []
        for item in states:
            if not isinstance(item, dict):
                continue
            entity_id = str(item.get("entity_id", ""))
            lower_id = entity_id.lower()
            attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
            friendly = str(attrs.get("friendly_name", ""))
            state = str(item.get("state", ""))

            priority: int | None = None
            if lower_id.startswith("sensor.") and "wifi_connection" in lower_id:
                priority = 0
            elif lower_id.startswith("sensor.") and ("wifi" in lower_id or "ssid" in lower_id):
                priority = 1
            elif lower_id.startswith("person.") or lower_id.startswith("device_tracker."):
                priority = 2

            if priority is not None:
                results.append(
                    (
                        priority,
                        {
                            "entity_id": entity_id,
                            "state": state,
                            "friendly_name": friendly,
                        },
                    )
                )

        results.sort(key=lambda pair: (pair[0], pair[1]["entity_id"]))
        return [entry for _, entry in results]

    def discover_presence_entities(self) -> list[dict[str, str]]:
        """Discover Wi-Fi, person, device_tracker, binary_sensor, and input_boolean entities."""
        states = self._get("/api/states")
        if not isinstance(states, list):
            return []

        results: list[tuple[int, dict[str, str]]] = []
        for item in states:
            if not isinstance(item, dict):
                continue
            entity_id = str(item.get("entity_id", ""))
            lower_id = entity_id.lower()
            attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
            friendly = str(attrs.get("friendly_name", ""))
            state = str(item.get("state", ""))

            priority: int | None = None
            if lower_id.startswith("sensor.") and "wifi_connection" in lower_id:
                priority = 0
            elif lower_id.startswith("sensor.") and ("wifi" in lower_id or "ssid" in lower_id):
                priority = 1
            elif lower_id.startswith("person."):
                priority = 2
            elif lower_id.startswith("device_tracker."):
                priority = 3
            elif lower_id.startswith("binary_sensor.") and any(
                k in lower_id for k in ("presence", "occupancy", "door", "nfc", "ble", "work", "office")
            ):
                priority = 4
            elif lower_id.startswith("input_boolean."):
                priority = 5

            if priority is not None:
                results.append(
                    (
                        priority,
                        {
                            "entity_id": entity_id,
                            "state": state,
                            "friendly_name": friendly,
                        },
                    )
                )

        results.sort(key=lambda pair: (pair[0], pair[1]["entity_id"]))
        return [entry for _, entry in results]

    def get_matching_intervals(
        self,
        target_date: date,
        targets: list[str],
        match_mode: str = "substring",
        timezone_name: str = "Europe/Prague",
        now_local: datetime | None = None,
        mode: str = "wifi",
    ) -> list[tuple[datetime, datetime, str]]:
        if not self.cfg.entity_id:
            raise HomeAssistantError(
                "Chybí HA_ENTITY_ID (home_assistant.entity_id v config.json). "
                "Spusťte 'ha-discover' pro vyhledání senzoru přítomnosti."
            )

        effective_mode = "exact" if mode == "tracker" else match_mode
        effective_targets = (
            [t.strip() for t in targets if t.strip()] or list(DEFAULT_TRACKER_ACTIVE_STATES)
            if mode == "tracker"
            else targets
        )

        tz = ZoneInfo(timezone_name)
        if now_local is None:
            now_local = datetime.now(tz).replace(tzinfo=None)
        elif now_local.tzinfo is not None:
            now_local = now_local.astimezone(tz).replace(tzinfo=None)

        start_dt = datetime.combine(target_date, time.min, tzinfo=tz)
        end_dt = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=tz)

        start_iso = start_dt.isoformat()
        end_iso = end_dt.isoformat()

        payload = self._get(
            f"/api/history/period/{start_iso}",
            params={
                "filter_entity_id": self.cfg.entity_id,
                "end_time": end_iso,
                "minimal_response": "1",
            },
        )

        history_list: list[dict[str, Any]] = []
        if isinstance(payload, list) and payload and isinstance(payload[0], list):
            history_list = [item for item in payload[0] if isinstance(item, dict)]

        if history_list:
            return extract_matching_intervals_from_history(
                history_states=history_list,
                target_date=target_date,
                targets=effective_targets,
                match_mode=effective_mode,
                tz=tz,
                max_dropout_minutes=self.cfg.max_dropout_minutes,
                now_local=now_local,
            )

        # Fallback for today if no state changes were recorded since before midnight
        if target_date == now_local.date():
            live = self.get_entity_state(self.cfg.entity_id)
            live_state = str(live.get("state") or "")
            if _is_matching_ha_state(live_state, effective_targets, effective_mode):
                day_start = datetime.combine(target_date, time.min)
                day_end = datetime.combine(target_date, time(23, 59, 59))
                cap_end = min(now_local, day_end)
                if cap_end > day_start:
                    return [(day_start, cap_end, live_state.strip())]

        return []
