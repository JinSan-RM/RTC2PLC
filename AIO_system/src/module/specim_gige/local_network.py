from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
import subprocess


AUTO_VALUE_TOKENS = {"auto", "local", "local-ip", "local_ipv4", "local-ipv4", "auto-local-ip"}


@dataclass(frozen=True, slots=True)
class LocalNetworkAdapter:
    name: str
    description: str | None
    ipv4_addresses: tuple[str, ...]
    media_connected: bool
    is_wireless: bool
    raw_header: str

    @property
    def is_wired_ethernet(self) -> bool:
        return not self.is_wireless and self.raw_header.casefold().startswith((
            "ethernet adapter ", "이더넷 어댑터 ",
        ))

    def preferred_ipv4(self, *, prefer_link_local: bool = True) -> str | None:
        if not self.ipv4_addresses:
            return None
        if prefer_link_local:
            for value in self.ipv4_addresses:
                if is_link_local_ipv4(value):
                    return value
        return self.ipv4_addresses[0]

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "description": self.description,
            "ipv4_addresses": list(self.ipv4_addresses),
            "media_connected": self.media_connected,
            "is_wireless": self.is_wireless,
            "raw_header": self.raw_header,
        }


def normalize_mac_address(value: object) -> str:
    compact = "".join(ch for ch in str(value or "") if ch.isalnum()).lower()
    if len(compact) != 12:
        return compact
    return "-".join(compact[index : index + 2] for index in range(0, 12, 2)).upper()


def list_local_network_adapters(*, timeout_seconds: float = 10.0) -> list[LocalNetworkAdapter]:
    output = subprocess.check_output(
        ["ipconfig", "/all"],
        stderr=subprocess.STDOUT,
        timeout=float(timeout_seconds),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # ipconfig can use the Windows OEM code page even in Python UTF-8 mode.
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError:
        encoding = "cp949" if "어댑터".encode("cp949") in output else "oem"
        text = output.decode(encoding, errors="replace")
    return parse_ipconfig_all(text)


def parse_ipconfig_all(output: str) -> list[LocalNetworkAdapter]:
    sections: list[tuple[str, list[str]]] = []
    current_header: str | None = None
    current_lines: list[str] = []
    for raw_line in str(output or "").splitlines():
        line = raw_line.rstrip()
        if _is_adapter_header(line):
            if current_header is not None:
                sections.append((current_header, current_lines))
            current_header = line.strip()
            current_lines = []
            continue
        if current_header is not None:
            current_lines.append(line)
    if current_header is not None:
        sections.append((current_header, current_lines))

    adapters: list[LocalNetworkAdapter] = []
    for header, lines in sections:
        name = _adapter_name_from_header(header)
        if not name:
            continue
        is_wireless = _is_wireless_header(header)
        disconnected = any(_is_disconnected_line(line) for line in lines)
        description = _extract_description(lines)
        ipv4_addresses = tuple(_extract_ipv4_addresses(lines))
        media_connected = bool(ipv4_addresses) and not disconnected
        adapters.append(
            LocalNetworkAdapter(
                name=name,
                description=description,
                ipv4_addresses=ipv4_addresses,
                media_connected=media_connected,
                is_wireless=is_wireless,
                raw_header=header.strip().rstrip(":"),
            )
        )
    return adapters


def is_link_local_ipv4(value: str) -> bool:
    try:
        return ipaddress.IPv4Address(str(value)).is_link_local
    except ipaddress.AddressValueError:
        return False


def _is_adapter_header(line: str) -> bool:
    text = line.strip()
    if not text or not text.endswith(":"):
        return False
    if line[:1].isspace():
        return False
    lowered = text.lower()
    return "adapter" in lowered or "어댑터" in text


def _adapter_name_from_header(header: str) -> str:
    text = header.strip().rstrip(":").strip()
    prefixes = (
        "Ethernet adapter ",
        "Wireless LAN adapter ",
        "Tunnel adapter ",
        "Unknown adapter ",
        "이더넷 어댑터 ",
        "무선 LAN 어댑터 ",
        "터널 어댑터 ",
    )
    for prefix in prefixes:
        if text.lower().startswith(prefix.lower()):
            return text[len(prefix):].strip() or text
    return text


def _is_wireless_header(header: str) -> bool:
    lowered = header.lower()
    return "wireless" in lowered or "wi-fi" in lowered or "wifi" in lowered or "무선" in header


def _is_disconnected_line(line: str) -> bool:
    lowered = line.lower()
    return "media disconnected" in lowered or "미디어 연결 끊김" in line or "연결 끊김" in line


def _extract_description(lines: list[str]) -> str | None:
    for line in lines:
        lowered = line.lower()
        if "description" not in lowered and "설명" not in line:
            continue
        value = _value_after_colon(line)
        if value:
            return value
    return None


def _extract_ipv4_addresses(lines: list[str]) -> list[str]:
    values: list[str] = []
    for line in lines:
        if "ipv4" not in line.lower():
            continue
        for match in re.findall(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", line):
            try:
                parsed = ipaddress.IPv4Address(match)
            except ipaddress.AddressValueError:
                continue
            if parsed.is_loopback or parsed.is_unspecified:
                continue
            text = str(parsed)
            if text not in values:
                values.append(text)
    return values


def _value_after_colon(line: str) -> str:
    if ":" not in line:
        return ""
    return line.split(":", 1)[1].strip()
