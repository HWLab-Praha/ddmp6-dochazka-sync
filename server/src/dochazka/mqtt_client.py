from __future__ import annotations

import json
import re
import socket
import struct
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from .presence import dispatch_mac_seen, dispatch_nfc_scan
from .tracker import AttendanceStore

if TYPE_CHECKING:
    from .config import AppConfig
    from .users import UserRegistry

_ESPHOME_TAG_RE = re.compile(r"^esphome/([^/]+)/tag_scanned$")
_CHECKIN_WORDS = frozenset({"home", "on", "true", "1", "checkin", "in", "present", "connected"})
_CHECKOUT_WORDS = frozenset({"away", "not_home", "off", "false", "0", "checkout", "out", "absent", "disconnected"})


def _encode_remaining_length(length: int) -> bytes:
    if length < 0:
        raise ValueError("Remaining length must be >= 0")
    out = bytearray()
    while True:
        encoded = length % 128
        length //= 128
        if length > 0:
            encoded |= 0x80
        out.append(encoded)
        if length == 0:
            break
    return bytes(out)


def _encode_utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def build_connect_packet(
    client_id: str,
    keepalive: int = 60,
    username: str = "",
    password: str = "",
) -> bytes:
    """Build an MQTT v3.1.1 CONNECT packet."""
    var_header = _encode_utf8("MQTT") + bytes([0x04])  # Protocol Level 4 (3.1.1)
    flags = 0x02  # Clean Session
    payload = _encode_utf8(client_id)
    if username:
        flags |= 0x80
        payload += _encode_utf8(username)
    if password:
        flags |= 0x40
        payload += _encode_utf8(password)
    var_header += bytes([flags]) + struct.pack("!H", max(10, int(keepalive)))
    body = var_header + payload
    return bytes([0x10]) + _encode_remaining_length(len(body)) + body


def build_subscribe_packet(packet_id: int, topics: list[str], qos: int = 0) -> bytes:
    """Build an MQTT v3.1.1 SUBSCRIBE packet."""
    var_header = struct.pack("!H", packet_id & 0xFFFF)
    payload = bytearray()
    for topic in topics:
        payload.extend(_encode_utf8(topic))
        payload.append(qos & 0x03)
    body = var_header + bytes(payload)
    return bytes([0x82]) + _encode_remaining_length(len(body)) + body


def build_pingreq_packet() -> bytes:
    return b"\xc0\x00"


def build_disconnect_packet() -> bytes:
    return b"\xe0\x00"


def parse_publish_packet(flags: int, payload: bytes) -> tuple[str, bytes]:
    """Parse an MQTT PUBLISH variable header + payload (handles QoS 0/1/2)."""
    if len(payload) < 2:
        raise ValueError("Truncated MQTT PUBLISH packet.")
    topic_len = struct.unpack("!H", payload[:2])[0]
    offset = 2 + topic_len
    if offset > len(payload):
        raise ValueError("Truncated MQTT PUBLISH topic.")
    topic = payload[2:offset].decode("utf-8", errors="replace")
    qos = (flags >> 1) & 0x03
    if qos > 0:
        if offset + 2 > len(payload):
            raise ValueError("Truncated MQTT PUBLISH packet id.")
        offset += 2
    return topic, payload[offset:]


def _recv_exact(sock: socket.socket, count: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _read_packet(sock: socket.socket) -> tuple[int, bytes] | None:
    try:
        first = sock.recv(1)
    except socket.timeout:
        return (0, b"")
    if not first:
        return None
    header = first[0]
    multiplier = 1
    remaining = 0
    for _ in range(4):
        nxt = _recv_exact(sock, 1)
        if nxt is None:
            return None
        digit = nxt[0]
        remaining += (digit & 0x7F) * multiplier
        multiplier *= 128
        if (digit & 0x80) == 0:
            break
    payload = _recv_exact(sock, remaining) if remaining > 0 else b""
    if payload is None:
        return None
    return header, payload


def _parse_payload_dict_or_text(payload_bytes: bytes) -> tuple[dict[str, Any] | None, str]:
    text = payload_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return None, ""
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj, text
        except json.JSONDecodeError:
            pass
    return None, text


def handle_mqtt_message(
    topic: str,
    payload_bytes: bytes,
    topic_prefix: str,
    registry: UserRegistry,
    now_local: datetime,
    debounce_seconds: int = 30,
    poll_interval_minutes: int = 1,
    gap_split_minutes: int = 10,
) -> dict[str, Any] | None:
    """Dispatch an incoming MQTT presence message to the attendance registry."""
    prefix = topic_prefix.strip("/").strip() or "dochazka"
    obj, text = _parse_payload_dict_or_text(payload_bytes)

    # 1. NFC scans: <prefix>/nfc/scan or esphome/<reader>/tag_scanned
    m_esphome = _ESPHOME_TAG_RE.match(topic)
    if topic == f"{prefix}/nfc/scan" or m_esphome:
        reader_default = m_esphome.group(1) if m_esphome else "mqtt"
        tag_id = str((obj or {}).get("tag_id") or (obj or {}).get("uid") or text).strip()
        if not tag_id:
            return None
        action = str((obj or {}).get("action") or "toggle").strip().lower()
        reader = str((obj or {}).get("reader") or reader_default).strip()
        return dispatch_nfc_scan(
            registry=registry,
            tag_id=tag_id,
            now_local=now_local,
            action=action,
            reader=reader,
            debounce_seconds=debounce_seconds,
        )

    # 2. Direct user presence: <prefix>/presence/<user_id>
    presence_base = f"{prefix}/presence/"
    if topic.startswith(presence_base):
        user_id = topic[len(presence_base) :].strip("/")
        if not user_id or "/" in user_id:
            return None
        profile = registry.get_user(user_id)
        if profile is None or not profile.enabled:
            return {"ok": False, "error": "unknown_user", "user_id": user_id}
        raw_action = str((obj or {}).get("action") or (obj or {}).get("state") or text).strip().lower()
        src_label = str((obj or {}).get("source") or "MQTT").strip() or "MQTT"
        store = AttendanceStore(registry.user_log_path(profile.user_id))
        if raw_action in _CHECKIN_WORDS:
            rec = store.record_checkin(now_local, ssid=src_label)
            eff = "checkin"
        elif raw_action in _CHECKOUT_WORDS:
            rec = store.record_checkout(now_local, ssid=src_label)
            eff = "checkout"
        elif raw_action == "toggle":
            eff, rec = store.record_toggle(now_local, ssid=src_label, debounce_seconds=debounce_seconds)
        else:
            return {"ok": False, "error": "invalid_action", "user_id": user_id}
        return {"ok": True, "user_id": profile.user_id, "action": eff, "sessions": rec.get("sessions", [])}

    # 3. DHCP / router MAC sightings: <prefix>/mac/seen
    if topic == f"{prefix}/mac/seen":
        mac = str((obj or {}).get("mac") or text).strip()
        if not mac:
            return None
        try:
            users = dispatch_mac_seen(
                registry=registry,
                mac=mac,
                now_local=now_local,
                poll_interval_minutes=poll_interval_minutes,
                gap_split_minutes=gap_split_minutes,
                label_prefix="MQTT_MAC",
            )
        except ValueError:
            return {"ok": False, "error": "invalid_mac", "mac": mac}
        return {"ok": True, "mac": mac, "matched_users": users}

    return None


class MqttPresenceListener:
    """Background MQTT v3.1.1 subscriber for NFC, DHCP-MAC, and custom presence events."""

    def __init__(self, cfg: AppConfig, registry: UserRegistry) -> None:
        self.cfg = cfg
        self.registry = registry
        self.tz = ZoneInfo(cfg.scheduler.timezone)

    def run(self, stop_event: threading.Event) -> None:
        host = self.cfg.presence.mqtt_host
        port = int(self.cfg.presence.mqtt_port)
        prefix = self.cfg.presence.mqtt_topic_prefix.strip("/") or "dochazka"
        topics = [
            f"{prefix}/nfc/scan",
            f"{prefix}/presence/+",
            f"{prefix}/mac/seen",
            "esphome/+/tag_scanned",
        ]
        backoff = 2.0

        while not stop_event.is_set():
            sock: socket.socket | None = None
            try:
                sock = socket.create_connection((host, port), timeout=5.0)
                sock.settimeout(1.0)
                client_id = f"dochazka-sync-{int(time.time()) % 100000}"
                sock.sendall(
                    build_connect_packet(
                        client_id=client_id,
                        keepalive=60,
                        username=self.cfg.presence.mqtt_username,
                        password=self.cfg.presence.mqtt_password,
                    )
                )
                connack = _read_packet(sock)
                if not connack or (connack[0] >> 4) != 2 or len(connack[1]) < 2 or connack[1][1] != 0:
                    rc = connack[1][1] if (connack and len(connack[1]) >= 2) else -1
                    raise RuntimeError(f"MQTT CONNACK odmítnuto (rc={rc}).")

                sock.sendall(build_subscribe_packet(1, topics, qos=0))
                print(
                    f"[MQTT] Připojeno k {host}:{port}, odběr: {', '.join(topics)}",
                    flush=True,
                )
                backoff = 2.0
                last_ping = time.monotonic()

                while not stop_event.is_set():
                    pkt = _read_packet(sock)
                    if pkt is None:
                        raise RuntimeError("MQTT spojení uzavřeno brokerem.")
                    header, payload = pkt
                    if header == 0:
                        if time.monotonic() - last_ping >= 30.0:
                            sock.sendall(build_pingreq_packet())
                            last_ping = time.monotonic()
                        continue

                    pkt_type = header >> 4
                    if pkt_type == 3:  # PUBLISH
                        topic, msg_bytes = parse_publish_packet(header & 0x0F, payload)
                        now_local = datetime.now(self.tz).replace(tzinfo=None)
                        res = handle_mqtt_message(
                            topic=topic,
                            payload_bytes=msg_bytes,
                            topic_prefix=prefix,
                            registry=self.registry,
                            now_local=now_local,
                            debounce_seconds=self.cfg.presence.nfc_debounce_seconds,
                            poll_interval_minutes=max(1, round(self.cfg.presence.lan_poll_interval_seconds / 60)),
                            gap_split_minutes=max(self.cfg.wifi.gap_split_minutes, 5),
                        )
                        if res is not None:
                            print(f"[MQTT] {topic} -> {res.get('action') or res.get('error') or res.get('matched_users')}", flush=True)
                    elif pkt_type == 13:  # PINGRESP
                        continue

                try:
                    sock.sendall(build_disconnect_packet())
                except OSError:
                    pass
            except Exception as exc:  # noqa: BLE001
                if not stop_event.is_set():
                    print(f"[MQTT] Chyba ({host}:{port}): {exc}. Zkusím znovu za {int(backoff)} s.", flush=True)
                    stop_event.wait(backoff)
                    backoff = min(30.0, backoff * 2.0)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
