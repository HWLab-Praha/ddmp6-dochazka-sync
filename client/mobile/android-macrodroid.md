# Nastavení mobilního webhooku na Androidu (MacroDroid / Tasker)

Po registraci na **`<PORTAL_URL>/enroll`** si jednou ulož:
- své `<USER_ID>` (např. `jan_novak`),
- svůj osobní `<WEBHOOK_TOKEN>` (zobrazí se bezprostředně po uložení formuláře).

## MacroDroid (nejjednodušší)

### 1. Makro Příchod (Check-in)
1. **Spouštěč (Trigger):** *Připojení → Stav Wi-Fi → Připojeno k síti* → vyber pracovní Wi-Fi (`Work-WiFi`).
2. **Akce (Action):** *Síť → HTTP požadavek*:
   - **Metoda:** `POST`
   - **URL:** `<PORTAL_URL>/api/webhook/<USER_ID>/checkin`
   - **Typ obsahu:** `application/json`
   - **Tělo:** `{"ssid":"Work-WiFi"}`
   - **Hlavička:** `Authorization` = `Bearer <WEBHOOK_TOKEN>`

### 2. Makro Odchod (Check-out)
1. **Spouštěč:** *Připojení → Stav Wi-Fi → Odpojeno od sítě* → vyber `Work-WiFi`.
2. **Akce:** *Síť → HTTP požadavek*:
   - **Metoda:** `POST`
   - **URL:** `<PORTAL_URL>/api/webhook/<USER_ID>/checkout`
   - **Hlavička:** `Authorization` = `Bearer <WEBHOOK_TOKEN>`

## Tasker (zkratka)
- **Profile:** *State → Net → WiFi Connected* (`Work-WiFi`)
- **Enter Task:** *Net → HTTP Request* → `POST`, URL `.../checkin`, Headers `Authorization: Bearer <TOKEN>\nContent-Type: application/json`, Body `{"ssid":"Work-WiFi"}`
- **Exit Task:** *Net → HTTP Request* → `POST`, URL `.../checkout`, Headers `Authorization: Bearer <TOKEN>`

*(Pokud používáš HTTPS na lokální síti nebo přes WireGuard VPN s interním certifikátem, nezapomeň na Androidu nainstalovat certifikát z `<CERT_URL>` a případně u MacroDroidu povolit uživatelské CA certifikáty.)*
