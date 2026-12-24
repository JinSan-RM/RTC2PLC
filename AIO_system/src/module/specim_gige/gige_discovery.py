"""Read-only GigE Vision discovery, including devices outside the host subnet."""
from __future__ import annotations

import ipaddress
import re
import socket
import struct
import time
from dataclasses import dataclass

from .local_network import (
    AUTO_VALUE_TOKENS,
    LocalNetworkAdapter,
    list_local_network_adapters,
    normalize_mac_address,
)

_FX_MODEL = re.compile(r"fx[0-9]+[a-z0-9]*\+?")
_SUPPORTED_FX_MODELS = {
    "fx10plus": {"fx10", "fx10e", "fx10+", "fx10e+", "fx10plus", "fx10eplus"},
    "fx17e": {"fx17", "fx17e"},
}


@dataclass(frozen=True, slots=True)
class GigEDevice:
    ip_address: str
    subnet_mask: str
    mac_address: str
    manufacturer: str
    model: str
    serial_number: str
    interface_name: str
    local_ip: str

    @property
    def same_subnet(self) -> bool:
        try:
            local = ipaddress.IPv4Address(self.local_ip)
            network = ipaddress.IPv4Network(f'{self.ip_address}/{self.subnet_mask}', strict=False)
        except ValueError:
            return False
        # IPv4Network also accepts inverse masks, which are invalid in a discovery ACK.
        return str(network.netmask) == self.subnet_mask and local in network


def parse_discovery_ack(raw: bytes, *, interface_name: str, local_ip: str) -> GigEDevice | None:
    if len(raw) < 256:
        return None
    status, command, length, request_id = struct.unpack('!HHHH', raw[:8])
    if status != 0 or command != 3 or length < 248 or len(raw) < 8 + length or request_id != 1:
        return None
    payload = raw[8:]

    def field(offset: int, length: int) -> str:
        value = payload[offset:offset + length].split(b'\0', 1)[0]
        return value.decode('ascii', errors='replace').strip()

    address = socket.inet_ntoa(payload[36:40])
    if not ipaddress.IPv4Address(address).is_unspecified:
        return GigEDevice(
            ip_address=address, subnet_mask=socket.inet_ntoa(payload[52:56]),
            mac_address=normalize_mac_address(payload[10:16].hex()),
            manufacturer=field(72, 32), model=field(104, 32), serial_number=field(216, 16),
            interface_name=interface_name, local_ip=local_ip,
        )
    return None


def list_gige_interfaces() -> list[LocalNetworkAdapter]:
    """List connected wired Ethernet adapters with at least one IPv4 address."""
    return [
        adapter
        for adapter in list_local_network_adapters(timeout_seconds=5.0)
        if adapter.media_connected and adapter.is_wired_ethernet and adapter.ipv4_addresses
    ]


def discover_gige_devices(
    *, interface_name: str | None = None, timeout_s: float = 1.0,
) -> list[GigEDevice]:
    if interface_name and interface_name.strip().lower() in AUTO_VALUE_TOKENS:
        interface_name = None
    devices: dict[tuple[str, str], GigEDevice] = {}
    for adapter in list_gige_interfaces():
        if interface_name and adapter.name.casefold() != interface_name.casefold():
            continue
        for local_ip in adapter.ipv4_addresses:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.bind((local_ip, 0))
                    sock.settimeout(min(0.2, max(0.01, timeout_s)))
                    request = struct.pack('!BBHHH', 0x42, 0x11, 2, 0, 1)
                    sock.sendto(request, ('255.255.255.255', 3956))
                    deadline = time.monotonic() + timeout_s
                    while time.monotonic() < deadline:
                        try:
                            raw, _sender = sock.recvfrom(4096)
                        except socket.timeout:
                            continue
                        device = parse_discovery_ack(
                            raw, interface_name=adapter.name, local_ip=local_ip,
                        )
                        if device:
                            key = (device.mac_address, device.interface_name)
                            previous = devices.get(key)
                            if previous is None or device.same_subnet or not previous.same_subnet:
                                devices[key] = device
            except OSError:
                continue
    return list(devices.values())


def _specim_fx_identity(device: GigEDevice) -> str:
    if not device.manufacturer.casefold().startswith("specim"):
        return ""
    return re.sub(r"[\s_-]+", "", device.model.casefold()).removeprefix("specim")


def specim_fx_camera_model(device: GigEDevice) -> str | None:
    """Return the direct provider's model key when this device can be selected."""
    identity = _specim_fx_identity(device)
    return next(
        (model for model, aliases in _SUPPORTED_FX_MODELS.items() if identity in aliases), None,
    )


def discover_specim_fx_cameras(*, interface_name: str | None = None) -> list[GigEDevice]:
    """Find Specim FX families, including unsupported models and off-subnet devices."""
    devices = discover_gige_devices(interface_name=interface_name)
    return sorted(
        (device for device in devices if _FX_MODEL.fullmatch(_specim_fx_identity(device))),
        key=lambda device: (
            device.interface_name.casefold(), device.model.casefold(),
            device.serial_number.casefold(), device.mac_address, device.ip_address,
        ),
    )
