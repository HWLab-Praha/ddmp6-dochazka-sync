#!/usr/bin/env bash
set -euo pipefail

# Synchronizuje uživatele z data/auth_users.json (BookStack) do wg-easy WireGuard
# a bezpečně uloží osobní .conf profily do data/wireguard_profiles.json (chmod 600).
# Nikdy nevypisuje privátní klíče, preshared klíče ani obsah .conf na stdout.

WG_CONTAINER="${WG_CONTAINER:-wg-easy}"
AUTH_USERS_FILE="${AUTH_USERS_FILE:-./data/auth_users.json}"
OUT_FILE="${OUT_FILE:-./data/wireguard_profiles.json}"
SKIP_EMAILS="${SKIP_EMAILS:-admin@admin.com}"
TUNNEL_NAME="${TUNNEL_NAME:-work-vpn}"

if [ ! -f "$AUTH_USERS_FILE" ]; then
  echo "CHYBA: Nenalezen soubor účtů: $AUTH_USERS_FILE" >&2
  exit 1
fi

USERS_JSON="$(python3 - "$AUTH_USERS_FILE" "$SKIP_EMAILS" <<'PY'
import json, sys
auth_path, skip_raw = sys.argv[1], sys.argv[2]
skip = {s.strip().lower() for s in skip_raw.split(",") if s.strip()}
data = json.load(open(auth_path, encoding="utf-8"))
accounts = data.get("accounts") if isinstance(data, dict) else data
out = []
for acc in (accounts or []):
    if not isinstance(acc, dict):
        continue
    email = str(acc.get("email") or "").strip().lower()
    name = str(acc.get("name") or "").strip()
    if not email or email in skip:
        continue
    if not name:
        name = email.split("@", 1)[0]
    out.append({"email": email, "name": name})
print(json.dumps(out, ensure_ascii=False))
PY
)"

TMP_OUT="$(mktemp "${OUT_FILE}.tmp.XXXXXX")"
TMP_ERR="$(mktemp "${OUT_FILE}.err.XXXXXX")"
trap 'rm -f "$TMP_OUT" "$TMP_ERR"' EXIT
chmod 600 "$TMP_OUT" "$TMP_ERR"

# Extract JS script cleanly and write JSON directly to TMP_OUT (no command-sub buffering)
TMP_JS="$(mktemp /tmp/wg-sync-XXXXXX.js)"
trap 'rm -f "$TMP_OUT" "$TMP_ERR" "$TMP_JS"' EXIT
cat > "$TMP_JS" <<'JS'
const fs = require('fs');
const WireGuard = require('/app/services/WireGuard');

function norm(s) {
  return String(s || '')
    .trim()
    .toLowerCase()
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '');
}

(async () => {
  const users = JSON.parse(process.env.USERS_JSON || '[]');
  const tunnelName = process.env.TUNNEL_NAME || 'work-vpn';
  let cfg = await WireGuard.getConfig();
  let created = 0;
  let matched = 0;
  const profiles = [];

  for (const u of users) {
    const targetKey = norm(u.name);
    const localKey = norm((u.email || '').split('@')[0]);
    const clients = Object.values(cfg.clients || {});
    let client = clients.find((c) => norm(c.name) === targetKey)
      || clients.find((c) => norm(c.name) === localKey)
      || null;

    if (!client) {
      client = await WireGuard.createClient({ name: u.name });
      created += 1;
      cfg = await WireGuard.getConfig();
    } else {
      matched += 1;
    }

    const confText = (await WireGuard.getClientConfiguration({ clientId: client.id })).trim() + '\n';
    profiles.push({
      client_id: String(client.id),
      name: String(client.name),
      email: String(u.email).toLowerCase(),
      address: String(client.address || ''),
      enabled: Boolean(client.enabled !== false),
      tunnel_name: tunnelName,
      conf_text: confText,
    });
  }

  fs.writeFileSync(1, '\n__WG_JSON_BEGIN__\n' + JSON.stringify({ profiles }) + '\n__WG_JSON_END__\n');
  process.stderr.write(`SYNC_SUMMARY matched=${matched} created=${created} total=${profiles.length}\n`);
})().catch((err) => {
  process.stderr.write(`WG_SYNC_ERROR: ${err && err.message ? err.message : String(err)}\n`);
  process.exit(1);
});
JS

docker exec -i -e "USERS_JSON=$USERS_JSON" -e "TUNNEL_NAME=$TUNNEL_NAME" "$WG_CONTAINER" node < "$TMP_JS" > "$TMP_OUT" 2> "$TMP_ERR" || {
  echo "CHYBA synchronizace wg-easy:" >&2
  cat "$TMP_ERR" >&2
  exit 1
}

mkdir -p "$(dirname "$OUT_FILE")"
python3 - "$TMP_OUT" "$OUT_FILE" <<'PY'
import json, os, pathlib, sys
raw = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
begin = "__WG_JSON_BEGIN__"
end = "__WG_JSON_END__"
if begin not in raw or end not in raw:
    raise SystemExit("Chybí JSON oddělovače ve výstupu wg-easy.")
json_text = raw.split(begin, 1)[1].split(end, 1)[0].strip()
data = json.loads(json_text)
assert isinstance(data, dict) and isinstance(data.get("profiles"), list)
out_path = pathlib.Path(sys.argv[2])
tmp_path = out_path.with_suffix(out_path.suffix + ".atomic")
tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.chmod(tmp_path, 0o600)
os.replace(tmp_path, out_path)
os.chmod(out_path, 0o600)
PY

SUMMARY="$(cat "$TMP_ERR")"
echo "$SUMMARY" | grep -E '^SYNC_SUMMARY ' || echo "SYNC_SUMMARY ok"

if echo "$SUMMARY" | grep -qE 'created=[1-9]'; then
  echo "Restartuji kontejner $WG_CONTAINER, aby načetl nové WireGuard klienty..."
  docker restart "$WG_CONTAINER" >/dev/null
  sleep 2
fi
