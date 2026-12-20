# Serverová část: Nasazení a správa (`server/`)

Tato složka obsahuje celý backend, Docker image, konfigurační šablony a compose soubory.

## Struktura `server/`
- `Dockerfile` — Python `3.12-slim` image, běží jako neprivilegovaný uživatel (`uid 1000`), výchozí příkaz `serve`.
- `docker-compose.yml` — samostatný compose pro spuštění přímo ze složky `server/`.
- `docker-compose.host.example.yml` — šablona override souboru pro `network_mode: host` (nutné, pokud na témže hostiteli běží Home Assistant, Mosquitto MQTT nebo chceš číst `/proc/net/arp`).
- `config.example.json` — konfigurační šablona (`config.json` je v `.gitignore`).
- `site.config.example.json` — šablona pro `data/site_config.json` (interní URL, WireGuard VPN návod, lokální CA certifikát).
- `setup.bundle.example.json` — jednorázový privátní balíček pro příkaz `apply-config` (konfigurace serveru, `.env`, `site_config.json` i uživatelé).
- `.env.example` — šablona tajných proměnných (`.env` je v `.gitignore`).
- `dochazka.py` + `src/dochazka/` — CLI, webový portál (`/enroll`), webhooky, NFC endpoint, MQTT listener, LAN MAC poller, `.xlsx` importér a denní plánovač.

---

## 1. Jednorázová registrace aplikace v Microsoft Entra ID
1. Otevři [Microsoft Entra admin center](https://entra.microsoft.com) → **App registrations → New registration**.
2. Název: `Dochazka Sync`, typ: **Accounts in this organizational directory only**, Redirect URI: **Public client/native (mobile & desktop)** → `http://localhost`.
3. **Authentication → Allow public client flows = Yes** (kvůli `--device-code`).
4. **API permissions → Microsoft Graph → Delegated permissions:**
   - `User.Read`
   - `Files.ReadWrite.All`
   - `Calendars.ReadWrite`
5. Poznamenej si **Application (client) ID** a **Directory (tenant) ID**.

### Schválení správcem Microsoft 365 (Admin Consent)
Pokud má organizace vypnutý *User consent* (při přihlášení se zobrazí **`Approval required`** / **`AADSTS65004`**), musí aplikaci **jednorázově** schválit správce Microsoft 365 (Global Administrator nebo Cloud Application Administrator).

**Co přesně správce schvaluje (delegovaná oprávnění):**
- `User.Read` — přihlášení a čtení základního profilu uživatele,
- `Files.ReadWrite.All` — zápis do sdíleného výkazu práce na SharePointu (jen k souborům, kam má uživatel přístup),
- `Calendars.ReadWrite` — čtení a zápis do **vlastního** Outlook kalendáře přihlášeného uživatele,
- `offline_access` (přidává si MSAL automaticky) — obnovování přihlášení pro denní synchronizaci.

**Jak to správce schválí (2 způsoby):**
1. **Na jedno kliknutí (přímý oficiální odkaz):** otevře pod admin účtem Microsoft 365 a klikne **Přijmout / Accept**:
   ```text
   https://login.microsoftonline.com/<TENANT_ID>/adminconsent?client_id=<CLIENT_ID>
   ```
2. **V Microsoft Entra admin center:** **App registrations → All applications → `Dochazka Sync` → API permissions → Grant admin consent for `<organizace>` → Yes**.

**Vzorová zpráva pro IT správce:**
> Ahoj, prosím o jednorázové schválení (Admin Consent) naší interní aplikace **Dochazka Sync** (App ID: `<CLIENT_ID>`) pro Microsoft Graph delegovaná oprávnění `User.Read`, `Files.ReadWrite.All` a `Calendars.ReadWrite`. Aplikace zapisuje pouze do vlastního Outlook kalendáře a sdíleného Excel výkazu každého přihlášeného zaměstnance. Přímý odkaz ke schválení: `https://login.microsoftonline.com/<TENANT_ID>/adminconsent?client_id=<CLIENT_ID>`.

### Pokud správce blokuje Device Code (`Error Code: 53003`)
Některé tenanty mají zapnutou politiku **Conditional Access**, která blokuje *Device Code Flow* (`Error Code: 53003`). V tom případě použij přihlášení přes prohlížeč (**Authorization Code + PKCE**), které už využívá zaregistrované `http://localhost`:
- na webu otevři `/enroll/<user_id>` a klikni na **„Přihlásit přes prohlížeč (PKCE)“**, po přihlášení zkopíruj celou přesměrovanou adresu `http://localhost/?code=...&state=...` z adresního řádku a vlož ji zpět do formuláře,
- nebo lokálně spusť `dochazka.py login` bez `--device-code`.

*(Záložní varianta, pokud IT správce vlastní Entra aplikaci vůbec neschválí: oficiální **Microsoft Power Automate** HTTP webhook bridge pro zápis do Outlook kalendáře a SharePoint Excelu.)*

---

## 2. Nasazení přes Docker Compose

Můžeš nasazovat buď **z kořene repozitáře** (`docker-compose.yml` používá `build: ./server`), nebo **přímo ze složky `server/`**:

```bash
git clone https://github.com/HWLab-Praha/ddmp6-dochazka-sync.git
cd ddmp6-dochazka-sync

cp server/config.example.json config.json
cp server/.env.example .env
chmod 640 config.json && chmod 600 .env
```

Vyplň:
- v `config.json`: `auth.tenant_id`, `auth.client_id`, `excel.sharepoint_url`, `excel.worksheet_name` a `wifi.ssids`,
- v `.env`: `TEAM_ENROLL_CODE` (vygeneruj `openssl rand -hex 12`), `WEB_PORT`, `HA_URL`, `HA_TOKEN`, případně `LAN_PROBE_CIDR` a `MQTT_HOST`.

### Doporučeno při lokálním HA / Mosquitto / LAN ARP
Zkopíruj override pro `network_mode: host`:
```bash
cp server/docker-compose.host.example.yml docker-compose.override.yml
```

### Spuštění
```bash
docker compose up -d --build
docker compose logs -f
```

Kontrola:
```bash
curl -fsS http://127.0.0.1:${WEB_PORT:-8080}/healthz
```

---

## 3. Přihlášení z BookStacku, sdílený účet a společný plán směn

### Import účtů z BookStacku (`bcrypt`) a párování s WireGuard (`wg-easy`)
```bash
# 1. Synchronizuje e-maily, jména, role admin a bcrypt hashe ($2y$/$2b$) do ./data/auth_users.json (chmod 600)
bash server/scripts/sync-bookstack-users.sh

# 2. Spáruje každého uživatele z BookStacku s wg-easy (chybějícím vytvoří účet)
#    a uloží osobní .conf profily do ./data/wireguard_profiles.json (chmod 600)
TUNNEL_NAME=work-vpn bash server/scripts/sync-wireguard-users.sh
```
Po synchronizaci má každý přihlášený uživatel na dashboardu `/` tlačítko **Stáhnout můj `.enroll.json`** (`/api/me/enroll.json` — izolováno striktně pro jeho vlastní účet) a admin může balíček vygenerovat i na `/admin/plan`.
Nastav v `.env`:
- `WEB_LOGIN_REQUIRED=true`
- `WEB_SESSION_SECRET=<dlouhy-nahodny-retezec>`

### Sdílený Microsoft 365 účet (jeden účet pro zápis do Excelu)
- `SHARED_AUTH_USER_ID=<id_spravce>`
- `SHARED_AUTH_LABEL=správci` *(nebo křestní jméno správce)*
Kolegové při registraci dostanou volbu **„Svěřuji zápis …”** (nepotřebují vlastní M365 login; zápis jde pouze do jejich listu v Excelu, **nikoliv** do osobního Outlook kalendáře správce).

### Rychlé nastavení jedním privátním souborem (`setup.bundle.json`)
Veškeré citlivé i konkrétní údaje (Entra ID, SharePoint URL, `HA_TOKEN`, `TEAM_ENROLL_CODE`, interní URL, nastavení WireGuard VPN i seznam uživatelů) můžeš držet v jednom gitignored souboru mimo repozitář:
```bash
cp server/setup.bundle.example.json setup.bundle.json   # v .gitignore!
# uprav hodnoty a spusť:
python server/dochazka.py apply-config setup.bundle.json
```
Samotné nastavení portálu a VPN (`site_config.json`) lze nahrát také přímo ve webovém rozhraní na **`/admin/plan`** (ukládá se do `data/site_config.json` s právy `0600`).

### Společný plán pracovní doby (`.xlsx`)
Admin může nahrát jeden soubor se všemi zaměstnanci přes web **`/admin/plan`** nebo CLI:
```bash
docker compose run --rm dochazka-sync import-plan /app/data/shared_ideal_week.xlsx --shared
```

### Omezení detekce jen na Home Assistant
```dotenv
LAN_PRESENCE_ENABLED=false
LAN_PROBE_CIDR=
MQTT_HOST=
ALLOWED_SOURCES=home_assistant,ha_tracker
```

---

## 4. První nastavení sdíleného Excelu & uživatelů
```bash
# Zjisti dostupné Wi-Fi senzory a trackery v Home Assistantu
docker compose run --rm dochazka-sync ha-discover

# Zjisti živé MAC adresy v LAN (ARP / DHCP leases)
docker compose run --rm dochazka-sync lan-discover --no-dns

# Jednorázové přihlášení admina/prvního uživatele přes Device Code
docker compose run --rm dochazka-sync login --user <id> --device-code

# Výpis struktury listu v Excelu (nastav excel.date_col a excel.hours_col – nikdy [FX]!)
docker compose run --rm dochazka-sync inspect --user <id> --rows 60

# Dry-run simulace bez zápisu
docker compose run --rm dochazka-sync sync --all --dry-run
```

---

## 5. Nginx reverse proxy (HTTPS `dochazka.example.local`)
```nginx
server {
    listen 80;
    listen [::]:80;
    listen 443 ssl;
    listen [::]:443 ssl;
    include snippets/internal-ssl.conf;
    server_name dochazka.example.local;
    client_max_body_size 10m;   # nutné pro nahrávání .xlsx plánů pracovní doby

    location / {
        proxy_pass http://127.0.0.1:8080;
        include snippets/internal-proxy.conf;
    }
}
```
> **Poznámka k TLS u jednoúrovňových interních domén:** domény typu `*.internal` (nebo jiné jednoúrovňové TLD) vyžadují ve Windows Schannel i OpenSSL explicitní `DNS:dochazka.example.local` v SAN leaf certifikátu.

### Připojení z domova přes WireGuard VPN
Pokud má organizace WireGuard VPN (např. `wg-easy` ve split-tunnel režimu pouze pro interní podsíť), stačí v privátním souboru `data/site_config.json` nastavit `vpn.enabled: true` a doplnit obecné kroky či odkaz na interní návod ve Wiki. Ve veřejném repozitáři se žádné IP adresy ani klíče neukládají.

---

## 6. Aktualizace a záloha
```bash
# Aktualizace
git pull --ff-only && docker compose up -d --build

# Co zálohovat (nikdy do Gitu!)
#   ./config.json
#   ./.env
#   ./data/         (site_config.json, auth_users.json, profily, MSAL token cache, historie docházky)
```

Podrobné konfigurace pro NFC čtečky (HA/ESPHome), MQTT a LAN MAC najdeš v **[`../docs/PRESENCE.md`](../docs/PRESENCE.md)** a kompletní mapování procesů DDM P6 v **[`../docs/PROCESS.md`](../docs/PROCESS.md)**.
