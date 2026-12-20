# Mapování procesu docházky a výkazu práce (DDM P6)

Tento dokument popisuje celý proces evidence pracovní doby v **DDM Praha 6 (DDM P6)** – od povinného plánovacího vstupu (tabulka plánu pracovní doby / tzv. „ideální týden“, někdy označovaný i jako „ideální víkend“) až po automatický zápis do **Outlook kalendáře** a sdíleného **SharePoint Excel výkazu práce**.

---

## 1. Cíl a kontext DDM P6

Požadavky HR vyžadují **dvě oddělené evidence** se stejným zdrojem pravdy (reálná přítomnost v práci):

1. **Pravdivá fyzická docházka → Outlook kalendář**
   - Přesné časy, kdy byl zaměstnanec fyzicky přítomen na pracovišti.
   - Bez přípočtu práce z domova (`+3 h`), bez denního stropu `12 h`, zaznamenává se i o víkendech a státních svátcích.
2. **Měsíční výkaz práce → SharePoint Excel (`Pracovní výkaz 2026.xlsx`)**
   - Obsahuje **pouze pracovní dny** (mimo soboty, neděle a všech 13 českých státních svátků).
   - Zahrnuje i práci konanou z domova (zjednodušený model: **fyzický čas `+ 3 h`** na každý den přítomnosti).
   - Maximální vykázaný rozsah v jednom dni je **`12 h/den`**. Vše nad `12 h` i práce odvedená o víkendu či svátku se **automaticky přenáší do dalšího pracovního dne**.

---

## 2. Architektura a datový tok

```mermaid
flowchart TD
    I1["Vstup 1: Plán pracovní doby<br/>(tzv. ideální týden / ideální víkend)<br/>ideal_week.example.json"]
    I2["Vstup 2: Home Assistant Mobile App<br/>Wi-Fi SSID senzor (historie /api/history/period)"]
    I3["Vstup 3: Český kalendář<br/>(víkendy + 13 státních svátků ČR)"]

    C["Docker kontejner: dochazka-sync<br/>(denní daemon, Europe/Prague)"]
    H1["Pravdivá docházka<br/>(sloučení krátkých výpadků Wi-Fi &lt;= 5 min)"]
    H2["Výpočet výkazu<br/>(fyzicky + 3 h, celé hodiny,<br/>strop 12 h/den, přenosy)"]
    L["Lokální účetní kniha (ledger)<br/>data/attendance_log.json"]

    O1["Výstup A: Outlook kalendář<br/>(Microsoft Graph API, přesné fyzické bloky)"]
    O2["Výstup B: SharePoint Excel výkaz<br/>(Microsoft Graph API, ochrana vzorců)"]

    I1 -. "definuje úvazek, rozložení dnů<br/>a limity PVČ / DČ / Příprava" .-> C
    I2 --> C
    I3 --> H2
    C --> H1
    C --> H2
    H2 <--> L
    H1 --> O1
    H2 --> O2
```

> **Poznámka k integraci vstupu 1:** Tabulka **Plán pracovní doby (tzv. „ideální týden“ / „ideální víkend“)** se do systému načítá přímo ze souboru `.xlsx` – buď přes CLI (`dochazka.py import-plan <soubor.xlsx> --sheet <LIST>`), nebo nahráním na webovém portálu `/enroll`. Soubor se zpracovává pouze v paměti (listy ostatních kolegů se neukládají). Strojově čitelná šablona je v [`client/ideal_week.example.json`](../client/ideal_week.example.json).

---

## 3. Povinný vstup: Tabulka plánu pracovní doby (tzv. „ideální týden“ / „ideální víkend“)

Jako podklad pro nastavení úvazku a výkazů v DDM P6 je nutné vyplnit týdenní šablonu **Pracovní doba** (lidově označovanou jako **„ideální týden“** / **„ideální víkend“**). Tato tabulka slouží HR a vedoucím jako závazný vzor typického týdne zaměstnance.

### 3.1 Anonymizovaný příklad struktury (úvazek `1.00`, `40 h/týdně`)

| Položka | Pondělí | Úterý | Středa | Čtvrtek | Pátek | Sobota | Neděle |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Přítomnost od–do** | 8:00 – 16:30 | 8:00 – 19:30 | 8:00 – 18:00 | 8:00 – 16:30 | 8:00 – 14:30 | — | — |
| **Plánované hodiny** *(oranžové)* | `8` | `8` | `8` | `9.5` | `6.5` | `0` | `0` |
| **PVČ** *(od–do / činnost)* | `0 h` | `18:00–19:30` Kroužek A (`1.5 h`) | `16:30–18:00` Kroužek B (`1.5 h`) | `17:30–19:30` Kroužek C (`2 h`), `16:00–17:00` Kroužek D (`1 h`) | `0 h` | `0 h` | `0 h` |
| **DČ** *(blok 1 + blok 2)* | `8:00–11:00` (`3 h`), `13:00–16:30` (`3.5 h`) | `8:00–11:00` (`3 h`), `13:00–15:00` (`2 h`) | `8:00–11:00` (`3 h`), `13:00–15:00` (`2 h`) | `8:00–11:00` (`3 h`), `13:00–15:00` (`2 h`) | `8:00–11:00` (`3 h`), `13:00–14:30` (`1.5 h`) | `0 h` | `0 h` |
| **Příprava** | `11:00–13:00` (`2 h`) | `11:00–13:00` (`2 h`) | `11:00–13:00` (`2 h`) | `11:00–13:00` (`2 h`) | `11:00–13:00` (`2 h`) | `0 h` | `0 h` |
| **Služba** *(orientační)* | — | — | — | — | — | — | — |
| **Oběd** | 12:00 – 12:30 | 12:00 – 12:30 | 12:00 – 12:30 | 12:00 – 12:30 | 12:00 – 12:30 | — | — |

**Součty a limity v anonymizovaném vzoru:**
- **PVČ:** `6 h` týdně
- **DČ:** `26 h` týdně
- **Příprava:** `10 h` týdně
- **Celkem (cílový úvazek):** `40 h` týdně (`1.00`)

### 3.2 Pravidla a omezení ze šablony DDM P6

| Kategorie | Význam | Pravidlo / limit |
| --- | --- | --- |
| **PVČ** | Přímá vzdělávací činnost (kroužky, výuka) | **Vedoucí oddělení: min. `6 h/týdně`**, **ostatní: min. `8 h/týdně`** |
| **DČ** | Další činnost (administrativa, provoz, podpora) | Doplňuje úvazek do cílových hodin týdně |
| **Příprava** | Činnosti související s přímou prací | **Max. `10 h/týdně`**, **max. `4 h/denně`** |
| **Služba** | Orientační údaj o službě | **Služba je započítaná do DČ** (v tabulce je pouze orientačně) |
| **Oběd** | Povinná přestávka v práci | `30 min` (ve vzoru `12:00 – 12:30`) |
| **Oranžová pole** | Automaticky počítané buňky (vzorce) | **Nikdy do nich nepište** – v automatizaci chráněno volbou `protect_formulas: true` |

### 3.3 Proč je tato vstupní tabulka klíčová
- Určuje **smluvní fond hodin** (`h/týdně` a výši úvazku `1.00`, `0.80` apod.), který musí měsíční výkaz respektovat.
- Udává **legální poměr PVČ / DČ / Příprava** podle role zaměstnance (vedoucí oddělení vs. ostatní pedagogové).
- Slouží jako šablona pro ruční kontrolu při vyplňování detailního rozpisu činností v Excelu i jako základ pro budoucí rozšíření skriptu o automatický rozpad denních hodin na PVČ / DČ / Přípravu.

### 3.4 Dvě oficiální šablony DDM P6 (`26-27 vzor pg` a `vzor nepg.`)

Skript [`server/src/dochazka/ideal_week.py`](../server/src/dochazka/ideal_week.py) automaticky rozpozná a načte oba oficiální formáty sešitu `Pracovní doba` (pomocí čisté standardní knihovny Pythonu bez externích závislostí):

1. **Pedagogická šablona (`26-27 vzor pg`)**
   - `A2`: nadpis období (např. `Pracovní doba září 2026` → `2026-09`)
   - `C6:I6`: dny `Pondělí` až `Neděle`
   - `A7`: `h/týdně`, `B7`: jméno/příjmení, `C7:G7` (případně `H7:I7`): přítomnost `od-do`
   - `A8`: `=SUM(C8:I8)` *(oranžové)*, `B8`: `=A8/40` *(úvazek)*, `C8:I8`: `=C11+C14+C17+C19+C21+C23+C25+C27` *(denní součty)*
   - `B9:B17`: **PVČ** (3 sloty po 3 řádcích: `od-do`, `co`, hodiny v řádcích `11`, `14`, `17`)
   - `B18:B23`: **DČ** (3 sloty po 2 řádcích: `od-do`, hodiny v řádcích `19`, `21`, `23`)
   - `B24:B27`: **Příprava** (2 sloty po 2 řádcích: `od-do`, hodiny v řádcích `25`, `27`)
   - `B28`: **Služba** *(orientační, započítána do DČ)*, `B30`: **Oběd**
   - `B31:C34`: oranžové součty **PVČ** (`=SUM(C11:I11)+SUM(C14:I14)+SUM(C17:I17)`), **DČ** (`=SUM(C19:I19)+SUM(C21:I21)+SUM(C23:I23)`), **Příprava** (`=SUM(C25:I25)+SUM(C27:I27)`), **Celkem** (`=SUM(C31:C33)`)
   - Parser vyhledává sekce dynamicky podle popisků ve sloupci `B` (zvládne i posunuté řádky, druhý řádek `od-do` nebo prohozené pořadí sekcí) a zastaví se u prvního řádku `Celkem` / `Pozn.:` či dalšího nadpisu `Pracovní doba …`, takže starší historické tabulky níže na témže listu ignoruje.

2. **Ne-pedagogická šablona (`vzor nepg.`)**
   - `A2`: nadpis období (`Pracovní doba září 2026`)
   - `A5`: `h/týdně`, `C5:G5`: rozvržení Po–Pá `od - do`
   - `A6`: týdenní fond (např. `40`), `B6`: příjmení
   - `B7`: úvazek (`1.0`, `0.5`, …), `C7:G7`: denní hodiny, `H7`: `=SUM(C7:G7)` *(týdenní součet)*
   - `B8`: pracovní pozice (volitelně)

Oba formáty se normalizují do stejného výstupního JSON schématu (v poli `template_type` je `"pedagogical"` nebo `"non_pedagogical"`). Při nahrání `.xlsx` přes `/enroll` se v paměti zpracuje **pouze vybraný list daného zaměstnance** – původní soubor se na disk neukládá.

---

## 4. Pravidla zpracování dat (HR logika v `dochazka-sync`)

### 4.1 Sběr fyzické přítomnosti
- Primární zdroj: **Home Assistant Mobile App** (senzor `sensor.*_wifi_connection`).
  - Dotaz na `GET /api/history/period/{start_iso}` pro daný den v pásmu `Europe/Prague`.
  - Převod UTC časových značek na lokální čas (`Europe/Prague`).
  - Ořezání stavů přes půlnoc (`00:00:00` – `23:59:59`, u dneška max do aktuálního času).
  - Ignorování neplatných stavů (`unavailable`, `unknown`, `<not connected>`, prázdné).
  - Sloučení krátkých výpadků Wi-Fi (roaming mezi AP / usnutí mobilu) do `home_assistant.max_dropout_minutes` (výchozí **`5 min`**).
  - Fallback: pokud je historie dneška prázdná (telefon připojen beze změny už od půlnoci), dotáže se na živý stav `GET /api/states/{entity_id}`.
- Sekundární lokální zdroj (volitelný): **Windows Wi-Fi** (`netsh wlan show interfaces` + Windows WLAN Event Log `Id=8001,8003`).
- Práh šumu: **`hours.min_wifi_minutes = 15`**. Kratší náhodná připojení se ignorují (`0 h`, nepřidává se `+3 h`).

### 4.2 Výstup A: Outlook kalendář (pravdivá fyzická docházka)
- Zapisuje se **přesný začátek a konec** každé fyzické návštěvy pracoviště.
- **Žádný bonus `+3 h`, žádný strop `12 h`, žádné posouvání víkendů a svátků.**
- Více oddělených návštěv v jednom dni vytvoří odpovídající počet událostí.
- Idempotence: každá událost nese v těle značky `[dochazka-sync:YYYY-MM-DD]` a `[dochazka-sync:YYYY-MM-DD#i]`. Při opakovaném spuštění se existující události aktualizují (`PATCH`), nové přidají (`POST`) a případné přebytečné staré smažou (`DELETE`).

### 4.3 Výstup B: SharePoint Excel výkaz práce
1. **Výpočet vydělaných hodin za den:**
   - Pokud `connected_minutes < min_wifi_minutes` → `earned_hours = 0`.
   - Jinak: `earned_hours = round_hours(connected_minutes / 60 + bonus_hours, step=rounding_step)`, kde výchozí `bonus_hours = 3`, `rounding_step = 0.5` (zaokrouhlení na půl hodiny, případně `1.0` pro celé hodiny) a `rounding_mode = "round"` (půl nahoru, případně `ceil`/`floor`).
   - Přípočet („bonus“ — práce z domova, dojíždění, práce mimo pracoviště, vlastní položka nebo `0 h` pro vypnutí) je **plně nastavitelný** globálně (`hours.bonus_hours` / `hours.bonus_items` v `config.json`), individuálně na profilu uživatele (`/enroll/<user_id>`, `GET/POST /api/users/<user_id>/settings`, CLI `dochazka.py users set-hours <user_id>`) i jednorázově u ručního zápisu (`bonus_hours` v `POST /api/users/<user_id>/log-hours`).
   - Pokud je vyplněn rozpis `bonus_items` (např. `[{"label":"Práce z domova","hours":2},{"label":"Dojíždění","hours":1}]`), celkový `bonus_hours` se automaticky počítá jako jejich součet a propíše se i do poznámky v Excelu.
   - Nastavením `bonus_on_non_working_days: false` lze vypnout bonus pro víkendy a svátky (výchozí je `true`).
   - **Stejné příjmení v týmu:** portál automaticky detekuje duplicitní příjmení (navrhne `user_id` ve tvaru `jmeno_prijmeni`, necrossuje e-maily ani křestní jména), při více možných záložkách v Excelu vyžaduje výslovný výběr ve Správě účtů (`/accounts`) a na `/enroll` blokuje uložení duplicitního listu (`worksheet_name`).
2. **Kalendář pracovních dnů ČR (`server/src/dochazka/holidays_cz.py`):**
   - Za nepracovní dny se považují **soboty, neděle** a všech **13 státních svátků ČR**:
     - `1. 1.`, **Velký pátek**, **Velikonoční pondělí** (výpočet podle gregoriánského algoritmu Meeus/Jones/Butcher), `1. 5.`, `8. 5.`, `5. 7.`, `6. 7.`, `28. 9.`, `28. 10.`, `17. 11.`, `24. 12.`, `25. 12.`, `26. 12.`
3. **Denní přenosová účetní kniha (`ledger`):**
   - `carryover_in` = `carryover_out` nejbližšího předchozího zaznamenaného dne (striktně `< target_date`, takže opakovaný běh téhož dne nikdy nepřičte sám sebe dvakrát).
   - **Víkend / svátek:** `excel_hours = 0`, `carryover_out = carryover_in + earned_hours`.
   - **Pracovní den:** `available = carryover_in + earned_hours`, `excel_hours = min(12, available)`, `carryover_out = available - excel_hours`.
   - Do Excelu se zapisuje vždy, když `excel_hours > 0` (i kdyby zaměstnanec ten den zůstal doma a šlo jen o přenesené hodiny).
4. **Ochrana vzorců:**
   - Před každým zápisem buňky se ověří její vzorec (`GET .../range(address='...')`). Pokud začíná `=`, zápis je zablokován (`protect_formulas: true`).

### 4.4 Příklad přenosu hodin přes víkend a státní svátek

| Den | Typ dne | Fyzicky (Outlook) | Vyděláno (`+3 h`) | Přenos z minula | Zápis do Excelu | Přenos dál |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Pá `2026-09-25` | Pracovní den | 10 h | 13 h | 0 h | **12 h** | 1 h |
| So `2026-09-26` | Víkend | 4 h | 7 h | 1 h | **0 h** | 8 h |
| Ne `2026-09-27` | Víkend | 0 h | 0 h | 8 h | **0 h** | 8 h |
| Po `2026-09-28` | Státní svátek | 0 h | 0 h | 8 h | **0 h** | 8 h |
| Út `2026-09-29` | Pracovní den | 6 h | 9 h | 8 h | **12 h** | 5 h |
| St `2026-09-30` | Pracovní den | 0 h | 0 h | 5 h | **5 h** | 0 h |

---

## 5. Bezpečnost a autentizace

- **Microsoft 365 (Graph API):**
  - Autentizace přes **MSAL OAuth2** (`PublicClientApplication`), na bezhlavém serveru pomocí `--device-code`.
  - Minimální delegovaná oprávnění: `User.Read`, `Files.ReadWrite.All`, `Calendars.ReadWrite`.
  - Token cache se ukládá pouze lokálně do `./data/msal_token_cache.bin` (mimo Git).
  - **Nikdy se nečtou cookies ani přihlašovací tokeny z prohlížeče.**
- **Home Assistant:**
  - Komunikace přes standardní REST API s **Long-Lived Access Tokenem** uloženým v `.env` (mimo Git).
- **Citlivé soubory v `.gitignore`:**
  - `config.json`, `config.local.json`, `ideal_week.json`, `.env`, `data/`, `.venv/`.

---

## 6. Týmový režim a samoobslužná registrace (Self-Enrollment)

Aplikace obsluhuje **libovolný počet členů týmu** v jednom Docker kontejneru. Každý zaměstnanec má přísně oddělený adresář v `data/users/<user_id>/`:

- `profile.json` — jméno, e-mail, název vlastního listu v Excelu, zdroj přítomnosti (`home_assistant` nebo `webhook`), individuální `bonus_hours` / `max_hours_per_day`, volitelný JSON `ideal_week` a unikátní `webhook_token`.
- `msal_token_cache.bin` — vlastní OAuth2 refresh token (zapisuje výhradně do **vlastního** Outlook kalendáře a **vlastního** listu v Excelu).
- `attendance_log.json` — vlastní fyzické relace i denní přenosová účetní kniha (`ledger`).

```mermaid
sequenceDiagram
    participant U as Člen týmu (prohlížeč)
    participant W as dochazka-sync (/enroll)
    participant MS as Microsoft Entra ID
    participant HA as Home Assistant / Mobil

    U->>W: Vyplní formulář (/enroll) + zvací kód týmu
    W->>W: Uloží izolovaný data/users/<user_id>/profile.json
    W->>MS: Zahájí MSAL Device Code Flow
    W-->>U: Zobrazí kód XXXX-XXXX + odkaz devicelogin
    U->>MS: Potvrdí přihlášení svým účtem M365
    MS-->>W: Uloží msal_token_cache.bin (vlastní token)
    HA-->>W: Wi-Fi historie (HA) nebo Bearer webhook (MacroDroid/Tasker/iOS)
    W->>MS: Denně ve 22:00: Outlook (fyzicky) + Excel (+3 h, max 12 h, přenos)
```

### Izolace chyb a zamykání Excelu
- Denní plánovač prochází všechny aktivní uživatele sekvenčně – pokud jednomu vyprší token nebo nastane chyba, ostatní členové týmu se i přesto bezpečně zsynchronizují.
- Při souběžných úpravách sdíleného sešitu na SharePointu skript automaticky opakuje požadavky při HTTP **`423 Locked`** (kromě `429`/`503`/`504`).

---

## 7. Provozní životní cyklus (Docker na vzdáleném serveru)

- Kontejner běží s politikou `restart: unless-stopped` a výchozím příkazem **`serve`** (současně obsluhuje webový portál `/enroll`, webhooky `/api/webhook/<user_id>/...` na portu `8080` i denní plánovač).
- Každý den v `SYNC_TIME` (výchozí **`22:00` `Europe/Prague`**):
  1. Zkontroluje, zda nebyly vynechány předchozí dny (např. při výpadku serveru) – automaticky v chronologickém pořadí dožene až **14 dní zpět**, aby se neztratily přenosy z víkendů a svátků.
  2. Pro každého aktivního uživatele stáhne historii Wi-Fi z Home Assistantu (nebo přečte nasbírané webhook relace), synchronizuje fyzickou přítomnost do jeho Outlooku a zapíše příslušné hodiny do jeho listu v SharePoint Excelu.
  3. Uloží denní záznam do `./data/users/<user_id>/attendance_log.json` (v single-user režimu do `./data/attendance_log.json`).
  4. Při dočasné chybě (síť, API) zopakuje pokus za `retry_minutes` (výchozí **`15 min`**).
- Ukončení kontejneru (`SIGTERM` / `SIGINT`) probíhá bezpečně bez poškození uložených dat (atomický zápis přes dočasný soubor + `os.replace`).
