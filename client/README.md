# Klientský návod: Jak se zaregistrovat do docházky (`client/`)

Tento návod je určený **pro členy týmu DDM P6**. Nic nemusíš instalovat na server – vše se nastaví za **2 minuty přes webový formulář**.

## Co systém dělá za tebe
- **Outlook kalendář (pravdivá fyzická přítomnost):** zapisuje přesný čas, kdy jsi byl/a fyzicky v práci (včetně víkendů a svátků, bez `+3 h` a bez limitu `12 h`).
- **SharePoint Excel výkaz práce:** zapisuje jen **pracovní dny** (mimo víkendy a všech 13 státních svátků ČR), přičte `+3 h` za práci z domova, zaokrouhlí na celé hodiny a hlídá strop **`12 h/den`** (vše navíc i práci o víkendu/svátku přenese do dalšího pracovního dne).
- **Bezpečí dat:** zápis jde **výhradně do tvého vlastního Outlook kalendáře a tvého vlastního listu v Excelu**.

---

## Registrace za 2 minuty (krok za krokem)

### 1. Připoj se na pracovní síť (nebo přes WireGuard VPN z domova)
- **V práci:** připoj se k **lokální pracovní Wi-Fi / LAN**.
- **Z domova nebo na cestách (volitelné):** zapni **WireGuard VPN** s osobním `.conf` souborem (PC) nebo QR kódem (mobil) od správce sítě — běžný internet přes VPN nejde (*split-tunnel*). Na pracovní Wi-Fi VPN vypni. Podrobný návod a odkazy najdeš po otevření portálu v sekci **„Připojení z domova přes VPN“** (načítá se z privátního nastavení serveru `data/site_config.json`).
- **Důvěryhodné HTTPS:** pokud tvá instance používá interní CA certifikát, jednou ho nainstaluj z odkazu `<CERT_URL>` uvedeného správcem.

### 2. Přihlas se na `<PORTAL_URL>/`
- Použij svůj **e-mail (nebo jméno) a heslo z interní Wiki / BookStacku**.
- Po přihlášení můžeš zapisovat hodiny dvěma způsoby:
  - **Ručně přímo ve webovém portálu (`/`):** formulář **⚡ Rychlý zápis hodin** (vybereš datum, `Od–Do` nebo počet hodin a klikneš **Zapsat hodiny**).
  - **Automaticky přes Home Assistant senzor** — stačí se jednou zaregistrovat na `/enroll` (nebo nahrát připravený `enroll.json`).

### 3. Vyplň registraci (`/enroll`) — nebo nahraj `<user_id>.enroll.json` od správce
> **Nejrychlejší cesta (soubor od správce — 1 příkaz):** správce ti na `/admin/plan` vygeneruje `<user_id>.enroll.json` (obsahuje URL portálu, certifikát, nastavení pracovní Wi-Fi, WireGuard VPN i tvůj profil).
> - **Windows (PowerShell):** `powershell -ExecutionPolicy Bypass -File .\client\setup-user.ps1 -ConfigFile .\<user_id>.enroll.json`
> - **Linux / macOS:** `bash ./client/setup-user.sh ./<user_id>.enroll.json`
>
> Skript automaticky uloží a připojí pracovní Wi-Fi (pokud ještě nejsi připojen), nastaví tvůj osobní **WireGuard VPN profil s automatickým přepínáním** (na pracovní Wi-Fi se **vypne**, mimo ni se **zapne**), na Windows nainstaluje lokální CA certifikát, provede registraci a spustí přihlášení k osobnímu Outlook kalendáři. Přihlášený uživatel si svůj balíček může stáhnout i přímo na dashboardu **`<PORTAL_URL>/`** (*Můj instalační balíček*). Ten samý soubor můžeš i ručně nahrát na `/enroll` nebo předat AI agentovi společně s `AGENTS.md`.
>
> Případně si zkopíruj `client/enroll.example.json` (nebo stáhni šablonu přímo na `<PORTAL_URL>/enroll/template.json`), doplň své údaje a nahraj ho na `/enroll`.

1. **Krátké ID** (např. `jan_novak`) a **Celé jméno**.
2. **Váš list v Excelu / plánu směn** — vyber ze seznamu (admin nahrál společný plán se všemi zaměstnanci, tvůj plán směn se načte automaticky).
3. **Připojení k Microsoft 365:**
   - **Svěřuji zápis správci (sdílený účet)** — nemusíš nic dalšího přihlašovat, hodiny se zapíší do tvého listu ve sdíleném výkazu práce.
   - **Vlastní účet Microsoft 365** — jednorázově potvrdíš 8znakový kód a systém zapisuje i do **tvého osobního Outlook kalendáře**.
4. **Senzor přítomnosti** — vyber svůj Home Assistant senzor (v aplikaci Home Assistant zapni *Settings → Companion app → Manage sensors → Wi-Fi connection*).

### 4. Propoj svůj účet Microsoft 365
1. Klikni na **Uložit a připojit Microsoft 365**.
2. Na stránce se zobrazí **8znakový kód** a odkaz **`https://microsoft.com/devicelogin`**.
3. Otevři odkaz, zadej kód a přihlas se svým pracovním účtem Microsoft 365.
4. Stránka se sama obnoví a zobrazí **Microsoft 365 připojeno ✅**.

## 5. Hotovo! (Upozornění na chybějící hodiny & dorovnání)
Svůj stav, poslední synchronizaci i přenos hodin kdykoli najdeš na **`<PORTAL_URL>/`**.
- Na dashboardu i na stránce svého profilu (`/enroll/<id>`) můžeš kliknout na **🔔 Povolit prohlížečová upozornění** — pokud ti za měsíc chybí hodiny proti plánu („ideální týden“), prohlížeč zobrazí upozornění.
- Po kliknutí na upozornění (nebo přímo na `/enroll/<id>#topup`) můžeš jedním kliknutím **dorovnat všechny dny pod minimem** podle ideálního týdne (lokálně, v Excelu i v Outlooku).
- Na téže stránce najdeš i **zpětný zápis do Outlook kalendáře z Excelu** a **kontrolu / smazání duplicit**.

---

## Časté dotazy
- **Co když Microsoft 365 hlásí `Error Code: 53003` (blokace Device Code)?** Klikni na svém profilu `<PORTAL_URL>/enroll/<id>` na **„Přihlásit přes prohlížeč (PKCE)“**, přihlas se, a celou přesměrovanou adresu `http://localhost/?code=...&state=...` vlož zpět do formuláře.
- **Co když se zobrazí `Approval required` / `AADSTS65004`?** Organizace vyžaduje jednorázové schválení aplikace správcem Microsoft 365 (*Admin Consent*). Požádej správce serveru/IT — postup i přímý schvalovací odkaz jsou v `server/README.md`.
- **Co když se mi změní telefon / MAC adresa?** Otevři `<PORTAL_URL>/enroll`, vyplň stejné **Krátké ID** a uprav MAC adresu (nebo vyber nové zařízení). Historie hodin i přihlášení M365 zůstanou zachované.
- **Musím něco klikat každý den?** Ne – server každý den ve `22:00` sám stáhne přítomnost a zapíše ji do Outlooku i Excelu.

---

## Volitelně: Lokální klient na Windows (bez serveru)
Pokud chceš sbírat Wi-Fi přímo ze svého pracovního Windows notebooku, v adresáři `client/windows/` najdeš skripty pro Plánovač úloh:
```powershell
powershell -ExecutionPolicy Bypass -File .\client\windows\install-tasks.ps1 -SyncTime "22:00"
# Odebrání:
powershell -ExecutionPolicy Bypass -File .\client\windows\uninstall-tasks.ps1
```
*(Vyžaduje lokální `.venv` a `server/config.json`.)*
