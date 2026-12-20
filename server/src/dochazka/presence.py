from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .config import AppConfig
    from .users import UserRegistry

_MAC_HEX_RE = re.compile(r"^[0-9a-fA-F]{12}$")
_ISC_LEASE_RE = re.compile(r"lease\s+([0-9.]+)\s*\{([^}]*)\}", re.IGNORECASE | re.DOTALL)
_ISC_BINDING_RE = re.compile(r"binding\s+state\s+(\w+)\s*;", re.IGNORECASE)
_ISC_MAC_RE = re.compile(r"hardware\s+ethernet\s+([0-9a-fA-F:.-]+)\s*;", re.IGNORECASE)
_ISC_HOST_RE = re.compile(r'client-hostname\s+"([^"]+)"\s*;', re.IGNORECASE)

LAN_MAC_SOURCES = frozenset({"lan_mac", "multi", "mqtt"})


def normalize_mac(raw: str) -> str:
    """Normalize a MAC address to lowercase colon-separated aa:bb:cc:dd:ee:ff."""
    cleaned = re.sub(r"[\s:.\-]", "", str(raw or "").strip())
    if not _MAC_HEX_RE.match(cleaned):
        raise ValueError(f"Neplatná MAC adresa: {raw!r}")
    low = cleaned.lower()
    return ":".join(low[i : i + 2] for i in range(0, 12, 2))


def parse_mac_list(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    tokens = raw if isinstance(raw, list) else re.split(r"[,;\s]+", str(raw))
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        text = str(tok).strip()
        if not text:
            continue
        norm = normalize_mac(text)
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def normalize_tag_id(raw: str) -> str:
    """Normalize an NFC tag UID to uppercase hex without separators."""
    cleaned = re.sub(r"[\s:.\-]", "", str(raw or "").strip()).upper()
    if not cleaned:
        raise ValueError("UID NFC tagu nesmí být prázdné.")
    return cleaned


def parse_tag_list(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    tokens = raw if isinstance(raw, list) else re.split(r"[,;\s]+", str(raw))
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        text = str(tok).strip()
        if not text:
            continue
        norm = normalize_tag_id(text)
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def read_proc_net_arp(
    arp_path: Path = Path("/proc/net/arp"),
    interface: str = "",
) -> list[dict[str, str]]:
    """Read complete (flag 0x2) entries from Linux /proc/net/arp."""
    if not arp_path.is_file():
        return []
    try:
        lines = arp_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    iface_filter = interface.strip()
    entries: list[dict[str, str]] = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 6:
            continue
        ip_addr, _hw_type, flags_raw, mac_raw, _mask, dev = parts[:6]
        if iface_filter and dev != iface_filter:
            continue
        try:
            flags = int(flags_raw, 16)
        except ValueError:
            continue
        if (flags & 0x2) == 0:
            continue
        try:
            mac = normalize_mac(mac_raw)
        except ValueError:
            continue
        if mac == "00:00:00:00:00:00":
            continue
        entries.append(
            {
                "ip": ip_addr,
                "mac": mac,
                "interface": dev,
                "hostname": "",
                "source": "arp",
            }
        )
    return entries


def parse_dnsmasq_leases(text: str, now_epoch: int | None = None) -> list[dict[str, str]]:
    """Parse dnsmasq / Pi-hole dhcp.leases format: <expiry> <mac> <ip> <hostname> [client_id]."""
    entries: list[dict[str, str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 4:
            continue
        expiry_raw, mac_raw, ip_addr, hostname = parts[:4]
        try:
            expiry = int(expiry_raw)
        except ValueError:
            continue
        if expiry > 0 and now_epoch is not None and expiry < now_epoch:
            continue
        try:
            mac = normalize_mac(mac_raw)
        except ValueError:
            continue
        if mac == "00:00:00:00:00:00":
            continue
        entries.append(
            {
                "ip": ip_addr,
                "mac": mac,
                "interface": "",
                "hostname": "" if hostname == "*" else hostname,
                "source": "dhcp_dnsmasq",
            }
        )
    return entries


def parse_isc_dhcp_leases(text: str) -> list[dict[str, str]]:
    """Parse ISC dhcpd.leases format, keeping the latest lease block per IP."""
    latest_by_ip: dict[str, dict[str, str] | None] = {}
    for match in _ISC_LEASE_RE.finditer(text):
        ip_addr, body = match.group(1), match.group(2)
        bind_m = _ISC_BINDING_RE.search(body)
        if not bind_m or bind_m.group(1).lower() != "active":
            latest_by_ip[ip_addr] = None
            continue
        mac_m = _ISC_MAC_RE.search(body)
        if not mac_m:
            continue
        try:
            mac = normalize_mac(mac_m.group(1))
        except ValueError:
            continue
        host_m = _ISC_HOST_RE.search(body)
        hostname = host_m.group(1).strip() if host_m else ""
        latest_by_ip[ip_addr] = {
            "ip": ip_addr,
            "mac": mac,
            "interface": "",
            "hostname": hostname,
            "source": "dhcp_isc",
        }
    return [entry for entry in latest_by_ip.values() if entry is not None]


def read_dhcp_leases(
    paths: list[Path],
    now_epoch: int | None = None,
) -> list[dict[str, str]]:
    """Read active DHCP leases from dnsmasq/Pi-hole or ISC dhcpd lease files."""
    if now_epoch is None:
        now_epoch = int(time.time())
    results: list[dict[str, str]] = []
    for path in paths:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not text.strip():
            continue
        low = text.lower()
        if "lease " in low and "hardware ethernet" in low:
            results.extend(parse_isc_dhcp_leases(text))
        else:
            results.extend(parse_dnsmasq_leases(text, now_epoch=now_epoch))
    return results


def probe_lan_subnet_udp(
    cidr: str,
    ips: list[str] | None = None,
    wait_seconds: float = 0.2,
    max_hosts: int = 254,
) -> int:
    """Send unprivileged UDP port-9 packets so the kernel refreshes ARP entries."""
    targets: list[str] = []
    if cidr.strip():
        try:
            net = ipaddress.ip_network(cidr.strip(), strict=False)
            for idx, host in enumerate(net.hosts()):
                if idx >= max_hosts:
                    break
                targets.append(str(host))
        except ValueError:
            pass
    if ips:
        for ip_addr in ips:
            text = str(ip_addr).strip()
            if text and text not in targets:
                targets.append(text)
    if not targets:
        return 0

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sent = 0
    try:
        sock.setblocking(False)
        for ip_addr in targets:
            try:
                sock.sendto(b"\x00", (ip_addr, 9))
                sent += 1
            except OSError:
                continue
    finally:
        sock.close()

    if wait_seconds > 0:
        time.sleep(wait_seconds)
    return sent


def _ip_sort_key(item: dict[str, str]) -> tuple[int, int, str]:
    ip_str = item.get("ip", "")
    try:
        addr = ipaddress.ip_address(ip_str)
        return (0, int(addr), item.get("mac", ""))
    except ValueError:
        return (1, 0, ip_str or item.get("mac", ""))


def discover_lan_devices(
    arp_path: Path = Path("/proc/net/arp"),
    dhcp_leases_paths: list[Path] | None = None,
    interface: str = "",
    probe_cidr: str = "",
    resolve_hostnames: bool = False,
    now_epoch: int | None = None,
) -> list[dict[str, str]]:
    """Combine DHCP leases and /proc/net/arp into a deduplicated device list keyed by MAC."""
    if probe_cidr.strip():
        probe_lan_subnet_udp(probe_cidr)

    by_mac: dict[str, dict[str, str]] = {}

    for lease in read_dhcp_leases(dhcp_leases_paths or [], now_epoch=now_epoch):
        mac = lease["mac"]
        by_mac[mac] = dict(lease)

    for arp in read_proc_net_arp(arp_path=arp_path, interface=interface):
        mac = arp["mac"]
        existing = by_mac.get(mac)
        if existing is None:
            by_mac[mac] = dict(arp)
        else:
            existing["ip"] = arp["ip"] or existing["ip"]
            existing["interface"] = arp["interface"] or existing["interface"]
            if "arp" not in existing["source"]:
                existing["source"] = f"arp+{existing['source']}"

    if resolve_hostnames:
        for entry in by_mac.values():
            if entry["hostname"] or not entry["ip"]:
                continue
            try:
                host, _aliases, _addrs = socket.gethostbyaddr(entry["ip"])
                entry["hostname"] = host
            except OSError:
                continue

    devices = list(by_mac.values())
    devices.sort(key=_ip_sort_key)
    return devices


def merge_presence_intervals(
    intervals: list[tuple[datetime, datetime, str]],
    max_dropout_minutes: int = 5,
) -> list[tuple[datetime, datetime, str]]:
    """Sort and merge overlapping or close intervals from multiple presence sources."""
    valid = [(s, e, lbl) for s, e, lbl in intervals if e > s]
    if not valid:
        return []
    valid.sort(key=lambda item: (item[0], item[1]))
    dropout = timedelta(minutes=max(0, int(max_dropout_minutes)))
    merged: list[tuple[datetime, datetime, str]] = [valid[0]]
    for start, end, label in valid[1:]:
        prev_start, prev_end, prev_label = merged[-1]
        if start <= prev_end + dropout:
            new_end = max(prev_end, end)
            if prev_label and label and label not in prev_label.split("+"):
                new_label = f"{prev_label}+{label}"
            else:
                new_label = prev_label or label
            merged[-1] = (prev_start, new_end, new_label)
        else:
            merged.append((start, end, label))
    return merged


def dispatch_nfc_scan(
    registry: UserRegistry,
    tag_id: str,
    now_local: datetime,
    action: str = "toggle",
    reader: str = "nfc",
    debounce_seconds: int = 30,
) -> dict[str, Any]:
    """Match an NFC tag UID to an enrolled user and record check-in/out/toggle."""
    from .tracker import AttendanceStore

    norm_tag = normalize_tag_id(tag_id)
    matched = None
    for user in registry.list_users(enabled_only=True):
        user_tags = set()
        for raw_t in user.nfc_tags:
            try:
                user_tags.add(normalize_tag_id(raw_t))
            except ValueError:
                continue
        if norm_tag in user_tags:
            matched = user
            break

    if matched is None:
        return {"ok": False, "error": "unknown_tag", "tag_id": norm_tag}

    store = AttendanceStore(registry.user_log_path(matched.user_id))
    label = f"NFC:{(reader or 'nfc').strip()}"
    act = (action or "toggle").strip().lower()

    if act == "checkin":
        rec = store.record_checkin(now_local, ssid=label)
        effective = "checkin"
    elif act == "checkout":
        rec = store.record_checkout(now_local, ssid=label)
        effective = "checkout"
    else:
        effective, rec = store.record_toggle(now_local, ssid=label, debounce_seconds=debounce_seconds)

    return {
        "ok": True,
        "user_id": matched.user_id,
        "display_name": matched.display_name,
        "tag_id": norm_tag,
        "action": effective,
        "date": now_local.date().isoformat(),
        "timestamp": now_local.replace(microsecond=0).isoformat(),
        "open_checkin": rec.get("open_checkin"),
        "sessions": rec.get("sessions", []),
    }


def dispatch_mac_seen(
    registry: UserRegistry,
    mac: str,
    now_local: datetime,
    poll_interval_minutes: int = 1,
    gap_split_minutes: int = 10,
    label_prefix: str = "MAC",
) -> list[str]:
    """Record a presence poll for every enabled user owning the given MAC address."""
    from .tracker import AttendanceStore

    norm_mac = normalize_mac(mac)
    matched_users: list[str] = []
    label = f"{label_prefix}:{norm_mac}"

    for user in registry.list_users(enabled_only=True):
        if user.source not in LAN_MAC_SOURCES:
            continue
        user_macs: set[str] = set()
        for raw_m in user.mac_addresses:
            try:
                user_macs.add(normalize_mac(raw_m))
            except ValueError:
                continue
        if norm_mac in user_macs:
            store = AttendanceStore(registry.user_log_path(user.user_id))
            store.record_poll(
                now_local,
                ssid=label,
                poll_interval_minutes=max(1, int(poll_interval_minutes)),
                gap_split_minutes=max(1, int(gap_split_minutes)),
            )
            matched_users.append(user.user_id)
    return matched_users


class LanPresencePoller:
    """Periodic ARP + DHCP MAC presence scanner."""

    def __init__(
        self,
        cfg: AppConfig,
        registry: UserRegistry,
        arp_path: Path = Path("/proc/net/arp"),
    ) -> None:
        self.cfg = cfg
        self.registry = registry
        self.arp_path = arp_path
        self.tz = ZoneInfo(cfg.scheduler.timezone)

    def poll_once(self, now_local: datetime | None = None, probe: bool = True) -> dict[str, list[str]]:
        users = [
            u
            for u in self.registry.list_users(enabled_only=True)
            if u.source in ("lan_mac", "multi") and u.mac_addresses
        ]
        if not users:
            return {}

        if now_local is None:
            now_local = datetime.now(self.tz).replace(tzinfo=None)

        probe_cidr = self.cfg.presence.lan_probe_cidr if probe else ""
        devices = discover_lan_devices(
            arp_path=self.arp_path,
            dhcp_leases_paths=list(self.cfg.presence.dhcp_leases_paths),
            interface=self.cfg.presence.lan_interface,
            probe_cidr=probe_cidr,
            resolve_hostnames=False,
        )
        seen_macs = {d["mac"] for d in devices}
        if not seen_macs:
            return {}

        from .tracker import AttendanceStore

        poll_minutes = max(1, round(self.cfg.presence.lan_poll_interval_seconds / 60))
        gap_split = max(self.cfg.wifi.gap_split_minutes, poll_minutes * 3)

        matched: dict[str, list[str]] = {}
        for user in users:
            hits: list[str] = []
            for raw_m in user.mac_addresses:
                try:
                    norm = normalize_mac(raw_m)
                except ValueError:
                    continue
                if norm in seen_macs:
                    hits.append(norm)
            if hits:
                store = AttendanceStore(self.registry.user_log_path(user.user_id))
                store.record_poll(
                    now_local,
                    ssid=f"MAC:{hits[0]}",
                    poll_interval_minutes=poll_minutes,
                    gap_split_minutes=gap_split,
                )
                matched[user.user_id] = hits
        return matched

    def run(self, stop_event: threading.Event) -> None:
        interval = max(15, int(self.cfg.presence.lan_poll_interval_seconds))
        print(
            f"[LAN] MAC presence poller spuštěn (interval={interval} s, "
            f"probe={self.cfg.presence.lan_probe_cidr or 'pasivní'}).",
            flush=True,
        )
        while not stop_event.is_set():
            try:
                hits = self.poll_once()
                if hits:
                    summary = ", ".join(f"{uid} ({len(macs)} MAC)" for uid, macs in sorted(hits.items()))
                    print(f"[LAN] Zaznamenána přítomnost: {summary}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[LAN] Chyba při skenování ARP/DHCP: {exc}", flush=True)
            stop_event.wait(interval)
