"""GVCP register access and a static subset of GenICam device descriptions."""

from __future__ import annotations

import io
import math
import operator
import re
import socket
import struct
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, replace

REG_CONTROL = 0x0A00
REG_STREAM_PORT = 0x0D00
REG_STREAM_PACKET_SIZE = 0x0D04
REG_STREAM_IP = 0x0D18

_GVCP_PORT = 3956
_READ_REGISTER = 0x0080
_WRITE_REGISTER = 0x0082
_READ_MEMORY = 0x0084
_XML_URL_ADDRESS = 0x0200
_MEMORY_CHUNK = 512
_MAX_DESCRIPTOR_BYTES = 1024 * 1024
_MAX_XML_BYTES = 4 * 1024 * 1024
_MEMORY_DEADLINE_S = 10.0


class GvcpError(RuntimeError):
    """The selected camera rejected a GVCP request or sent an invalid response."""


class GvcpClient:
    """A GVCP command socket bound to the selected local IPv4 address."""

    def __init__(self, camera_ip: str, local_ip: str, *, timeout_s: float = 0.5) -> None:
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("GVCP timeout must be positive and finite.")
        self._timeout_s = timeout_s
        self._request_id = 0
        self._lock = threading.Lock()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._socket.bind((local_ip, 0))
            self._socket.connect((camera_ip, _GVCP_PORT))
        except OSError:
            self._socket.close()
            raise

    def _exchange(self, command: int, payload: bytes, ack_size: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        self._request_id = self._request_id % 0xFFFF + 1
        request = struct.pack("!BBHHH", 0x42, 0x01, command, len(payload), self._request_id)
        self._socket.settimeout(timeout)
        self._socket.send(request + payload)
        while (remaining := deadline - time.monotonic()) > 0:
            self._socket.settimeout(remaining)
            try:
                reply = self._socket.recv(65536)
            except TimeoutError:
                break
            if len(reply) < 8:
                continue
            status, ack, length, request_id = struct.unpack_from("!HHHH", reply)
            if request_id != self._request_id or ack != command + 1:
                continue
            if length != len(reply) - 8:
                raise GvcpError(f"Invalid GVCP ACK length for command 0x{command:04X}.")
            if status != 0:
                raise GvcpError(f"GVCP command 0x{command:04X} rejected (status 0x{status:04X}).")
            if length != ack_size:
                raise GvcpError(f"Unexpected GVCP ACK payload length for command 0x{command:04X}.")
            return reply[8:]
        raise TimeoutError(f"No GVCP ACK for command 0x{command:04X}.")

    def read_register(self, address: int) -> int:
        with self._lock:
            reply = self._exchange(_READ_REGISTER, struct.pack("!I", address), 4, self._timeout_s)
        return struct.unpack("!I", reply)[0]

    def write_register(self, address: int, value: int) -> None:
        with self._lock:
            self._exchange(_WRITE_REGISTER, struct.pack("!II", address, value), 4, self._timeout_s)

    def read_memory(self, address: int, length: int) -> bytes:
        padded_length = (length + 3) // 4 * 4
        if (
            address < 0
            or address % 4
            or not 0 <= length <= _MAX_DESCRIPTOR_BYTES
            or address + padded_length > 2**32
        ):
            raise ValueError("Invalid GVCP memory address or length.")
        data = bytearray()
        with self._lock:
            deadline = time.monotonic() + _MEMORY_DEADLINE_S
            for offset in range(0, padded_length, _MEMORY_CHUNK):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("GVCP memory transfer timed out.")
                count = min(_MEMORY_CHUNK, padded_length - offset)
                block_address = address + offset
                request = struct.pack("!IHH", block_address, 0, count)
                reply = self._exchange(
                    _READ_MEMORY, request, 4 + count, min(remaining, self._timeout_s)
                )
                if struct.unpack_from("!I", reply)[0] != block_address:
                    raise GvcpError("GVCP memory reply address does not match the request.")
                data.extend(reply[4:])
        return bytes(data[:length])

    def close(self) -> None:
        with self._lock:
            self._socket.close()


def _read_descriptor(client: GvcpClient) -> bytes:
    url = client.read_memory(_XML_URL_ADDRESS, _MEMORY_CHUNK).split(b"\0", 1)[0]
    match = re.fullmatch(rb"Local:[^;]+;([0-9a-f]+);([0-9a-f]+)", url.strip(), re.IGNORECASE)
    if match is None:
        raise ValueError("The camera does not provide a local GenICam descriptor.")
    address, length = (int(field, 16) for field in match.groups())
    if not 0 < length <= _MAX_DESCRIPTOR_BYTES:
        raise ValueError("The camera's GenICam descriptor exceeds the supported size.")
    descriptor = client.read_memory(address, length)
    if not descriptor.startswith(b"PK\x03\x04"):
        return descriptor

    with zipfile.ZipFile(io.BytesIO(descriptor)) as archive:
        xml_members = [
            entry for entry in archive.infolist() if entry.filename.lower().endswith(".xml")
        ]
        if len(xml_members) != 1 or xml_members[0].file_size > _MAX_XML_BYTES:
            raise ValueError("Expected one GenICam XML file within the descriptor size limit.")
        with archive.open(xml_members[0]) as xml:
            data = xml.read(_MAX_XML_BYTES + 1)
    if len(data) > _MAX_XML_BYTES:
        raise ValueError("The camera's GenICam XML exceeds the supported size.")
    return data


_OPERATORS = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}
_FORMULA = re.compile(
    r"(FROM|TO)(?:\s*([-+*/])\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?))?"
)
_VALUE_TYPES = {"Integer", "Float", "Enumeration", "Boolean", "Command", "Converter"}
_REGISTER_TYPES = {"IntReg", "FloatReg"}
_EXPRESSION_TYPES = {"IntSwissKnife", "SwissKnife"}
_GUARD_EXPECTATIONS = {"pIsImplemented": True, "pIsAvailable": True, "pIsLocked": False}
_EQUALITY = re.compile(r"([a-zA-Z_][a-zA-Z_0-9]*)\s*=\s*([+-]?(?:0[xX][0-9a-fA-F]+|[0-9]+))")
_Number = int | float


def _formula(expression: str, variable: str) -> Callable[[_Number], _Number]:
    match = _FORMULA.fullmatch(expression.strip())
    if match is None or match[1] != variable:
        raise ValueError("Unsupported GenICam conversion formula.")
    if match[2] is None:
        return lambda value: value
    op, operand = _OPERATORS[match[2]], float(match[3])
    if not math.isfinite(operand) or (op is operator.truediv and operand == 0):
        raise ValueError("Invalid numeric operand in GenICam conversion formula.")
    return lambda value: op(value, operand)


def _integer(text: str) -> int:
    return int(text, 16 if text.lower().lstrip("+-").startswith("0x") else 10)


@dataclass(frozen=True, slots=True)
class _Feature:
    address: int
    encoding: struct.Struct
    readable: bool
    writable: bool
    command_value: int | None
    decode: tuple[Callable[[_Number], _Number], ...]
    encode: tuple[Callable[[_Number], _Number], ...]
    boolean_values: tuple[int, int] | None
    minimum: float | None
    maximum: float | None
    write_guards: tuple[tuple[str, bool], ...]
    minimum_source: str
    maximum_source: str
    enum_values: dict[str, int] | None


def _register_chain(node: ET.Element, nodes: dict[str, ET.Element]) -> list[ET.Element]:
    chain = [node]
    while node.tag in _VALUE_TYPES:
        if len(node.findall("pValue")) != 1:
            raise ValueError("Expected one GenICam value reference.")
        target = node.findtext("pValue", "").strip()
        following = nodes.get(target)
        if following is None or following in chain or len(chain) >= 16:
            raise ValueError("The GenICam feature has no static register path.")
        chain.append(following)
        node = following
    return chain


def _enum_values(node: ET.Element) -> dict[str, int] | None:
    if node.tag != "Enumeration":
        return None
    values = {}
    for entry in node.findall("EnumEntry"):
        name = entry.get("Name")
        if not name or any(entry.find(guard) is not None for guard in _GUARD_EXPECTATIONS):
            continue
        try:
            values[name] = _integer(entry.findtext("Value", "").strip())
        except ValueError:
            continue
    return values


def _resolve_feature(node: ET.Element, nodes: dict[str, ET.Element]) -> _Feature:
    chain = _register_chain(node, nodes)
    register = chain[-1]
    addresses = register.findall("Address")
    if (
        register.tag not in _REGISTER_TYPES
        or len(addresses) != 1
        or register.findtext("Length", "").strip() != "4"
        or any(register.find(tag) is not None for tag in ("pAddress", "pIndex", "pLength"))
    ):
        raise ValueError("Unsupported GenICam register type or address.")
    address = _integer(register.findtext("Address", "").strip())
    endian = {"BigEndian": ">", "LittleEndian": "<"}.get(register.findtext("Endianess", "").strip())
    if not 0 <= address <= 0xFFFFFFFC or address % 4 or endian is None:
        raise ValueError("Unsupported GenICam register alignment or byte order.")

    access = [
        part.findtext(tag, "").strip()
        for part in chain
        for tag in ("AccessMode", "ImposedAccessMode")
        if part.find(tag) is not None
    ]
    readable = all(mode in {"RO", "RW"} for mode in access)
    writable = all(mode in {"WO", "RW"} for mode in access)
    if register.tag == "FloatReg":
        data_type = "f"
    else:
        data_type = "i" if register.findtext("Sign", "").strip() == "Signed" else "I"

    converters = [part for part in chain if part.tag == "Converter"]
    decode = tuple(
        _formula(part.findtext("FormulaTo", ""), "FROM") for part in reversed(converters)
    )
    encode = tuple(_formula(part.findtext("FormulaFrom", ""), "TO") for part in converters)
    command_value = None
    if node.tag == "Command":
        command_value = _integer(node.findtext("CommandValue", "").strip())
    boolean_values = None
    if node.tag == "Boolean":
        boolean_values = (
            _integer(node.findtext("OffValue", "0").strip()),
            _integer(node.findtext("OnValue", "1").strip()),
        )
    minimum = node.findtext("Min")
    maximum = node.findtext("Max")
    write_guards = tuple(
        ((guard.text or "").strip(), expected)
        for part in chain
        for tag, expected in _GUARD_EXPECTATIONS.items()
        for guard in part.findall(tag)
    )
    return _Feature(
        address=address,
        encoding=struct.Struct(endian + data_type),
        readable=readable,
        writable=writable,
        command_value=command_value,
        decode=decode,
        encode=encode,
        boolean_values=boolean_values,
        minimum=float(minimum) if minimum is not None else None,
        maximum=float(maximum) if maximum is not None else None,
        write_guards=write_guards,
        minimum_source=node.findtext("pMin", "").strip(),
        maximum_source=node.findtext("pMax", "").strip(),
        enum_values=_enum_values(node),
    )


def _resolve_expression(
    node: ET.Element,
    nodes: dict[str, ET.Element],
    features: dict[str, _Feature],
) -> _Feature | None:
    """Resolve one fixed register variable, optionally compared with an integer literal."""
    variables = node.findall("pVariable")
    formulas = node.findall("Formula")
    if len(variables) != 1 or len(formulas) != 1:
        return None
    if any(
        node.findtext(tag, "RO").strip() not in {"RO", "RW"}
        for tag in ("AccessMode", "ImposedAccessMode")
    ):
        return None
    variable = variables[0].get("Name")
    source = (variables[0].text or "").strip()
    register = nodes.get(source)
    feature = features.get(source)
    if not variable or register is None or feature is None or not feature.readable:
        return None
    if register.tag not in _REGISTER_TYPES:
        return None
    if node.tag == "IntSwissKnife" and register.tag != "IntReg":
        return None

    formula = (formulas[0].text or "").strip()
    if formula.startswith("(") and formula.endswith(")"):
        formula = formula[1:-1].strip()
    if formula == variable:
        return replace(feature, writable=False)
    match = _EQUALITY.fullmatch(formula)
    if node.tag != "IntSwissKnife" or match is None or match[1] != variable:
        return None
    try:
        expected = _integer(match[2])
    except ValueError:
        return None
    return replace(feature, writable=False, decode=(lambda value: int(value == expected),))


class GenicamFeatures:
    """Operations for named features backed by supported camera registers."""

    def __init__(self, client: GvcpClient, features: dict[str, _Feature]) -> None:
        self._client = client
        self._features = features

    def __contains__(self, name: str) -> bool:
        return name in self._features

    def can_read(self, name: str) -> bool:
        feature = self._features.get(name)
        return feature is not None and feature.readable and feature.command_value is None

    def selection_value(self, name: str, label: str) -> int | None:
        """Return a statically declared integer enumeration value for the exact label."""
        feature = self._features.get(name)
        return (
            feature.enum_values.get(label) if feature is not None and feature.enum_values else None
        )

    def can_write(self, name: str) -> bool:
        feature = self._features.get(name)
        return (
            feature is not None
            and feature.writable
            and feature.command_value is None
            and self._can_check_guards(feature)
        )

    def _can_check_guards(self, feature: _Feature) -> bool:
        return all(self.can_read(guard) for guard, _ in feature.write_guards)

    def read(self, name: str) -> int | float | bool:
        feature = self._features[name]
        if not feature.readable or feature.command_value is not None:
            raise ValueError(f"GenICam feature {name!r} is not readable.")
        encoded = self._client.read_register(feature.address).to_bytes(4, "big")
        value = feature.encoding.unpack(encoded)[0]
        for convert in feature.decode:
            value = convert(value)
        if feature.boolean_values:
            return value == feature.boolean_values[1]
        return value

    def _write_value(self, name: str, feature: _Feature, value: _Number) -> None:
        if not feature.writable:
            raise ValueError(f"GenICam feature {name!r} is read-only.")
        if not self._can_check_guards(feature):
            raise ValueError(f"GenICam feature {name!r} has an unsupported write access condition.")
        if any(bool(self.read(guard)) != expected for guard, expected in feature.write_guards):
            raise ValueError(f"GenICam feature {name!r} is locked or unavailable.")
        range_error = (
            f"Requested value {value} is outside the supported range for GenICam feature {name!r}."
        )
        if not math.isfinite(value):
            raise ValueError(f"{range_error} A finite value is required.")
        limits = (
            ("minimum", feature.minimum, feature.minimum_source, operator.lt),
            ("maximum", feature.maximum, feature.maximum_source, operator.gt),
        )
        for label, limit, _, violates in limits:
            if limit is not None and violates(value, limit):
                raise ValueError(f"{range_error} {label.capitalize()} supported value is {limit}.")
        for label, _, source, violates in limits:
            if source and self.can_read(source):
                limit = self.read(source)
                if not math.isfinite(limit):
                    raise ValueError(f"{range_error} The camera reported a non-finite {label}.")
                if violates(value, limit):
                    raise ValueError(
                        f"{range_error} {label.capitalize()} supported value is {limit}."
                    )
        for convert in feature.encode:
            value = convert(value)
        try:
            if not math.isfinite(value):
                raise ValueError("Non-finite register value.")
            if feature.encoding.format[-1] != "f":
                if value != int(value):
                    raise ValueError("Expected an integer register value.")
                value = int(value)
            encoded = feature.encoding.pack(value)
        except (OverflowError, struct.error, ValueError) as exc:
            raise ValueError(f"Value cannot be encoded for GenICam feature {name!r}.") from exc
        self._client.write_register(feature.address, int.from_bytes(encoded, "big"))

    def write(self, name: str, value: _Number) -> None:
        feature = self._features[name]
        if feature.command_value is not None:
            raise ValueError(f"Use execute() for GenICam command {name!r}.")
        if feature.boolean_values:
            if value not in (0, 1):
                raise ValueError(f"GenICam feature {name!r} requires a Boolean value.")
            value = feature.boolean_values[int(value)]
        self._write_value(name, feature, value)

    def execute(self, name: str) -> None:
        feature = self._features[name]
        if feature.command_value is None:
            raise ValueError(f"GenICam feature {name!r} is not a command.")
        self._write_value(name, feature, feature.command_value)


def load_features(client: GvcpClient) -> GenicamFeatures:
    """Download and resolve the device's GenICam descriptor without an SDK."""
    xml = _read_descriptor(client).decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.IGNORECASE):
        raise ValueError("GenICam XML declarations for DTDs and entities are unsupported.")
    root = ET.fromstring(xml)
    nodes: dict[str, ET.Element] = {}
    duplicates = set()
    for element in root.iter():
        element.tag = element.tag.rpartition("}")[-1]
        name = element.get("Name")
        if name and element.tag in _VALUE_TYPES | _REGISTER_TYPES | _EXPRESSION_TYPES:
            if name in nodes:
                duplicates.add(name)
            nodes[name] = element
    for name in duplicates:
        del nodes[name]

    features = {}
    for name, node in nodes.items():
        if node.tag in _EXPRESSION_TYPES:
            continue
        try:
            features[name] = _resolve_feature(node, nodes)
        except ValueError:
            continue
    for name, node in nodes.items():
        if node.tag in _EXPRESSION_TYPES:
            expression = _resolve_expression(node, nodes, features)
            if expression is not None:
                features[name] = expression
    return GenicamFeatures(client, features)
