# Metody detekce fyzické přítomnosti (`ddmp6-dochazka-sync`)

Systém podporuje **kombinovatelné metody detekce přítomnosti** v režimu jednotlivých zdrojů nebo sjednoceného režimu **`multi`** (sloučí všechny intervaly s ochranou proti krátkým výpadkům).

| Zdroj (`source`) | Princip | Vhodné pro |
| --- | --- | --- |
| **`multi`** | **Kombinuje** všechny dostupné signály (Wi-Fi + LAN MAC + NFC + MQTT + Webhook + HA) | **Doporučeno** pro celý tým |
| **`lan_mac`** | Čte `/proc/net/arp` + DHCP leases (Pi-hole / `dnsmasq` / ISC `dhcpd`) a hlídá MAC adresy | Bez nutnosti instalovat aplikaci do mobilu |
| **`nfc`** | Přiložení NFC karty/čipu (`toggle` příchod/odchod s debounce 30 s) | Přesné píchačky u dveří |
| **`home_assistant`** | Historie `sensor.*_wifi_connection` z Home Assistant Mobile App | Uživatelé s HA aplikací |
| **`ha_tracker`** | Historie libovolné HA entity (`person.*`, `device_tracker.*`, BLE Proxy, Geofence, router) | ESPHome BLE / router / GPS |
| **`mqtt`** | Přímý odběr událostí z Mosquitto / ESPHome (čistý Python v3.1.1 bez závislostí) | ESPHome NFC, router `dnsmasq` hook |
| **`webhook`** | Individuální HTTP Bearer webhook (`/api/webhook/<user_id>/checkin\|checkout\|state`) | MacroDroid, Tasker, iOS Zkratky |
| **`windows_wifi`** | Lokální `netsh wlan` + WLAN Event Log | Standalone PC na Windows |

---

## 1. LAN / DHCP MAC adresa (`lan_mac`)

Na Linux serveru (v `network_mode: host`) aplikace periodicky čte `/proc/net/arp` a případné soubory DHCP leases (`/etc/pihole/dhcp.leases`, `/var/lib/misc/dnsmasq.leases`, `/var/lib/dhcp/dhcpd.leases`). Pokud je nastaveno `LAN_PROBE_CIDR=192.0.2.0/24`, pošle neprivilegovaný UDP probe, aby jádro obnovilo ARP tabulku bez potřeby `root`.

> **Důležité (telefony iOS / Android):** U pracovní Wi-Fi vypněte na telefonu **náhodnou (privátní) MAC adresu** (*Private Wi-Fi Address → Off / Použít MAC zařízení*), jinak se adresa po čase změní.

**Výpis aktuálně viditelných zařízení:**
```bash
docker compose run --rm dochazka-sync lan-discover --no-dns
```

**Push z routeru (`dnsmasq --dhcp-script`) přes MQTT:**
Pokud DHCP běží na routeru (např. OpenWrt), můžete při přidělení lease poslat zprávu na `<prefix>/mac/seen`:
```sh
#!/bin/sh
# /usr/local/sbin/dochazka-dhcp-hook.sh
ACTION="$1"; MAC="$2"
[ "$ACTION" = "add" ] || [ "$ACTION" = "old" ] || exit 0
mosquitto_pub -h <SERVER_IP> -t dochazka/mac/seen -m "$MAC"
```

---

## 2. NFC čtečka u vchodu (`nfc`)

### A. HTTP endpoint `POST /api/nfc/scan` (např. z Home Assistantu)
Endpoint je chráněn tajným klíčem `NFC_WEBHOOK_SECRET` (pokud není nastaven, použije se `TEAM_ENROLL_CODE`) v hlavičce `Authorization: Bearer <secret>` nebo `X-NFC-Secret: <secret>`.

- Neznámý čip vrátí **`404`** s normalizovaným UID (`{"ok": false, "error": "unknown_tag", "tag_id": "04A1B2C3"}`), takže první přiložení nové karty vám rovnou ukáže její UID pro vložení na `/enroll`.
- Známý čip provede **`toggle`** (příchod ↔ odchod) s ochranou proti dvojitému pípnutí (`NFC_DEBOUNCE_SECONDS=30`).

**`configuration.yaml` v Home Assistantu:**
```yaml
rest_command:
  dochazka_nfc_scan:
    url: "http://127.0.0.1:8080/api/nfc/scan"
    method: POST
    headers:
      Authorization: "Bearer !secret dochazka_nfc_secret"
      Content-Type: "application/json"
    payload: '{"tag_id": "{{ tag_id }}", "reader": "{{ reader | default(\"vchod\") }}", "action": "toggle"}'
```

**`automations.yaml` v Home Assistantu (libovolná NFC čtečka připojená do HA / mobil):**
```yaml
automation:
  - alias: "Docházka – NFC čip"
    trigger:
      - platform: event
        event_type: tag_scanned
    action:
      - service: rest_command.dochazka_nfc_scan
        data:
          tag_id: "{{ trigger.event.data.tag_id }}"
          reader: "{{ trigger.event.data.device_id | default('ha') }}"
```

### B. ESPHome NFC čtečka (PN532 / RC522)
Čtečka může publikovat přímo do MQTT (téma `esphome/<nazev>/tag_scanned` nebo `dochazka/nfc/scan`), což nevyžaduje ani HA automatizaci:
```yaml
pn532_i2c:
  on_tag:
    then:
      - homeassistant.tag_scanned: !lambda 'return x;'
      - mqtt.publish:
          topic: dochazka/nfc/scan
          payload: !lambda 'return "{\"tag_id\":\"" + x + "\",\"reader\":\"vchod\"}";'
```

---

## 3. MQTT události (`mqtt`, Mosquitto)

Nastavte `MQTT_HOST=127.0.0.1` a `MQTT_PORT=1883` (případně `MQTT_USERNAME` / `MQTT_PASSWORD`). Podporovaná témata (výchozí prefix `dochazka`):

| Téma | Payload (JSON nebo prostý text) | Akce |
| --- | --- | --- |
| `dochazka/nfc/scan` | `{"tag_id":"04:a1:b2:c3","action":"toggle","reader":"vchod"}` nebo `04:a1:b2:c3` | Příchod / odchod podle NFC tagu |
| `esphome/<reader>/tag_scanned` | `04:a1:b2:c3` | Přímý příjem z ESPHome čtečky |
| `dochazka/presence/<user_id>` | `home` / `away` / `on` / `off` / `checkin` / `checkout` / `toggle` | Přímá událost pro uživatele |
| `dochazka/mac/seen` | `aa:bb:cc:dd:ee:01` nebo `{"mac":"aa:bb:cc:dd:ee:01"}` | Záznam vidění MAC (např. z routeru) |

---

## 4. Home Assistant Tracker (`ha_tracker`) & ESPHome Bluetooth Proxy

Režim `ha_tracker` čte historii libovolné entity, jejíž aktivní stav odpovídá seznamu `ha_active_states` (výchozí `home, on`):

- **`person.<jmeno>`** — kombinuje v HA mobilní aplikaci, Geofence i router tracker.
- **`device_tracker.<zarizeni>`** — např. **ESPHome Bluetooth Proxy + Bermuda BLE** (pasivní BLE sledování hodinek/mobilu přes existující ESP32 v kanceláři), nebo integrace routeru (UniFi, MikroTik, OpenWrt, Fritz!Box).
- **`binary_sensor.*`** / **`input_boolean.*`** — virtuální přepínač nebo senzor přítomnosti.

---

## 5. Kombinovaný režim (`multi`)

Při `source: "multi"` se denní intervaly automaticky spojí z:
1. všech událostí uložených v `attendance_log.json` (LAN MAC, NFC, MQTT, mobilní webhook),
2. historie Home Assistant entity (je-li nastaven `HA_TOKEN` a `HA_ENTITY_ID`).

Překrývající se i těsně navazující úseky (`<= max_dropout_minutes`, výchozí `5 min`) se sloučí do jediné čisté relace, takže Outlook i Excel dostanou přesnou souvislou přítomnost bez duplicit.
