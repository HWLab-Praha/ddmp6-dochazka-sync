#!/usr/bin/env bash
set -euo pipefail

SKIP_WIFI=0
SKIP_VPN=0
NO_LOGIN=0
CONFIG_FILE=""

for arg in "$@"; do
  case "$arg" in
    --skip-wifi) SKIP_WIFI=1 ;;
    --skip-vpn) SKIP_VPN=1 ;;
    --no-login) NO_LOGIN=1 ;;
    -h|--help)
      echo "Použití: $0 <cesta-k-enroll.json> [--skip-wifi] [--skip-vpn] [--no-login]"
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
VPN_CONF="$(read_json_field vpn_client_conf)"
VPN_TUNNEL="$(read_json_field vpn_tunnel_name)"
[ -n "$VPN_TUNNEL" ] || VPN_TUNNEL="work-vpn"
VPN_AUTO="$(read_json_field vpn_auto_switch)"
PORTAL_URL="$(read_json_field portal_url)"
PORTAL_URL="${PORTAL_URL%/}"
ENROLL_CODE="$(read_json_field enroll_code)"

setup_vpn() {
  [ -n "$VPN_CONF" ] || return 0
  local safe_tunnel
  safe_tunnel="$(printf '%s' "$VPN_TUNNEL" | tr -cd 'A-Za-z0-9_-' | cut -c1-32)"
  [ -n "$safe_tunnel" ] || safe_tunnel="work-vpn"

  local cfg_dir="$HOME/.config/dochazka-sync"
  local conf_path="$cfg_dir/${safe_tunnel}.conf"
  mkdir -p "$cfg_dir"
  chmod 700 "$cfg_dir"
  umask 077
  printf '%s\n' "$VPN_CONF" > "$conf_path"
  chmod 600 "$conf_path"
  echo "[VPN] Osobní WireGuard profil uložen do $conf_path (chmod 600)."

  if command -v nmcli >/dev/null 2>&1; then
    if nmcli -t -f NAME con show 2>/dev/null | grep -Fxq "$safe_tunnel"; then
      nmcli con delete "$safe_tunnel" >/dev/null 2>&1 || true
    fi
    nmcli connection import type wireguard file "$conf_path" >/dev/null
    nmcli connection modify "$safe_tunnel" connection.autoconnect no >/dev/null
    echo "[VPN] Profil '$safe_tunnel' naimportován do NetworkManageru."

    if [ "$VPN_AUTO" = "True" ] || [ "$VPN_AUTO" = "true" ]; then
      if [ -n "$WIFI_SSID" ]; then
        local disp_file="/etc/NetworkManager/dispatcher.d/99-dochazka-vpn-auto"
        local disp_tmp
        disp_tmp="$(mktemp)"
        cat > "$disp_tmp" <<DISPEOF
#!/usr/bin/env bash
# Auto-toggle WireGuard VPN: OFF on work Wi-Fi, ON on other networks
WORK_SSID=$(printf '%q' "$WIFI_SSID")
VPN_CONN=$(printf '%q' "$safe_tunnel")
EVENT="\${2:-}"
case "\$EVENT" in
  up|down|connectivity-change) ;;
  *) exit 0 ;;
esac
CUR_SSID="\$(nmcli -t -f ACTIVE,SSID dev wifi 2>/dev/null | awk -F: '\$1=="yes"{print \$2; exit}' || true)"
if [ "\$CUR_SSID" = "\$WORK_SSID" ]; then
  nmcli con down "\$VPN_CONN" >/dev/null 2>&1 || true
else
  HAS_NET="\$(nmcli -t -f TYPE,STATE dev 2>/dev/null | grep -E '^(wifi|ethernet):connected\$' || true)"
  if [ -n "\$HAS_NET" ]; then
    nmcli con up "\$VPN_CONN" >/dev/null 2>&1 || true
  fi
fi
DISPEOF
        if [ "$(id -u)" -eq 0 ]; then
          install -m 755 "$disp_tmp" "$disp_file"
          "$disp_file" lo connectivity-change || true
          echo "[VPN] Auto-přepínání VPN nainstalováno ($disp_file)."
        elif command -v sudo >/dev/null 2>&1; then
          sudo install -m 755 "$disp_tmp" "$disp_file"
          sudo "$disp_file" lo connectivity-change || true
          echo "[VPN] Auto-přepínání VPN nainstalováno ($disp_file)."
        else
          echo "[VPN] Pro zapnutí auto-přepínání spusť jako root: install -m 755 $disp_tmp $disp_file" >&2
        fi
        rm -f "$disp_tmp"
      fi
    fi
  elif [ "$(uname -s)" = "Darwin" ]; then
    echo "[VPN] macOS: naimportuj $conf_path do aplikace WireGuard a zapni 'On-Demand' (Wi-Fi except '$WIFI_SSID')."
  fi
}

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

if [ "$SKIP_VPN" -eq 0 ] && [ -n "$VPN_CONF" ]; then
  setup_vpn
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
