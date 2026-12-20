# DDM P6 – Docházka Sync (`ddmp6-dochazka-sync`)

Automatizace docházky a výkazu práce podle potřeb **DDM Praha 6 (DDM P6)**. Obsluhuje celý tým z jednoho Docker kontejneru a zapisuje do dvou oddělených evidencí vyžadovaných HR:

1. **Outlook kalendář (pravdivá fyzická docházka):** přesné intervaly přítomnosti v práci (bez `+3 h`, bez limitu `12 h`, včetně víkendů a svátků; idempotentní správa více relací za den).
2. **SharePoint Excel výkaz práce:** pouze **pracovní dny** (mimo víkendy a všech 13 státních svátků ČR), fyzický čas **`+ 3 h` práce z domova**, zaokrouhleno na celé hodiny, **max `12 h/den`**. Vše nad `12 h` i práce o víkendech/svátcích se automaticky přenáší do dalšího pracovního dne.

---

## Rychlý přehled portálu Infranet (`https://infranet.example.local/`, lokální síť / VPN)
Portál **Infranet** spojuje 3 moduly do jednoho webu:
- **Docházka (`/` & `/enroll`)** — **⚡ Rychlý zápis hodin**, samoobslužný balíček Wi-Fi + auto-VPN (`/api/me/enroll.json`), upozornění na nedostatek hodin a přehled týmu.
- **Certifikát & síť (`/cert`)** — veřejně dostupná instalace lokálního CA certifikátu na jedno kliknutí (Windows `.cmd`, macOS/iOS `.mobileconfig`, Linux příkazy, skryté `<details>` sekce pro Android/QR/SHA-256/seznam služeb a živé ověření HTTPS).
- **Správa účtů (`/accounts`, admin)** — matice párování **BookStack ↔ WireGuard VPN ↔ Docházka ↔ M365 ↔ Plán směn (`.xlsx`)** s detekcí nespárovaných profilů a akcemi na 1 klik (`.enroll.json`, `.conf`, zapnout/vypnout).
- **`/enroll/<id>`** — osobní zápis hodin, dorovnání měsíčního minima jedním klikem (`#topup`), celoroční zpětný zápis a kontrola duplicit v Outlooku (`#calendar-sync`).
- **`POST /api/users/<id>/log-hours`** — API pro přímý zápis hodin do Outlook kalendáře a SharePoint Excelu.

## Kudy pokračovat?

| Role | Kam jít |
| --- | --- |
| **Jsem člen týmu** (chci se zaregistrovat na `/enroll`) | **[`client/README.md`](client/README.md)** |
| **Spravuji server** (Docker, `config.json`, `.env`, Nginx, zálohy) | **[`server/README.md`](server/README.md)** |
| **Chci to nastavit přes AI agenta** (click-through instrukce) | **[`AGENTS.md`](AGENTS.md)** |
| **Metody detekce přítomnosti** (LAN MAC, NFC, MQTT, BLE, `multi`) | **[`docs/PRESENCE.md`](docs/PRESENCE.md)** |
| **Kompletní proces DDM P6** (ideální týden, PVČ/DČ/Příprava, přenosy) | **[`docs/PROCESS.md`](docs/PROCESS.md)** |

---

## Struktura repozitáře (`server/` vs. `client/`)

```text
ddmp6-dochazka-sync/
├── server/                             # Serverová část (Docker kontejner + backend)
│   ├── README.md                       # Návod pro nasazení a provoz serveru
│   ├── Dockerfile                      # Image python:3.12-slim
│   ├── docker-compose.yml              # Samostatný compose pro složku server/
│   ├── docker-compose.host.example.yml # Šablona network_mode: host (HA + MQTT + LAN ARP)
│   ├── config.example.json             # Konfigurace (kopíruj na config.json)
│   ├── site.config.example.json        # Šablona pro data/site_config.json (interní URL, VPN, certifikát)
│   ├── setup.bundle.example.json       # Jednorázový privátní balíček pro apply-config
│   ├── .env.example                    # Tajné proměnné (kopíruj na .env)
│   ├── requirements.txt
│   ├── dochazka.py                     # CLI entrypoint
│   └── src/dochazka/                   # Modulární Python backend
├── client/                             # Klientská část (návody pro tým)
│   ├── README.md                       # Krok-za-krokem návod jak se enrollnout (LAN / VPN / JSON)
│   ├── setup-user.ps1                  # Windows auto-setup (Wi-Fi + auto-VPN + CA cert + enroll)
│   ├── setup-user.sh                   # Linux/macOS auto-setup (Wi-Fi + auto-VPN + enroll)
│   ├── enroll.example.json             # Šablona pro registraci konfiguračním souborem
│   ├── ideal_week.example.json         # Vzor plánu pracovní doby („ideální týden“)
│   ├── mobile/                         # Webhook návody pro iOS a Android
│   │   ├── ios-shortcuts.md
│   │   └── android-macrodroid.md
│   └── windows/                        # Volitelný lokální sběr Wi-Fi na Windows
│       ├── install-tasks.ps1
│       └── uninstall-tasks.ps1
├── docs/
│   ├── PROCESS.md                      # Mapování procesu docházky DDM P6
│   └── PRESENCE.md                     # LAN MAC, NFC (HA/ESPHome), MQTT, BLE Proxy
├── docker-compose.yml                  # Kořenový compose (build: ./server)
├── AGENTS.md                           # Instrukce pro AI agenty
└── tests/test_dochazka.py              # Automatické testy (pytest)
```

---

## Architektura toku dat

```mermaid
flowchart LR
    subgraph Client["Klient / Tým"]
        Enroll["Web /enroll<br/>(client/README.md)"]
        Plan["Plán pracovní doby .xlsx<br/>(ideální týden)"]
        Det["LAN MAC / NFC / HA Wi-Fi<br/>MQTT / Mobilní webhook"]
    end

    subgraph Server["Server (Docker: server/)"]
        App["dochazka-sync<br/>(web + daemon + LAN/MQTT)"]
        CZ["Svátky ČR + víkendy"]
    end

    subgraph M365["Microsoft 365 (Graph API)"]
        Cal["Outlook kalendář<br/>(pravdivě fyzicky)"]
        Xls["SharePoint Excel<br/>(+3 h, max 12 h/den, přenosy)"]
    end

    Enroll --> App
    Plan -. "úvazek, PVČ/DČ/Příprava" .-> App
    Det --> App
    CZ --> App
    App --> Cal
    App --> Xls
```

---

## Přehled CLI příkazů (`server/dochazka.py`)

| Příkaz | Popis |
| --- | --- |
| `serve [--host ...] [--port ...] [--sync-time HH:MM] [--no-scheduler] [--no-lan-poller] [--no-mqtt]` | Spustí webový portál (`/enroll`), NFC/webhook API, LAN MAC poller, MQTT listener i denní plánovač (výchozí pro Docker). |
| `enroll <user_id> --worksheet <LIST> [--source ...] [--macs ...] [--nfc-tags ...] [--ideal-week <soubor>] [--device-code]` | Registrace člena týmu přes CLI. |
| `enroll-file <enroll.json> [--device-code] [--no-login]` | Registrace jednoho uživatele nebo celého týmu z privátního JSON souboru. |
| `apply-config <setup.bundle.json> [--env-out ...] [--site-out ...] [--no-users]` | Nastavení serveru z jednoho privátního balíčku (`config.json`, `.env`, `site_config.json` vč. VPN i uživatelé). |
| `import-plan <soubor.xlsx> [--list-sheets \| --sheet <LIST>] [--out ideal_week.json \| --user <id>]` | Načte list z tabulky DDM P6 `Pracovní doba` (`26-27 vzor pg` i `vzor nepg.`). |
| `users list \| enable <id> \| disable <id> \| remove <id>` | Správa zaregistrovaných členů týmu. |
| `login [--user <id>] [--device-code]` | Přihlášení k Microsoft 365 (MSAL OAuth2). |
| `ha-discover` | Vyhledá senzory Wi-Fi, `person.*`, `device_tracker.*` i `binary_sensor.*` v Home Assistantu. |
| `lan-discover [--probe-cidr CIDR] [--no-dns]` | Vypíše zařízení nalezená přes LAN ARP a DHCP leases. |
| `nfc-scan <TAG_ID> [--action toggle\|checkin\|checkout] [--reader cli]` | Lokálně zpracuje načtení NFC čipu/karty. |
| `inspect [--user <id>] [--rows N] [--date YYYY-MM-DD]` | Zobrazí listy, buňky a vzorce ve SharePoint Excelu. |
| `status [--user <id> \| --all] [--date YYYY-MM-DD]` | Ukáže fyzickou docházku i výpočet výkazu a přenosů. |
| `sync [--user <id> \| --all] [--dry-run] [--skip-excel] [--skip-calendar]` | Provede synchronizaci do Outlooku a SharePoint Excelu. |
| `backfill-calendar [--user <id>] [--month YYYY-MM] [--update-existing] [--dry-run]` | Zpětně zapíše události do Outlook kalendáře podle SharePoint Excel výkazu (bez duplicit). |
| `dedupe-calendar [--user <id>] [--month YYYY-MM] [--apply]` | Zkontroluje (a s `--apply` smaže) duplicitní pracovní události v Outlooku. |
| `check-hours [--user <id> \| --all] [--month YYYY-MM] [--include-excel]` | Porovná odpracované hodiny proti minimu z ideálního týdne. |
| `topup [--user <id>] [--month YYYY-MM] [--dry-run]` | Jedním příkazem dorovná chybějící dny na minimum dle ideálního týdne. |

## Vývoj a testy

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate | Windows: .\.venv\Scripts\Activate.ps1
pip install -r server/requirements.txt
pytest -v
```

## Licence
[MIT](LICENSE)
