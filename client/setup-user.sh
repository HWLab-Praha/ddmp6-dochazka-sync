#!/usr/bin/env bash
set -euo pipefail

SKIP_WIFI=0
NO_LOGIN=0
CONFIG_FILE=""

for arg in "$@"; do
  case "$arg" in
    --skip-wifi) SKIP_WIFI=1 ;;
    --no-login) NO_LOGIN=1 ;;
    -h|--help)
      echo "Použití: $0 <cesta-k-enroll.json> [--skip-wifi] [--no-login]"
      exit 0
      ;;
    *)
      if [ -z "$CONFIG_FILE" ]; then
        CONFIG_FILE="$arg"
      else
        echo "Neznámý argument: $arg" >&2
        exit 2
      fi
      ;;
  esac
done

if [ -z "$CONFIG_FILE" ] || [ ! -f "$CONFIG_FILE" ]; then
  echo "Chybí platný konfigurační soubor. Použití: $0 <enroll.json>" >&2
  exit 1
fi

read_json_field() {
  python3 -c '
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
val = data.get(sys.argv[2], "")
print("" if val is None else val)
' "$CONFIG_FILE" "$1"
}

WIFI_SSID="$(read_json_field local_wifi_name)"
WIFI_PASS="$(read_json_field local_wifi_password)"
PORTAL_URL="$(read_json_field portal_url)"
PORTAL_URL="${PORTAL_URL%/}"
ENROLL_CODE="$(read_json_field enroll_code)"

connect_wifi() {
  [ -n "$WIFI_SSID" ] || return 0
  if command -v nmcli >/dev/null 2>&1; then
    local current
    current="$(nmcli -t -f ACTIVE,SSID dev wifi 2>/dev/null | awk -F: '$1=="yes"{print $2; exit}' || true)"
    if [ "$current" = "$WIFI_SSID" ]; then
      echo "[Wi-Fi] Už jsi připojen k síti '$WIFI_SSID'."
      return 0
    fi
    echo "[Wi-Fi] Připojuji k síti '$WIFI_SSID'..."
    if [ -n "$WIFI_PASS" ]; then
      nmcli dev wifi connect "$WIFI_SSID" password "$WIFI_PASS" >/dev/null
    else
      nmcli con up "$WIFI_SSID" >/dev/null 2>&1 || nmcli dev wifi connect "$WIFI_SSID" >/dev/null
    fi
    echo "[Wi-Fi] Připojeno k síti '$WIFI_SSID'."
  elif command -v networksetup >/dev/null 2>&1; then
    local wifi_dev current
    wifi_dev="$(networksetup -listallhardwareports | awk '/Hardware Port: Wi-Fi|AirPort/{getline; print $2; exit}')"
    [ -n "$wifi_dev" ] || wifi_dev="en0"
    current="$(networksetup -getairportnetwork "$wifi_dev" 2>/dev/null | sed 's/^Current Wi-Fi Network: //' || true)"
    if [ "$current" = "$WIFI_SSID" ]; then
      echo "[Wi-Fi] Už jsi připojen k síti '$WIFI_SSID'."
      return 0
    fi
    echo "[Wi-Fi] Připojuji k síti '$WIFI_SSID'..."
    if [ -n "$WIFI_PASS" ]; then
      networksetup -setairportnetwork "$wifi_dev" "$WIFI_SSID" "$WIFI_PASS" >/dev/null
    else
      networksetup -setairportnetwork "$wifi_dev" "$WIFI_SSID" >/dev/null
    fi
    echo "[Wi-Fi] Připojeno k síti '$WIFI_SSID'."
  else
    echo "[Wi-Fi] Nenalezen nmcli ani networksetup — připojuji se ručně k '$WIFI_SSID'." >&2
  fi
}

if [ "$SKIP_WIFI" -eq 0 ] && [ -n "$WIFI_SSID" ]; then
  connect_wifi
fi

if [ -n "$PORTAL_URL" ]; then
  echo "[Enroll] Registruji uživatele na $PORTAL_URL/api/enroll/import..."
  START_LOGIN="true"
  [ "$NO_LOGIN" -eq 1 ] && START_LOGIN="false"

  RESP="$(python3 - "$CONFIG_FILE" "$START_LOGIN" <<'PY' | curl -fsS -X POST -H "Content-Type: application/json" --data-binary @- "$PORTAL_URL/api/enroll/import"
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
data["start_login"] = (sys.argv[2] == "true")
print(json.dumps(data, ensure_ascii=False))
PY
)"
  python3 - "$RESP" "$PORTAL_URL" "$ENROLL_CODE" <<'PY'
import json, sys, time, urllib.request
resp = json.loads(sys.argv[1])
portal_url = sys.argv[2]
enroll_code = sys.argv[3]
enrolled = resp.get("enrolled") or []
print("[Enroll] Hotovo:", ", ".join(enrolled))
df = resp.get("device_flow") or {}
if df.get("status") == "pending" and enrolled:
    print("\n=== Připojení Microsoft 365 (Outlook kalendář + Excel) ===")
    print("1. Otevři:", df.get("verification_uri"))
    print("2. Zadej kód:", df.get("user_code"))
    print("Čekám na dokončení přihlášení...")
    uid = enrolled[0]
    headers = {"Authorization": f"Bearer {enroll_code}"} if enroll_code else {}
    deadline = time.time() + 600
    while time.time() < deadline:
        time.sleep(3)
        try:
            req = urllib.request.Request(f"{portal_url}/api/enroll/{uid}/status", headers=headers)
            with urllib.request.urlopen(req, timeout=15) as r:
                st = json.loads(r.read().decode("utf-8"))
            if st.get("ms_connected") or st.get("flow_status") == "completed":
                print("[M365] Úspěšně připojeno!")
                break
            if st.get("flow_status") == "error":
                print("[M365] Chyba:", st.get("error"), file=sys.stderr)
                break
        except Exception:
            pass
elif df.get("status") == "error":
    print("[M365] Chyba spuštění přihlášení:", df.get("error"), file=sys.stderr)
PY
fi
