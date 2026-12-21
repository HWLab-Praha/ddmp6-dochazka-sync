#!/usr/bin/env bash
set -euo pipefail

# Synchronizuje uživatele z data/auth_users.json (BookStack) do wg-easy WireGuard
# a bezpečně uloží osobní .conf profily do data/wireguard_profiles.json (chmod 600).
# Nikdy nevypisuje privátní klíče, preshared klíče ani obsah .conf na stdout.

WG_CONTAINER="${WG_CONTAINER:-wg-easy}"
DOCHAZKA_CONTAINER="${DOCHAZKA_CONTAINER:-dochazka-sync}"
AUTH_USERS_FILE="${AUTH_USERS_FILE:-./data/auth_users.json}"
ACCOUNT_META_FILE="${ACCOUNT_META_FILE:-./data/account_meta.json}"
OUT_FILE="${OUT_FILE:-./data/wireguard_profiles.json}"
SKIP_EMAILS="${SKIP_EMAILS:-admin@admin.com}"
TUNNEL_NAME="${TUNNEL_NAME:-work-vpn}"
HPP_ONLY="${HPP_ONLY:-1}"
PRUNE_DPP="${PRUNE_DPP:-1}"

if [ ! -f "$AUTH_USERS_FILE" ]; then
  echo "CHYBA: Nenalezen soubor účtů: $AUTH_USERS_FILE" >&2
  exit 1
fi

SPLIT_JSON=""
if [ "$HPP_ONLY" = "1" ] && docker ps --format '{{.Names}}' | grep -Fxq "$DOCHAZKA_CONTAINER"; then
  SPLIT_JSON="$(docker exec -i -w /app/src "$DOCHAZKA_CONTAINER" python - <<'PY' 2>/dev/null || true
import json
from pathlib import Path
from dochazka.accounts import AccountMetaStore, build_accounts_matrix
from dochazka.config import load_config
from dochazka.users import UserRegistry
from dochazka.web_auth import WebAuthStore
from dochazka.wireguard import WireGuardStore

cfg = load_config(Path("/app/config.json"))
auth = WebAuthStore(cfg.team.auth_users_path or Path("/app/data/auth_users.json"))
wg = WireGuardStore(cfg.team.wireguard_profiles_path or Path("/app/data/wireguard_profiles.json"))
meta = AccountMetaStore(cfg.team.account_meta_path or Path("/app/data/account_meta.json"))
reg = UserRegistry(cfg.team.users_dir)
plan_p = cfg.team.shared_plan_path or Path("/app/data/shared_ideal_week.xlsx")

m = build_accounts_matrix(auth, wg, reg, cfg, shared_plan_path=plan_p, account_meta_store=meta)
hpp = [{"email": r["email"], "name": r["name"]} for r in m["rows"] if r.get("employment_type") != "dpp"]
dpp = [{"email": r["email"], "name": r["name"]} for r in m["rows"] if r.get("employment_type") == "dpp"]
print(json.dumps({"hpp": hpp, "dpp": dpp}, ensure_ascii=False))
PY
)"
fi

if [ -z "$SPLIT_JSON" ]; then
  SPLIT_JSON="$(python3 - "$AUTH_USERS_FILE" "$ACCOUNT_META_FILE" "$SKIP_EMAILS" "$HPP_ONLY" <<'PY'
import json, pathlib, sys
auth_path, meta_path, skip_raw, hpp_only = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "1"
skip = {s.strip().lower() for s in skip_raw.split(",") if s.strip()}
overrides = {}
mp = pathlib.Path(meta_path)
if mp.is_file():
    try:
        md = json.loads(mp.read_text(encoding="utf-8"))
        if isinstance(md, dict) and isinstance(md.get("employment_types"), dict):
            overrides = {str(k).strip().lower(): str(v).strip().lower() for k, v in md["employment_types"].items()}
    except Exception:
        overrides = {}
data = json.load(open(auth_path, encoding="utf-8"))
accounts = data.get("accounts") if isinstance(data, dict) else data
hpp, dpp = [], []
for acc in (accounts or []):
    if not isinstance(acc, dict):
        continue
    email = str(acc.get("email") or "").strip().lower()
    name = str(acc.get("name") or "").strip()
    if not email or email in skip:
        continue
    if not name:
        name = email.split("@", 1)[0]
    if hpp_only and overrides.get(email) == "dpp":
        dpp.append({"email": email, "name": name})
    else:
        hpp.append({"email": email, "name": name})
print(json.dumps({"hpp": hpp, "dpp": dpp}, ensure_ascii=False))
PY
)"
fi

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
  const split = JSON.parse(process.env.SPLIT_JSON || '{"hpp":[],"dpp":[]}');
  const users = Array.isArray(split.hpp) ? split.hpp : [];
  const dppUsers = Array.isArray(split.dpp) ? split.dpp : [];
  const pruneDpp = process.env.PRUNE_DPP === '1';
  const tunnelName = process.env.TUNNEL_NAME || 'work-vpn';
  let cfg = await WireGuard.getConfig();
  let created = 0;
  let matched = 0;
  let deleted = 0;
  const hppClientIds = new Set();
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

    hppClientIds.add(String(client.id));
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

  if (pruneDpp && dppUsers.length > 0) {
    const dppKeys = new Set();
    for (const u of dppUsers) {
      const k1 = norm(u.name);
      const k2 = norm((u.email || '').split('@')[0]);
      if (k1) dppKeys.add(k1);
      if (k2) dppKeys.add(k2);
    }
    cfg = await WireGuard.getConfig();
    for (const c of Object.values(cfg.clients || {})) {
      if (hppClientIds.has(String(c.id))) continue;
      if (dppKeys.has(norm(c.name))) {
        await WireGuard.deleteClient({ clientId: c.id });
        deleted += 1;
      }
    }
  }

  fs.writeFileSync(1, '\n__WG_JSON_BEGIN__\n' + JSON.stringify({ profiles }) + '\n__WG_JSON_END__\n');
  process.stderr.write(`SYNC_SUMMARY matched=${matched} created=${created} deleted=${deleted} total=${profiles.length}\n`);
})().catch((err) => {
  process.stderr.write(`WG_SYNC_ERROR: ${err && err.message ? err.message : String(err)}\n`);
  process.exit(1);
});
JS

docker exec -i -e "SPLIT_JSON=$SPLIT_JSON" -e "PRUNE_DPP=$PRUNE_DPP" -e "TUNNEL_NAME=$TUNNEL_NAME" "$WG_CONTAINER" node < "$TMP_JS" > "$TMP_OUT" 2> "$TMP_ERR" || {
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

if echo "$SUMMARY" | grep -qE '(created|deleted)=[1-9]'; then
  echo "Restartuji kontejner $WG_CONTAINER, aby načetl změny WireGuard klientů..."
  docker restart "$WG_CONTAINER" >/dev/null
  sleep 2
fi
