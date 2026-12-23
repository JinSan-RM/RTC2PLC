import socket
import struct
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.module.specim_gige import gige_discovery
from src.module.specim_gige.gige_discovery import discover_gige_devices, parse_discovery_ack
from src.module.specim_gige.local_network import LocalNetworkAdapter


def _discovery_ack(subnet_mask='255.255.0.0'):
    payload = bytearray(248)
    payload[10:16] = bytes.fromhex('020000000017')
    payload[36:40] = socket.inet_aton('192.0.2.17')
    payload[52:56] = socket.inet_aton(subnet_mask)
    payload[72:78] = b'Specim'
    payload[104:110] = b'FX10e\0'
    payload[216:225] = b'TEST-0001'
    return struct.pack('!HHHH', 0, 3, 248, 1) + payload


def test_discovery_reports_camera_address_instead_of_host_address():
    device = parse_discovery_ack(
        _discovery_ack(), interface_name='Ethernet 3', local_ip='198.51.100.4',
    )
    assert device.ip_address == '192.0.2.17'
    assert device.mac_address == '02-00-00-00-00-17'
    assert device.model == 'FX10e'
    assert device.serial_number == 'TEST-0001'
    assert device.local_ip == '198.51.100.4'
    assert not device.same_subnet


@pytest.mark.parametrize('subnet_mask', ['255.0.255.0', '0.0.0.255'])
def test_invalid_subnet_mask_does_not_mark_device_reachable(subnet_mask):
    device = parse_discovery_ack(
        _discovery_ack(subnet_mask), interface_name='Ethernet 3', local_ip='192.0.2.16',
    )
    assert device is not None
    assert not device.same_subnet


@pytest.mark.parametrize('raw', [b'', bytes(8), struct.pack('!HHHH', 0, 3, 248, 1) + bytes(24)])
def test_invalid_discovery_reply_is_ignored(raw):
    assert parse_discovery_ack(raw, interface_name='Ethernet', local_ip='192.168.144.1') is None


def test_auto_interface_scans_connected_wired_nic(monkeypatch):
    bound = []
    class Socket:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def setsockopt(self, *args): pass
        def bind(self, address): bound.append(address)
        def settimeout(self, value): pass
        def sendto(self, packet, address): pass
    monkeypatch.setattr('src.module.specim_gige.gige_discovery.list_local_network_adapters', lambda **kwargs: [
        _adapter('Ethernet 3', '192.168.144.1'),
        _adapter('Wi-Fi', '192.168.0.13', wireless=True, header='Wireless LAN adapter Wi-Fi'),
        _adapter('VPN', '100.64.0.2', header='Unknown adapter VPN'),
    ])
    monkeypatch.setattr('src.module.specim_gige.gige_discovery.socket.socket', lambda *args: Socket())
    discover_gige_devices(interface_name='auto', timeout_s=0)
    assert bound == [('192.168.144.1', 0)]


@pytest.mark.parametrize('local_ips', [
    ('198.51.100.4', '192.0.2.16'), ('192.0.2.16', '198.51.100.4'),
])
def test_duplicate_device_prefers_address_in_camera_subnet(monkeypatch, local_ips):
    class Socket:
        reply = _discovery_ack()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def setsockopt(self, *args):
            pass

        def bind(self, address):
            assert address[0] in local_ips

        def settimeout(self, timeout):
            pass

        def sendto(self, packet, address):
            pass

        def recvfrom(self, size):
            if self.reply is None:
                raise OSError('Adapter closed after the discovery reply')
            reply, self.reply = self.reply, None
            return reply, ('192.0.2.17', 3956)

    adapters = [LocalNetworkAdapter(
        'Ethernet 3', 'USB Ethernet', local_ips, True, False, 'Ethernet adapter Ethernet 3',
    )]
    monkeypatch.setattr(
        'src.module.specim_gige.gige_discovery.list_local_network_adapters', lambda **kwargs: adapters,
    )
    monkeypatch.setattr('src.module.specim_gige.gige_discovery.socket.socket', lambda *args: Socket())
    devices = discover_gige_devices()

    assert len(devices) == 1
    assert devices[0].local_ip == '192.0.2.16'
    assert devices[0].same_subnet


def _adapter(name, ip='192.0.2.16', *, connected=True, wireless=False, header=None):
    return LocalNetworkAdapter(
        name, None, (ip,) if ip else (), connected, wireless, header or f'Ethernet adapter {name}',
    )


def test_picker_lists_only_connected_wired_ipv4_interfaces(monkeypatch):
    camera_nic = _adapter('Ethernet 4', '169.254.209.1')
    monkeypatch.setattr(gige_discovery, 'list_local_network_adapters', lambda **kwargs: [
        _adapter('Wi-Fi', wireless=True),
        _adapter('Disconnected', connected=False),
        _adapter('No IPv4', ip=None),
        _adapter('VPN', header='Unknown adapter VPN'),
        camera_nic,
    ])

    assert gige_discovery.list_gige_interfaces() == [camera_nic]


@pytest.mark.parametrize(('manufacturer', 'model', 'expected'), [
    ('Specim', 'FX10e', 'fx10plus'),
    ('SPECIM Spectral Imaging', 'Specim FX10e_plus', 'fx10plus'),
    ('Specim', 'specim FX-17_E', 'fx17e'),
    ('Specim', 'FX50e', None),
    ('Specim', 'FX17ex', None),
    ('Other vendor', 'FX17e', None),
])
def test_picker_marks_only_raw_provider_models_selectable(manufacturer, model, expected):
    device = parse_discovery_ack(
        _discovery_ack(), interface_name='Ethernet 3', local_ip='192.0.2.16',
    )
    device = replace(device, manufacturer=manufacturer, model=model)
    assert gige_discovery.specim_fx_camera_model(device) == expected


def test_picker_filters_fx_families_and_retains_off_subnet_cameras(monkeypatch):
    device = parse_discovery_ack(
        _discovery_ack(), interface_name='Ethernet 3', local_ip='198.51.100.4',
    )
    fx50 = replace(device, model='Specim FX50e', mac_address='02-00-00-00-00-50')
    fx17 = replace(device, model='Specim FX17e', mac_address='02-00-00-00-00-17')
    results = [
        fx50, fx17, replace(fx17, manufacturer='Other vendor'),
        replace(device, model='Specim IQ'), replace(device, model='AFx17'),
    ]
    monkeypatch.setattr(gige_discovery, 'discover_gige_devices', lambda **kwargs: results)

    assert gige_discovery.discover_specim_fx_cameras() == [fx17, fx50]
    assert not fx17.same_subnet and not fx50.same_subnet


@pytest.mark.parametrize(('requested', 'expected'), [
    ('etHernEt 4', [('192.0.2.4', 0)]),
    ('Removed NIC', []),
    ('auto', [('192.0.2.3', 0), ('192.0.2.4', 0)]),
])
def test_picker_search_uses_exact_interface_when_specified(monkeypatch, requested, expected):
    bound = []

    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def setsockopt(self, *args):
            pass

        def bind(self, address):
            bound.append(address)

        def settimeout(self, timeout):
            pass

        def sendto(self, packet, address):
            raise OSError('No reply available on fake socket')

    monkeypatch.setattr(gige_discovery, 'list_local_network_adapters', lambda **kwargs: [
        _adapter('Ethernet 3', '192.0.2.3'), _adapter('Ethernet 4', '192.0.2.4'),
        _adapter('Wi-Fi', wireless=True),
    ])
    monkeypatch.setattr(gige_discovery.socket, 'socket', lambda *args: Socket())
    assert gige_discovery.discover_specim_fx_cameras(interface_name=requested) == []
    assert bound == expected
