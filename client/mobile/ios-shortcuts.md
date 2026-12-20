# Nastavení mobilního webhooku na iPhonu (iOS Zkratky)

Pokud nechceš používat Home Assistant ani MAC adresu, iPhone může automaticky hlásit příchod a odchod z pracovní Wi-Fi přímo na server.

Po registraci na **`<PORTAL_URL>/enroll`** si jednou ulož:
- své `<USER_ID>` (např. `jan_novak`),
- svůj osobní `<WEBHOOK_TOKEN>` (zobrazí se bezprostředně po uložení formuláře).

> **Tip:** Na iPhonu můžeš zároveň v Nastavení Wi-Fi u pracovní sítě nastavit *Soukromá adresa Wi-Fi → Vypnuto* a použít i jednodušší detekci přes **LAN MAC**.

## 1. Automatizace při příchodu (Check-in)
1. Otevři aplikaci **Zkratky (Shortcuts)** → záložka **Automatizace** → **`+`**.
2. Zvol spouštěč **Wi-Fi** → Síť: vyber pracovní Wi-Fi (`Work-WiFi`), zaškrtni **Připojeno** a zvol **Spouštět okamžitě** *(vypni „Ptát se před spuštěním“)*.
3. Přidej akci **Načíst obsah URL (Get Contents of URL)**:
   - **URL:** `<PORTAL_URL>/api/webhook/<USER_ID>/checkin`
   - **Metoda:** `POST`
   - **Hlavičky (Headers):**
     - `Authorization`: `Bearer <WEBHOOK_TOKEN>`
     - `Content-Type`: `application/json`
   - **Tělo požadavku (JSON):**
     - `ssid`: `Work-WiFi`

## 2. Automatizace při odchodu (Check-out)
1. Vytvoř druhou automatizaci: **Wi-Fi** → Síť: `Work-WiFi`, zaškrtni **Odpojeno** → **Spouštět okamžitě**.
2. Přidej stejnou akci **Načíst obsah URL**:
   - **URL:** `<PORTAL_URL>/api/webhook/<USER_ID>/checkout`
   - **Metoda:** `POST`
   - **Hlavička:** `Authorization`: `Bearer <WEBHOOK_TOKEN>`

*(Otevření `<PORTAL_URL>` z mobilu s interním CA certifikátem vyžaduje instalaci certifikátu z `<CERT_URL>` — na iOS navíc Nastavení → Obecné → Informace → Nastavení důvěryhodnosti certifikátů.)*
