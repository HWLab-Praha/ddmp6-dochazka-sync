#!/usr/bin/env bash
set -euo pipefail

# Exportuje pouze necitlivý runtime stav WireGuard peerů (allowed IP, handshake, rx/tx)
# z `wg show <iface> dump` do JSON souboru pro Infranet (data/wireguard_status.json).
# Nikdy nečte, neukládá ani nevypisuje privátní klíče, preshared klíče, veřejné klíče ani endpointy.

WG_CONTAINER="${WG_CONTAINER:-wg-easy}"
WG_INTERFACE="${WG_INTERFACE:-wg0}"
OUT_FILE="${OUT_FILE:-./data/wireguard_status.json}"
ACTIVE_WINDOW_SECONDS="${ACTIVE_WINDOW_SECONDS:-180}"

OUT_DIR="$(dirname "$OUT_FILE")"
mkdir -p "$OUT_DIR"

if ! DUMP_OUT="$(docker exec "$WG_CONTAINER" wg show "$WG_INTERFACE" dump 2>&1)"; then
  echo "CHYBA: Nepodařilo se přečíst stav WireGuard ($WG_CONTAINER / $WG_INTERFACE): $DUMP_OUT" >&2
  exit 1
fi

TMP_OUT="$(mktemp "${OUT_FILE}.tmp.XXXXXX")"
trap 'rm -f "$TMP_OUT"' EXIT

DUMP_OUT="$DUMP_OUT" python3 - "$OUT_FILE" "$TMP_OUT" "$ACTIVE_WINDOW_SECONDS" <<'PY'
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

out_path = Path(sys.argv[1])
tmp_path = Path(sys.argv[2])
try:
    active_window = int(sys.argv[3])
except ValueError:
    active_window = 180
if active_window <= 0:
    active_window = 180

now_ts = int(time.time())
now_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).replace(microsecond=0).isoformat()

# Load previous status so has_connected / latest_handshake survive container restarts
prev_peers: dict[str, dict] = {}
if out_path.is_file():
    try:
        prev_data = json.loads(out_path.read_text(encoding="utf-8"))
        if isinstance(prev_data, dict) and isinstance(prev_data.get("peers"), dict):
            prev_peers = prev_data["peers"]
    except (OSError, json.JSONDecodeError):
        prev_peers = {}

def norm_ip(token: str) -> str:
    return token.strip().split("/", 1)[0].strip()

def to_int(raw: str) -> int:
    try:
        return max(0, int(raw.strip()))
    except ValueError:
        return 0

def iso_from_ts(ts: int) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat()

merged_peers: dict[str, dict] = {}

# Copy previous peers monotonically first
for raw_ip, info in prev_peers.items():
    if not isinstance(info, dict):
        continue
    ip = norm_ip(str(raw_ip))
    if not ip:
        continue
    prev_hs = to_int(str(info.get("latest_handshake", 0)))
    prev_rx = to_int(str(info.get("transfer_rx", 0)))
    prev_tx = to_int(str(info.get("transfer_tx", 0)))
    prev_conn = bool(info.get("has_connected") or prev_hs > 0 or prev_rx > 0 or prev_tx > 0)
    merged_peers[ip] = {
        "latest_handshake": prev_hs,
        "transfer_rx": prev_rx,
        "transfer_tx": prev_tx,
        "has_connected": prev_conn,
        "connected_now": False,
        "last_seen_at": str(info.get("last_seen_at") or iso_from_ts(prev_hs)),
    }

dump_text = os.environ.get("DUMP_OUT", "")
lines = [ln for ln in dump_text.splitlines() if ln.strip()]

# Skip interface header line (4 columns) and parse peer rows (8 columns):
# 0:public_key 1:preshared_key 2:endpoint 3:allowed_ips 4:latest_handshake 5:rx 6:tx 7:keepalive
# Only indices 3, 4, 5, 6 are read.
for line in lines[1:]:
    cols = line.split("\t")
    if len(cols) < 7:
        continue
    allowed_raw = cols[3].strip()
    cur_hs = to_int(cols[4])
    cur_rx = to_int(cols[5])
    cur_tx = to_int(cols[6])

    ips = [norm_ip(part) for part in allowed_raw.split(",") if norm_ip(part) and norm_ip(part) != "(none)"]
    for ip in ips:
        # Focus on IPv4 tunnel addresses (skip IPv6 if present unless sole address)
        if ":" in ip and len(ips) > 1:
            continue
        prev = merged_peers.get(ip, {})
        prev_hs = to_int(str(prev.get("latest_handshake", 0)))
        prev_rx = to_int(str(prev.get("transfer_rx", 0)))
        prev_tx = to_int(str(prev.get("transfer_tx", 0)))
        prev_conn = bool(prev.get("has_connected", False))

        latest_hs = max(cur_hs, prev_hs)
        has_connected = bool(prev_conn or cur_hs > 0 or cur_rx > 0 or cur_tx > 0)
        connected_now = bool(cur_hs > 0 and (now_ts - cur_hs) <= active_window)
        merged_peers[ip] = {
            "latest_handshake": latest_hs,
            "transfer_rx": max(cur_rx, prev_rx),
            "transfer_tx": max(cur_tx, prev_tx),
            "has_connected": has_connected,
            "connected_now": connected_now,
            "last_seen_at": iso_from_ts(latest_hs),
        }

payload = {
    "updated_at": now_iso,
    "active_window_seconds": active_window,
    "peers": dict(sorted(merged_peers.items())),
}
tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

chmod 644 "$TMP_OUT"
mv -f "$TMP_OUT" "$OUT_FILE"
