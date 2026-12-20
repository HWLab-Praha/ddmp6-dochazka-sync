from __future__ import annotations

import signal
import threading
import time as time_mod
from collections.abc import Callable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .config import AppConfig


def parse_hhmm(raw: str) -> tuple[int, int]:
    parts = raw.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Neplatný čas HH:MM: {raw!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Neplatný čas HH:MM: {raw!r}")
    return hour, minute


def next_sync_datetime(now_local: datetime, sync_time_str: str) -> datetime:
    hour, minute = parse_hhmm(sync_time_str)
    candidate = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now_local:
        candidate = candidate + timedelta(days=1)
    return candidate


def _log(message: str, tz: ZoneInfo) -> None:
    ts = datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {message}", flush=True)


def run_daemon(
    cfg: AppConfig,
    sync_fn: Callable[[date], int],
    sync_time_override: str | None = None,
    once: bool = False,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
) -> int:
    tz = ZoneInfo(cfg.scheduler.timezone)
    sync_time_str = sync_time_override.strip() if sync_time_override else cfg.scheduler.sync_time
    parse_hhmm(sync_time_str)

    if once:
        target = datetime.now(tz).date()
        _log(f"Spouštím jednorázovou synchronizaci pro {target.isoformat()}...", tz)
        return sync_fn(target)

    event = stop_event or threading.Event()

    if install_signals:
        def _handle_stop(signum: int, _frame: object) -> None:
            event.set()
            _log(f"Přijat signál {signum}, ukončuji daemon...", tz)

        signal.signal(signal.SIGINT, _handle_stop)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_stop)

    _log(
        f"Daemon spuštěn (výchozí zdroj={cfg.source}, čas sync={sync_time_str}, zóna={cfg.scheduler.timezone}, "
        f"retry={cfg.scheduler.retry_minutes} min).",
        tz,
    )

    while not event.is_set():
        now_local = datetime.now(tz)
        next_run = next_sync_datetime(now_local, sync_time_str)
        _log(f"Další synchronizace naplánována na {next_run.strftime('%Y-%m-%d %H:%M:%S %Z')}.", tz)

        while not event.is_set():
            now_check = datetime.now(tz)
            remaining = (next_run - now_check).total_seconds()
            if remaining <= 0:
                break
            event.wait(timeout=min(remaining, 30.0))

        if event.is_set():
            break

        target_date = next_run.date()
        succeeded = False
        try:
            rc = sync_fn(target_date)
            succeeded = rc == 0
        except Exception as exc:  # noqa: BLE001
            _log(f"CHYBA při synchronizaci pro {target_date.isoformat()}: {exc}", tz)

        if not succeeded and not event.is_set():
            _log(
                f"Synchronizace selhala, zkusím ještě jednou za {cfg.scheduler.retry_minutes} min.",
                tz,
            )
            retry_deadline = datetime.now(tz) + timedelta(minutes=cfg.scheduler.retry_minutes)
            while not event.is_set():
                rem = (retry_deadline - datetime.now(tz)).total_seconds()
                if rem <= 0:
                    break
                event.wait(timeout=min(rem, 30.0))
            if not event.is_set():
                try:
                    sync_fn(target_date)
                except Exception as exc:  # noqa: BLE001
                    _log(f"CHYBA i při opakovaném pokusu pro {target_date.isoformat()}: {exc}", tz)

    _log("Daemon ukončen.", tz)
    return 0
