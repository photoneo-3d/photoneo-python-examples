#!/usr/bin/env python3
import argparse
import contextlib
import random
import socket
import struct
import sys
import textwrap
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Tuple, Union

DISCOVERY_TIME = 1.1  # seconds


class Error(Exception):
    pass


class Gvcp:
    PORT: int = 3956

    ACK_REQUIRED: int = 0b00000001
    ALLOW_DISCOVERY_BROADCAST_ACK: int = 0b00010000

    MAGIC = 0x42
    DISCOVERY_CMD = 0x0002
    DISCOVERY_ACK = 0x0003
    FORCEIP_CMD = 0x0004
    FORCEIP_ACK = 0x0005
    READREG_CMD = 0x0080
    READREG_ACK = 0x0081
    WRITEREG_CMD = 0x0082
    WRITEREG_ACK = 0x0083
    READMEM_CMD = 0x0084
    READMEM_ACK = 0x0085
    WRITEMEM_CMD = 0x0086
    WRITEMEM_ACK = 0x0087

    GEV_STATUS_SUCCESS = 0x0000
    STATUS_NAMES = {
        0x0000: "SUCCESS",
        0x0100: "PACKET_RESEND",
        0x8001: "NOT_IMPLEMENTED",
        0x8002: "INVALID_PARAMETER",
        0x8003: "INVALID_ADDRESS",
        0x8004: "WRITE_PROTECT",
        0x8005: "BAD_ALIGNMENT",
        0x8006: "ACCESS_DENIED",
        0x8007: "BUSY",
        0x800C: "PACKET_UNAVAILABLE",
        0x800D: "DATA_OVERRUN",
        0x800E: "INVALID_HEADER",
        0x8FFF: "ERROR",
    }

    NETWORK_INTERFACE_CONFIGURATION = 0x0014
    PERSISTENT_DEFAULT_GATEWAY = 0x066C
    PERSISTENT_IP_ADDRESS = 0x064C
    PERSISTENT_SUBNET_MASK = 0x065C
    CCP_REG_ADDRESS = 0x0A00

    CCP_CONTROL_ACCESS = 0x02
    CCP_NO_ACCESS = 0x00

    VERSION = 0x0000
    DEVICE_MODE = 0x0004
    MAC_ADDRESS_HIGH = 0x0008
    MAC_ADDRESS_LOW = 0x000C
    NETWORK_INTERFACE_CAPABILITY = 0x0010
    CURRENT_IP_ADDRESS = 0x0024
    CURRENT_SUBNET_MASK = 0x0034
    CURRENT_DEFAULT_GATEWAY = 0x0044
    MANUFACTURER_NAME = 0x0048
    MODEL_NAME = 0x0068
    DEVICE_VERSION = 0x0088
    MANUFACTURER_INFO = 0x00A8
    SERIAL_NUMBER = 0x00D8
    USER_DEFINED_NAME = 0x00E8
    USER_DEFINED_NAME_SIZE = 16
    NUMBER_OF_MESSAGE_CHANNELS = 0x0900
    NUMBER_OF_STREAM_CHANNELS = 0x0904
    GVSP_CAPABILITY = 0x092C
    GVCP_CAPABILITY = 0x0934
    HEARTBEAT_TIMEOUT = 0x0938
    GVCP_CAPABILITY_USER_DEFINED_NAME = 0x80000000
    GVCP_CAPABILITY_WRITEMEM = 0x00000002

    LOCAL_LINK_ADDRESS = 4
    DHCP = 2
    PERSISTENT_IP = 1

    @staticmethod
    def cmd(flag: int, command: int, req_id: int, data: bytes) -> bytes:
        """Create the gvcp command packet with data."""
        length = len(data)
        return struct.pack(">BBHHH", Gvcp.MAGIC, flag, command, length, req_id) + data

    @staticmethod
    def discovery_cmd(req_id: int, allow_broadcast_ack: bool) -> bytes:
        """Create the discovery packet."""
        flag = Gvcp.ACK_REQUIRED
        if allow_broadcast_ack:
            flag |= Gvcp.ALLOW_DISCOVERY_BROADCAST_ACK

        return Gvcp.cmd(flag, Gvcp.DISCOVERY_CMD, req_id, bytes())

    @staticmethod
    def forceip_cmd(
        req_id: int,
        mac: bytes,
        ip: int,
        subnet_mask: int,
        gw: int = 0,
        ack_required=False,
    ) -> bytes:
        """Create a FORCEIP packet."""
        flag = Gvcp.ACK_REQUIRED if ack_required else 0
        mac_high, mac_low = struct.unpack(">HI", mac)
        # fmt: off
        data = struct.pack(
            ">HHIIIIIIIIIIIII",
            0, mac_high, mac_low,
            0, 0, 0, ip,
            0, 0, 0, subnet_mask,
            0, 0, 0, gw
        )
        # fmt: on
        return Gvcp.cmd(flag, Gvcp.FORCEIP_CMD, req_id, data)

    @staticmethod
    def readreg_cmd(req_id: int, addresses: Iterable[int]) -> bytes:
        data = b"".join(struct.pack(">I", addr) for addr in addresses)
        return Gvcp.cmd(Gvcp.ACK_REQUIRED, Gvcp.READREG_CMD, req_id, data)

    @staticmethod
    def readmem_cmd(req_id: int, address: int, count: int) -> bytes:
        data = struct.pack(">IHH", address, 0, count)
        return Gvcp.cmd(Gvcp.ACK_REQUIRED, Gvcp.READMEM_CMD, req_id, data)

    @staticmethod
    def writemem_cmd(req_id: int, address: int, data: bytes) -> bytes:
        return Gvcp.cmd(
            Gvcp.ACK_REQUIRED, Gvcp.WRITEMEM_CMD, req_id, struct.pack(">I", address) + data
        )

    class Assignment(NamedTuple):
        address: int
        value: int

        @classmethod
        def parse(cls, assignment: str) -> "Gvcp.Assignment":
            address, value = (int(x, 0) for x in assignment.split("=", 2))
            return cls(address, value)

    @staticmethod
    def writereg_cmd(req_id: int, assignments: Iterable[Assignment]) -> bytes:
        data = b"".join(struct.pack(">II", a.address, a.value) for a in assignments)
        return Gvcp.cmd(Gvcp.ACK_REQUIRED, Gvcp.WRITEREG_CMD, req_id, data)

    class AckError(Exception):
        pass

    class NoAckError(Error):
        """The device did not answer at all (as opposed to answering with an error status)."""

    class AckMessage(NamedTuple):
        status: int
        acknowledge: int
        length: int
        ack_id: int
        payload: bytes = b""

    @staticmethod
    def parse_ack(data: bytes) -> "Gvcp.AckMessage":
        if len(data) < 8:
            raise Gvcp.AckError("Packet too small")
        status, ack, length, ack_id = struct.unpack(">HHHH", data[0:8])
        return Gvcp.AckMessage(status, ack, length, ack_id, data[8:])

    @staticmethod
    def verify_ack(data: bytes, expected_ack: int, req_id: int) -> "Gvcp.AckMessage":
        ack = Gvcp.parse_ack(data)  # throws AckError
        if ack.acknowledge != expected_ack:
            raise Gvcp.AckError(
                f"Wrong acknowledge type ({ack.acknowledge:04x} instead of {expected_ack:04x})"
            )
        if ack.ack_id != req_id:
            raise Gvcp.AckError(f"Wrong ack_id ({ack.ack_id} instead of {req_id})")
        return ack

    @staticmethod
    def parse_readreg_ack(ack: "Gvcp.AckMessage") -> List[int]:
        payload = ack.payload
        if len(payload) % 4 != 0:
            raise Gvcp.AckError(f"Wrong payload size ({len(payload)}) for READREG_ACK")
        return [struct.unpack(">I", payload[i : i + 4])[0] for i in range(0, len(payload), 4)]

    @staticmethod
    def parse_readmem_ack(ack: "Gvcp.AckMessage") -> bytes:
        payload = ack.payload
        if len(payload) < 4:
            raise Gvcp.AckError(f"Wrong payload size ({len(payload)}) for READMEM_ACK")
        return payload[4:]  # skip the address

    @staticmethod
    def parse_writemem_ack(ack: "Gvcp.AckMessage") -> int:
        payload = ack.payload
        if len(payload) != 4:
            raise Gvcp.AckError(f"Wrong payload size ({len(payload)}) for WRITEMEM_ACK")
        reserved, index = struct.unpack(">HH", payload)
        return index

    @staticmethod
    def status_str(status: int) -> str:
        return f"{Gvcp.STATUS_NAMES.get(status, 'UNKNOWN')} (0x{status:04x})"

    @staticmethod
    def check_status(status: int, what: str) -> None:
        if status != Gvcp.GEV_STATUS_SUCCESS:
            raise Error(f"{what} failed with status {Gvcp.status_str(status)}")

    @staticmethod
    def parse_writereg_ack(ack: "Gvcp.AckMessage") -> int:
        payload = ack.payload
        if len(payload) != 4:
            raise Gvcp.AckError(f"Wrong payload size ({len(payload)}) for WRITEREG_ACK")
        reserved, index = struct.unpack(">HH", payload)
        return index

    class DiscoveryEntry(NamedTuple):
        serial: str
        ip: str
        mac: bytes

        def __repr__(self):
            return f"{self.serial:16} {self.ip:16} {':'.join('%02x' % x for x in self.mac)}"

    @staticmethod
    def parse_discovery_ack(ack: "Gvcp.AckMessage") -> DiscoveryEntry:
        data = ack.payload
        mac = data[10:16]
        ip = data[9 * 4 : 9 * 4 + 4]
        ip_string = ip_to_str(ip)
        serial_offset = 18 * 4 + 3 * 32 + 48
        serial = data[serial_offset : serial_offset + 16].rstrip(b"\x00").decode("utf-8")
        return Gvcp.DiscoveryEntry(serial=serial, ip=ip_string, mac=mac)

    @staticmethod
    def open_broadcast_socket_(bind_address: str, port: int) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind_address, port))
        return sock

    def __init__(self) -> None:
        self.socket: Optional[socket.socket] = None
        self.unicast_socket: Optional[socket.socket] = None
        self.req_id = random.randint(1, 65534)

    def __enter__(self) -> "Gvcp":
        return self

    def __exit__(self, typ, value, traceback) -> None:
        self.close_broadcast_socket()
        self.close_unicast_socket()

    def get_req_id(self) -> int:
        tmp = self.req_id
        self.req_id += 1
        return tmp

    def open_broadcast_socket(self) -> socket.socket:
        if self.socket is None:
            self.socket = self.open_broadcast_socket_("0.0.0.0", Gvcp.PORT)
        return self.socket

    def close_broadcast_socket(self) -> None:
        if self.socket is not None:
            self.socket.close()
            self.socket = None

    def open_unicast_socket(self) -> socket.socket:
        """Open a socket on an ephemeral port for talking directly to a device.

        Unlike the broadcast socket, this does not need the well known GVCP port, so it works
        even when another GVCP application (e.g. PhoXiControl) is running on the same host.
        """
        if self.unicast_socket is None:
            self.unicast_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.unicast_socket.bind(("0.0.0.0", 0))
        return self.unicast_socket

    def close_unicast_socket(self) -> None:
        if self.unicast_socket is not None:
            self.unicast_socket.close()
            self.unicast_socket = None

    def send_broadcast(self, data: bytes) -> int:
        """Send a broadcast message on all interfaces.

        Note that we should open sockets on all interfaces and then listen
        on all of them (because packets won't be delivered to the 0.0.0.0 socket
        then) but because waiting for packets from multiple interfaces gets messy,
        we just open, send and then immediately close these per-interface sockets,
        so that incoming packets are received on the 0.0.0.0 socket.

        Yes, this is a hack and introduces a small race window... but...
        The alternative is to correctly handle simultaneous receiving from
        multiple sockets...
        """

        def local_addresses_windows() -> List[str]:
            """Get ip addresses of local interfaces, one per interface.
            Note: this works only on windows, linux would return only localhost addresses ;)
            """
            try:
                return [
                    a[4][0]
                    for a in socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET)
                    if not a[4][0].startswith("127.")
                ]
            except socket.gaierror as e:
                raise Error(f"Failed to get list of interface addresses: {e}")

        def local_addresses_linux() -> List[str]:
            """Get ip addresses of local interfaces, one per interface.
            Note: this works only on linux
            """
            ip_command = """
                if which ip  ; then  ip -4 ad ; else  ifconfig ; fi | awk '
                    $1=="inet" && isFirst { gsub("/.*", "", $2); print $2; isFirst=0 }
                    $1 ~ /:/ { isFirst=1; }
                '
            """
            import subprocess

            output = subprocess.run(ip_command, shell=True, capture_output=True).stdout.decode(
                "utf-8"
            )
            ips = (line.strip() for line in output.split("\n"))
            return [ip for ip in ips if ip and not ip.startswith("127.")]

        def local_addresses() -> List[str]:
            """Get ip addresses of local interfaces, one per interface."""
            if sys.platform == "win32":
                return local_addresses_windows()
            elif sys.platform == "linux":
                return local_addresses_linux()
            else:
                raise Error(f"Don't know how to enumerate interface addresses on {sys.platform}")

        if self.socket is None:
            self.open_broadcast_socket()
            assert self.socket is not None

        try:
            addresses = local_addresses()
            if len(addresses) == 0:
                raise Error("No interface addresses found, don't know where to send packets")
        except Error as e:
            print(f"Error: {e}", file=sys.stderr)
            print("Using only default interface", file=sys.stderr)
            return self.socket.sendto(data, ("255.255.255.255", Gvcp.PORT))

        last = 0
        for address in addresses:
            sock = self.open_broadcast_socket_(address, Gvcp.PORT)
            try:
                last = sock.sendto(data, ("255.255.255.255", Gvcp.PORT))
            finally:
                sock.close()

        return last

    def receive_ack(
        self,
        expected_ack: int,
        req_id: int,
        timeout: float = 1,
        sock: Optional[socket.socket] = None,
    ) -> "Gvcp.AckMessage":
        """Wait for an acknowledge, by default on the broadcast socket."""
        if sock is None:
            sock = self.open_broadcast_socket()

        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            sock.settimeout(deadline - time.perf_counter())
            try:
                data, _ = sock.recvfrom(2048)
            except socket.timeout:
                raise Gvcp.NoAckError(
                    f"Failed to receive acknowledge for {expected_ack} with req_id {req_id}"
                )
            try:
                ack = Gvcp.verify_ack(data, expected_ack, req_id)
                return ack  # TODO also source address?
            except Gvcp.AckError as e:
                print(f"Ignoring wrong acknowledge message: {e}", file=sys.stderr)
                continue
        raise Gvcp.NoAckError(f"Acknowledge not received for {expected_ack} with req_id {req_id}")

    class ReadregResult(NamedTuple):
        status: int
        values: List[int]

    def readreg(self, target: Any, addresses: Iterable[int]) -> ReadregResult:
        """Send a single READREG command and wait for the answer.

        Note: while this allows reading multiple registers in one command, the device capabilities
        should be checked to see if it supports this feature.
        """
        sock = self.open_unicast_socket()
        req_id = self.get_req_id()
        cmd = Gvcp.readreg_cmd(req_id, addresses)
        sock.sendto(cmd, target)
        ack = self.receive_ack(Gvcp.READREG_ACK, req_id, sock=sock)
        values = Gvcp.parse_readreg_ack(ack)
        return Gvcp.ReadregResult(ack.status, values)

    class WriteregResult(NamedTuple):
        status: int
        idx: int

    def writereg(self, target: Any, assignments: Iterable[Assignment]) -> WriteregResult:
        """Send a single WRITEREG command and wait for the answer.

        Note: while this allows writing  multiple registers in one command, the device capabilities
        should be checked to see if it supports this feature.
        """
        sock = self.open_unicast_socket()
        req_id = self.get_req_id()
        cmd = Gvcp.writereg_cmd(req_id, assignments)
        sock.sendto(cmd, target)
        ack = self.receive_ack(Gvcp.WRITEREG_ACK, req_id, sock=sock)
        index = Gvcp.parse_writereg_ack(ack)
        return Gvcp.WriteregResult(ack.status, index)

    class ReadmemResult(NamedTuple):
        status: int
        data: bytes

    def readmem(self, target: Any, address: int, count: int) -> ReadmemResult:
        """Send a single READMEM command and wait for the answer.

        The address and count have to be multiples of 4.
        """
        if address % 4 != 0 or count % 4 != 0:
            raise Error("READMEM address and size have to be multiples of 4")
        sock = self.open_unicast_socket()
        req_id = self.get_req_id()
        sock.sendto(Gvcp.readmem_cmd(req_id, address, count), target)
        ack = self.receive_ack(Gvcp.READMEM_ACK, req_id, sock=sock)
        if ack.status != Gvcp.GEV_STATUS_SUCCESS:
            return Gvcp.ReadmemResult(ack.status, b"")
        return Gvcp.ReadmemResult(ack.status, Gvcp.parse_readmem_ack(ack))

    def read_registers(self, target: Any, addresses: Iterable[int]) -> List[int]:
        """Read registers, raising Error if the device reports a failure."""
        addresses = list(addresses)
        result = self.readreg(target, addresses)
        Gvcp.check_status(result.status, "Reading registers")
        if len(result.values) != len(addresses):
            raise Error(f"Expected {len(addresses)} register values, got {len(result.values)}")
        return result.values

    def read_memory(self, target: Any, address: int, count: int) -> bytes:
        """Read memory, raising Error if the device reports a failure."""
        result = self.readmem(target, address, count)
        Gvcp.check_status(result.status, f"Reading memory at 0x{address:04x}")
        return result.data

    class WritememResult(NamedTuple):
        status: int
        written: int  # number of bytes written

    def writemem(self, target: Any, address: int, data: bytes) -> WritememResult:
        """Send a single WRITEMEM command and wait for the answer.

        The address and size have to be multiples of 4, the device has to support WRITEMEM.
        """
        if address % 4 != 0 or len(data) % 4 != 0:
            raise Error("WRITEMEM address and size have to be multiples of 4")
        sock = self.open_unicast_socket()
        req_id = self.get_req_id()
        sock.sendto(Gvcp.writemem_cmd(req_id, address, data), target)
        ack = self.receive_ack(Gvcp.WRITEMEM_ACK, req_id, sock=sock)
        return Gvcp.WritememResult(ack.status, Gvcp.parse_writemem_ack(ack))

    @contextlib.contextmanager
    def control_access(self, target: Any) -> Iterator[None]:
        """Hold control access to the device for the duration of the with block.

        Control access is released again afterwards (even if the block fails), so the device is
        not left locked until the heartbeat times out.
        """
        control = Gvcp.Assignment(Gvcp.CCP_REG_ADDRESS, Gvcp.CCP_CONTROL_ACCESS)
        release = Gvcp.Assignment(Gvcp.CCP_REG_ADDRESS, Gvcp.CCP_NO_ACCESS)
        Gvcp.check_status(self.writereg(target, [control]).status, "Acquiring control access")
        try:
            yield
        finally:
            try:
                self.writereg(target, [release])
            except Error as e:
                print(f"Warning: failed to release control access: {e}", file=sys.stderr)

    def write_registers(self, target: Any, assignments: Iterable[Assignment]) -> None:
        """Write registers while holding control access, raising Error on failure."""
        with self.control_access(target):
            result = self.writereg(target, assignments)
            Gvcp.check_status(result.status, f"Writing registers (at index {result.idx})")

    def write_memory(self, target: Any, address: int, data: bytes) -> None:
        """Write memory while holding control access, raising Error on failure."""
        with self.control_access(target):
            result = self.writemem(target, address, data)
            Gvcp.check_status(result.status, f"Writing memory at 0x{address:04x}")
            if result.written != len(data):
                raise Error(f"Only {result.written} of {len(data)} bytes were written")

    def forceip(
        self, mac: bytes, ip: int, subnet_mask: int, gw: int = 0, ack_required=False
    ) -> int:
        req_id = self.get_req_id()
        forceip_packet = Gvcp.forceip_cmd(
            req_id, mac, ip, subnet_mask, gw, ack_required=ack_required
        )
        self.send_broadcast(forceip_packet)
        if ack_required:
            ack = self.receive_ack(Gvcp.FORCEIP_ACK, req_id, timeout=60.0)
            return ack.status
        else:
            return Gvcp.GEV_STATUS_SUCCESS

    def discovery(self, allow_broadcast_ack: bool = True) -> Iterator[DiscoveryEntry]:
        sock = self.open_broadcast_socket()
        req_id = self.get_req_id()
        discovery_packet = Gvcp.discovery_cmd(req_id, allow_broadcast_ack=allow_broadcast_ack)
        self.send_broadcast(discovery_packet)

        deadline = time.perf_counter() + DISCOVERY_TIME
        while time.perf_counter() < deadline:
            sock.settimeout(deadline - time.perf_counter())
            try:
                data, _ = sock.recvfrom(2048)
            except socket.timeout:
                continue

            try:
                ack = Gvcp.verify_ack(data, Gvcp.DISCOVERY_ACK, req_id)
            except Gvcp.AckError as e:
                print(f"Ignoring non discovery packets: {e}", file=sys.stderr)
                continue
            yield Gvcp.parse_discovery_ack(ack)


def mac_from_str(mac: str) -> bytes:
    return bytes.fromhex(mac.replace(":", ""))


def mac_to_str(mac: bytes) -> str:
    return ":".join("%02x" % x for x in mac)


def ip_from_str(ip: str) -> int:
    return struct.unpack(">I", bytes(int(x) for x in ip.split(".")))[0]


def ip_to_str(ip: Union[bytes, int]) -> str:
    if type(ip) is bytes:
        return ".".join(str(x) for x in ip)
    else:
        return ip_to_str(struct.pack(">I", ip))


def decode_string(data: bytes) -> str:
    """Decode a NUL terminated string from a fixed size register area."""
    return data.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


# Fields stored as NUL terminated strings: name -> (address, size)
STRING_FIELDS = {
    "manufacturer": (Gvcp.MANUFACTURER_NAME, 32),
    "model": (Gvcp.MODEL_NAME, 32),
    "device-version": (Gvcp.DEVICE_VERSION, 32),
    "manufacturer-info": (Gvcp.MANUFACTURER_INFO, 48),
    "serial": (Gvcp.SERIAL_NUMBER, 16),
    "name": (Gvcp.USER_DEFINED_NAME, Gvcp.USER_DEFINED_NAME_SIZE),
}


Lines = List[Tuple[str, str]]  # (label, value) pairs to print as "label: value"


def flag_names(value: int, names: Dict[int, str]) -> str:
    return ",".join(name for mask, name in names.items() if value & mask) or "none"


def read_version(gvcp: Gvcp, target: Any) -> Lines:
    (version,) = gvcp.read_registers(target, [Gvcp.VERSION])
    return [("version", f"{version >> 16}.{version & 0xFFFF}")]


def read_mode(gvcp: Gvcp, target: Any) -> Lines:
    device_classes = {0: "transmitter", 1: "receiver", 2: "transceiver", 3: "peripheral"}
    link_configurations = {0: "single-link", 1: "multiple-links", 2: "static-lag", 3: "dynamic-lag"}
    character_sets = {1: "UTF-8", 2: "ASCII"}

    (mode,) = gvcp.read_registers(target, [Gvcp.DEVICE_MODE])
    device_class = (mode >> 28) & 0b111
    link_configuration = (mode >> 24) & 0b11
    character_set = mode & 0xFF
    return [
        ("device-mode", f"0x{mode:08x}"),
        ("endianness", "big" if mode & 0x80000000 else "little"),
        ("device-class", device_classes.get(device_class, f"unknown ({device_class})")),
        (
            "link-configuration",
            link_configurations.get(link_configuration, f"unknown ({link_configuration})"),
        ),
        ("character-set", character_sets.get(character_set, f"unknown ({character_set})")),
    ]


def read_mac(gvcp: Gvcp, target: Any) -> Lines:
    high, low = gvcp.read_registers(target, [Gvcp.MAC_ADDRESS_HIGH, Gvcp.MAC_ADDRESS_LOW])
    return [("mac", mac_to_str(struct.pack(">HI", high & 0xFFFF, low)))]


def read_network(gvcp: Gvcp, target: Any) -> Lines:
    ip_modes = {0x4: "lla", 0x2: "dhcp", 0x1: "persistent-ip"}
    capability, configuration, ip, mask, gw, persistent_ip, persistent_mask, persistent_gw = (
        gvcp.read_registers(
            target,
            [
                Gvcp.NETWORK_INTERFACE_CAPABILITY,
                Gvcp.NETWORK_INTERFACE_CONFIGURATION,
                Gvcp.CURRENT_IP_ADDRESS,
                Gvcp.CURRENT_SUBNET_MASK,
                Gvcp.CURRENT_DEFAULT_GATEWAY,
                Gvcp.PERSISTENT_IP_ADDRESS,
                Gvcp.PERSISTENT_SUBNET_MASK,
                Gvcp.PERSISTENT_DEFAULT_GATEWAY,
            ],
        )
    )
    return [
        ("ip-modes-supported", flag_names(capability, ip_modes)),
        ("ip-modes-enabled", flag_names(configuration, ip_modes)),
        ("current-ip", ip_to_str(ip)),
        ("current-subnet-mask", ip_to_str(mask)),
        ("current-gateway", ip_to_str(gw)),
        ("persistent-ip", ip_to_str(persistent_ip)),
        ("persistent-subnet-mask", ip_to_str(persistent_mask)),
        ("persistent-gateway", ip_to_str(persistent_gw)),
    ]


def read_capabilities(gvcp: Gvcp, target: Any) -> Lines:
    gvcp_capabilities = {
        0x80000000: "user-defined-name",
        0x40000000: "serial-number",
        0x20000000: "heartbeat-disable",
        0x10000000: "link-speed",
        0x08000000: "ccp-application-port-ip",
        0x04000000: "manifest-table",
        0x02000000: "test-data",
        0x01000000: "discovery-ack-delay",
        0x00800000: "writable-discovery-ack-delay",
        0x00400000: "extended-status-codes-1.1",
        0x00200000: "primary-application-switchover",
        0x00100000: "unconditional-action",
        0x00080000: "ptp",
        0x00040000: "extended-status-codes-2.0",
        0x00020000: "scheduled-action",
        0x00010000: "ptp-extended",
        0x00000040: "action-cmd",
        0x00000020: "pending-ack",
        0x00000010: "event-data-cmd",
        0x00000008: "event-cmd",
        0x00000004: "packet-resend-cmd",
        0x00000002: "write-mem-cmd",
        0x00000001: "concatenation",
    }
    gvsp_capabilities = {0x80000000: "scspx", 0x40000000: "16-bit-block-id"}

    message_channels, stream_channels, gvsp, gvcp_caps, heartbeat = gvcp.read_registers(
        target,
        [
            Gvcp.NUMBER_OF_MESSAGE_CHANNELS,
            Gvcp.NUMBER_OF_STREAM_CHANNELS,
            Gvcp.GVSP_CAPABILITY,
            Gvcp.GVCP_CAPABILITY,
            Gvcp.HEARTBEAT_TIMEOUT,
        ],
    )
    return [
        ("gvcp-capabilities", flag_names(gvcp_caps, gvcp_capabilities)),
        ("gvsp-capabilities", flag_names(gvsp, gvsp_capabilities)),
        ("message-channels", str(message_channels)),
        ("stream-channels", str(stream_channels)),
        ("heartbeat-timeout", f"{heartbeat} ms"),
    ]


# Fields consisting of one or more labelled values: name -> reader
STRUCTURED_FIELDS: Dict[str, Callable[[Gvcp, Any], Lines]] = {
    "version": read_version,
    "mode": read_mode,
    "mac": read_mac,
    "network": read_network,
    "capabilities": read_capabilities,
}


class ValueType(NamedTuple):
    fmt: str  # struct format character
    words: int  # number of consecutive 32 bit registers

    def encode(self, value: Union[int, float]) -> List[int]:
        """Convert a value to register values, the most significant word first."""
        try:
            raw = struct.pack(">" + self.fmt, value)
        except (struct.error, OverflowError) as e:
            raise Error(f"Value {value!r} does not fit: {e}")
        return list(struct.unpack(f">{self.words}I", raw))

    def decode(self, words: List[int]) -> Union[int, float]:
        raw = struct.pack(f">{self.words}I", *words)
        return struct.unpack(">" + self.fmt, raw)[0]  # type: ignore[no-any-return]

    @property
    def is_float(self) -> bool:
        return self.fmt in "fd"


VALUE_TYPES = {
    "uint32": ValueType("I", 1),
    "int32": ValueType("i", 1),
    "uint64": ValueType("Q", 2),
    "int64": ValueType("q", 2),
    "float32": ValueType("f", 1),
    "float64": ValueType("d", 2),
}


def usage():
    print(
        textwrap.dedent(
            """\
            Usage:
                gigev.py d[iscovery] [-B]
                gigev.py f[orceip] [-a] mac [ip [subnet [gw]]]
                gigev.py r[eadreg] device_ip address [address ...]
                gigev.py w[writereg] device_ip address=value [address=value ...]
                gigev.py p[ersist] mode [dhcp/static] ...
                gigev.py g[et] field device_address
                gigev.py g[et] type device_address address
                gigev.py s[et] name device_address new_name
                gigev.py s[et] type device_address address value
                gigev.py s[et] static ...

            The first invocation sends a discovery command and prints responses.
            The second invocation sends a FORCEIP command to a specific device.
            The third invocation issues a READREG command to a device.
            The fourth invocation issues a WRITEREG command to a device.
            The fifth invocation configures  the device to use the appropriate
            IP configuration mode.
            The sixth invocation discovers the device, changes it's ip to one on the
            current subnet and then configures it to use the appropriate
            IP configuration mode.
            The get and set invocations read and write values of the device, either
            a string field of the device (e.g. the user defined name) or a value of
            the given type in a register.

            Use  "gigev.py subcommand --help" to see more detailed parameter information
            for each subcommand.


            Options:
                -B  Disallow broadcast of discovery response.
                -a  Require acknowledge for FORCEIP command.

            Parameters:
                mac     MAC address of the device.
                ip      The new static IP to set.
                subnet  The new subnet.
                gw      The new gateway (if any).

            Mode:
                mode    IP configuration mode.

            Field:
                field   One of version, mode, mac, network, capabilities, manufacturer,
                        model, device-version, manufacturer-info, serial, name,
                        or info to print all of them.

            Device address:
                device_address  IPv4 address or hostname of the device.

            User defined name:
                new_name  Up to 15 ASCII characters, empty to clear the name.

            Value access:
                type    One of uint32, int32, uint64, int64, float32, float64.
                address Address of the (first) register, decimal or 0x prefixed hex.
                value   The value to write (decimal or 0x prefixed hex for integers).

            64 bit values span two consecutive registers (most significant word first),
            accessing them is not atomic.
            Writing acquires control access to the device and releases it afterwards.

            If the forceip command is invoked without an ip (and thus without subnet and gateway)
            the device should reconfigure its IP configuration as per its stored settings.

            You can use this tool to change IP configuration mode:
            - Set persistent DHCP IP configuration mode, where <device_address> stands for IPv4
             address or device hostname.

                gigev.py persist dhcp <device_address>

            - Set persistent static IP configuration mode, where <device_address> stands for IPv4
             address or device hostname.

                gigev.py persist static <device_address> <new_static_ip> <new_subnet>.

            - Set a persistent static IP mode for a device with a different subnet,
             where <device_address> stands for the device's serial number or MAC, by first
             discovering the device, then making it visible in our subnet through the
             'forceip' command to set a new static IP address, and finally, ensuring
             that this configuration is set as persistent.

                gigev.py set static <device_sn_or_mac> <new_static_ip> <new_subnet>.

             The serial number that the device reports is limited to 16 characters and
             can be the same for several devices (e.g. new devices without a real serial
             number). If more than one device matches, nothing is changed and the MACs
             are listed, so use the MAC then.

            After making changes to IP configuration, a device reset may be required
            to apply the changes.
            """
        )
    )
    sys.exit(1)


DEVICE_ADDRESS_HELP = "IPv4 address or hostname of the device"
REGISTER_ADDRESS_HELP = "Address of the (first) register, decimal or 0x prefixed hex"

discovery_parser = argparse.ArgumentParser()
discovery_parser.add_argument("discovery")
discovery_parser.add_argument(
    "-B",
    action="store_false",
    dest="allow_broadcast_ack",
    help="Disallow broadcast of the discovery response",
)

forceip_parser = argparse.ArgumentParser()
forceip_parser.add_argument("forceip")
forceip_parser.add_argument(
    "-a", action="store_true", dest="ack_required", help="Require acknowledge for the command"
)
forceip_parser.add_argument("mac", help="MAC address of the device")
forceip_parser.add_argument(
    "ip",
    nargs="?",
    help="IP address to force, without it the device uses its stored IP configuration",
)
forceip_parser.add_argument("subnet_mask", nargs="?", help="Subnet mask to force")
forceip_parser.add_argument("gw", nargs="?", help="Default gateway to force")

readreg_parser = argparse.ArgumentParser()
readreg_parser.add_argument("readreg")
readreg_parser.add_argument("ip", help=DEVICE_ADDRESS_HELP)
readreg_parser.add_argument(
    "addresses",
    metavar="address",
    type=lambda x: int(x, 0),
    nargs="+",
    help="Address of a register to read, decimal or 0x prefixed hex",
)

writereg_parser = argparse.ArgumentParser()
writereg_parser.add_argument("writereg")
writereg_parser.add_argument("ip", help=DEVICE_ADDRESS_HELP)
writereg_parser.add_argument(
    "assignments",
    metavar="address=value",
    type=Gvcp.Assignment.parse,
    nargs="+",
    help="Register address and the 32 bit value to write to it, decimal or 0x prefixed hex",
)


def int_arg(value: str) -> int:
    return int(value, 0)


def add_static_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("ip", help="The new static IP address")
    parser.add_argument("subnet_mask", help="The subnet mask of the new static IP")
    parser.add_argument("gw", nargs="?", help="The default gateway of the new static IP (if any)")


persist_parser = argparse.ArgumentParser()
persist_parser.add_argument("persist")
persist_subparser = persist_parser.add_subparsers(title="mode", dest="mode", required=True)

persist_dhcp_parser = persist_subparser.add_parser("dhcp", help="Set DHCP IP configuration mode")
persist_dhcp_parser.add_argument("device_address", help=DEVICE_ADDRESS_HELP)

persist_static_parser = persist_subparser.add_parser(
    "static", help="Set static IP configuration mode"
)
persist_static_parser.add_argument("device_address", help=DEVICE_ADDRESS_HELP)
add_static_options(persist_static_parser)

set_parser = argparse.ArgumentParser()
set_parser.add_argument("set")
set_subparser = set_parser.add_subparsers(title="mode", dest="mode", required=True)

set_static_parser = set_subparser.add_parser(name="static", help="Set static IP configuration mode")
set_static_parser.add_argument("device_address", help="Serial number or MAC of the device")
add_static_options(set_static_parser)


get_parser = argparse.ArgumentParser()
get_parser.add_argument("get")
get_subparser = get_parser.add_subparsers(title="what", dest="what", required=True)

get_info_parser = get_subparser.add_parser("info", help="Read and print all the fields")
get_info_parser.add_argument("device_address", help=DEVICE_ADDRESS_HELP)

for field_name in [*STRUCTURED_FIELDS, *STRING_FIELDS]:
    get_field_parser = get_subparser.add_parser(field_name, help=f"Read the {field_name}")
    get_field_parser.add_argument("device_address", help=DEVICE_ADDRESS_HELP)

set_name_parser = set_subparser.add_parser("name", help="Write the user defined name")
set_name_parser.add_argument("device_address", help=DEVICE_ADDRESS_HELP)
set_name_parser.add_argument(
    "name", help="The new user defined name, up to 15 ASCII characters, empty to clear it"
)

for type_name, value_type in VALUE_TYPES.items():
    get_value_parser = get_subparser.add_parser(
        type_name, help=f"Read a {type_name} value from a register"
    )
    get_value_parser.add_argument("device_address", help=DEVICE_ADDRESS_HELP)
    get_value_parser.add_argument("address", type=int_arg, help=REGISTER_ADDRESS_HELP)

    set_value_parser = set_subparser.add_parser(
        type_name, help=f"Write a {type_name} value to a register"
    )
    set_value_parser.add_argument("device_address", help=DEVICE_ADDRESS_HELP)
    set_value_parser.add_argument("address", type=int_arg, help=REGISTER_ADDRESS_HELP)
    set_value_parser.add_argument(
        "value",
        type=float if value_type.is_float else int_arg,
        help=f"The {type_name} value to write",
    )


def parse_ip(ip: str, error_message: str = "Wrong ip") -> int:
    try:
        int_ip = ip_from_str(ip)
    except Exception as e:
        print(f"{error_message} {ip!r}: {e}")
        print()
        usage()
    return int_ip


def parse_subnet_mask(mask: str) -> int:
    subnet_mask = parse_ip(mask, error_message="Wrong subnet mask")
    if "01" in bin(subnet_mask):
        print(f"Invalid subnet mask {mask} ({bin(subnet_mask)})")
        print()
        usage()
    return subnet_mask


def discovery_command() -> None:
    """Multicast a discovery command and process answers."""
    args = discovery_parser.parse_args()
    with Gvcp() as gvcp:
        for d in gvcp.discovery(allow_broadcast_ack=args.allow_broadcast_ack):
            print(d)


def forceip_command() -> None:
    """Send a forceip command to the device."""

    args = forceip_parser.parse_args()
    try:
        mac = mac_from_str(args.mac)
    except Exception as e:
        print(f"Wrong mac {args.mac!r}: {e}")
        print()
        usage()

    if len(mac) != 6:
        print(f"Wrong mac {args.mac!r}")
        print()
        usage()

    ip: int = 0
    subnet_mask: int = 0
    gw: int = 0

    if args.ip is not None:
        ip = parse_ip(args.ip)

    if args.subnet_mask is not None:
        subnet_mask = parse_subnet_mask(args.subnet_mask)

    if args.gw is not None:
        gw = parse_ip(args.gw, error_message="Wrong default gateway address")

    print(f"mac={mac_to_str(mac)}")
    print(f"ip={ip_to_str(ip)}")
    print(f"subnet_mask={ip_to_str(subnet_mask)}")
    print(f"gw={ip_to_str(gw)}")

    with Gvcp() as gvcp:
        gvcp.forceip(mac=mac, ip=ip, subnet_mask=subnet_mask, gw=gw)


def readreg_command() -> None:
    """Send a readreg command to the device and print the result."""

    args = readreg_parser.parse_args()

    with Gvcp() as gvcp:
        # TODO should check capability for multi-register reads,
        # right now this is left for the user to invoke appropriately :)
        readreg_ack = gvcp.readreg((args.ip, Gvcp.PORT), args.addresses)
        print(f"status: 0x{readreg_ack.status:x}")
        for value in readreg_ack.values:
            print(f"{value:08x}")


def writereg_command(args=None) -> None:
    """Send a writereg command to the device."""

    if not args:
        args = writereg_parser.parse_args()

    with Gvcp() as gvcp:
        # TODO split the writes to one per write command (both because of the initial CCP write
        # and because we don't care about checking the capability for multi-register writes)
        writereg_ack = gvcp.writereg((args.ip, Gvcp.PORT), args.assignments)
        print(f"status: 0x{writereg_ack.status:x}")
        print(f"index: {writereg_ack.idx}")


def evaluate_writereg(res) -> None:
    status = res.status
    if status == Gvcp.GEV_STATUS_SUCCESS:
        print(f"Operation with id {res.idx} finished. [OK]")
    else:
        print(f"Operation with id: {res.idx} finished. [FAILED]")


def generate_static_assignments(gvcp: Gvcp, args: argparse.Namespace) -> List[Gvcp.Assignment]:
    assignments = [gvcp.Assignment(address=Gvcp.CCP_REG_ADDRESS, value=Gvcp.CCP_CONTROL_ACCESS)]
    if args.ip is not None:
        ip = parse_ip(args.ip)
        assignments.append(gvcp.Assignment(address=Gvcp.PERSISTENT_IP_ADDRESS, value=ip))
    if args.subnet_mask is not None:
        subnet_mask = parse_subnet_mask(args.subnet_mask)
        assignments.append(gvcp.Assignment(address=Gvcp.PERSISTENT_SUBNET_MASK, value=subnet_mask))
    if args.gw is not None:
        gw = parse_ip(args.gw, error_message="Wrong default gateway address")
        assignments.append(gvcp.Assignment(address=Gvcp.PERSISTENT_DEFAULT_GATEWAY, value=gw))
    assignments.append(
        gvcp.Assignment(
            address=Gvcp.NETWORK_INTERFACE_CONFIGURATION,
            value=Gvcp.LOCAL_LINK_ADDRESS + Gvcp.PERSISTENT_IP,
        )
    )
    return assignments


def persist_command() -> None:
    args = persist_parser.parse_args()
    if args.mode == "dhcp":
        with Gvcp() as gvcp:
            assignments = [
                gvcp.Assignment(address=Gvcp.CCP_REG_ADDRESS, value=Gvcp.CCP_CONTROL_ACCESS),
                gvcp.Assignment(
                    address=Gvcp.NETWORK_INTERFACE_CONFIGURATION,
                    value=Gvcp.LOCAL_LINK_ADDRESS + Gvcp.DHCP,
                ),
            ]
            writereg_ack = gvcp.writereg((args.device_address, Gvcp.PORT), assignments)
            evaluate_writereg(writereg_ack)
    elif args.mode == "static":
        with Gvcp() as gvcp:
            assignments = generate_static_assignments(gvcp, args)
            writereg_ack = gvcp.writereg((args.device_address, Gvcp.PORT), assignments)
            evaluate_writereg(writereg_ack)
    else:
        print("Unknown option")


def device_target(args: argparse.Namespace) -> Any:
    return (args.device_address, Gvcp.PORT)


def check_register_address(address: int) -> None:
    if address % 4 != 0:
        raise Error(f"Register address 0x{address:x} is not aligned to 4 bytes")


def get_value_command(args: argparse.Namespace) -> None:
    value_type = VALUE_TYPES[args.what]
    check_register_address(args.address)
    addresses = [args.address + 4 * i for i in range(value_type.words)]
    with Gvcp() as gvcp:
        words = gvcp.read_registers(device_target(args), addresses)
    print(value_type.decode(words))


def get_info_command(args: argparse.Namespace) -> None:
    """Print all the fields, carrying on if some of them cannot be read."""
    target = device_target(args)
    with Gvcp() as gvcp:
        for field_name in [*STRUCTURED_FIELDS, *STRING_FIELDS]:
            try:
                if field_name in STRUCTURED_FIELDS:
                    lines = STRUCTURED_FIELDS[field_name](gvcp, target)
                else:
                    lines = [(field_name, read_string(gvcp, target, field_name))]
            except Gvcp.NoAckError:
                raise  # the device is not answering, don't wait for every single field
            except Error as e:
                print(f"Error reading {field_name}: {e}", file=sys.stderr)
                continue
            for label, value in lines:
                print(f"{label}: {value}")


def get_structured_command(args: argparse.Namespace) -> None:
    with Gvcp() as gvcp:
        for label, value in STRUCTURED_FIELDS[args.what](gvcp, device_target(args)):
            print(f"{label}: {value}")


def read_string(gvcp: Gvcp, target: Any, field: str) -> str:
    address, size = STRING_FIELDS[field]
    return decode_string(gvcp.read_memory(target, address, size))


def get_string_command(args: argparse.Namespace) -> None:
    with Gvcp() as gvcp:
        print(read_string(gvcp, device_target(args), args.what))


def set_name_command(args: argparse.Namespace) -> None:
    max_length = Gvcp.USER_DEFINED_NAME_SIZE - 1  # keep the terminating NUL
    try:
        raw_name = args.name.encode("ascii")
    except UnicodeEncodeError:
        raise Error("The user defined name has to be ASCII only")
    if len(raw_name) > max_length:
        raise Error(f"The user defined name can have at most {max_length} characters")

    padded = raw_name.ljust(Gvcp.USER_DEFINED_NAME_SIZE, b"\x00")
    target = device_target(args)
    with Gvcp() as gvcp:
        (capability,) = gvcp.read_registers(target, [Gvcp.GVCP_CAPABILITY])
        if not capability & Gvcp.GVCP_CAPABILITY_USER_DEFINED_NAME:
            raise Error("The device does not support the user defined name")
        if capability & Gvcp.GVCP_CAPABILITY_WRITEMEM:
            gvcp.write_memory(target, Gvcp.USER_DEFINED_NAME, padded)
        else:
            words = struct.unpack(f">{len(padded) // 4}I", padded)
            gvcp.write_registers(
                target,
                [
                    Gvcp.Assignment(Gvcp.USER_DEFINED_NAME + 4 * i, word)
                    for i, word in enumerate(words)
                ],
            )
        new_name = read_string(gvcp, target, "name")
    if new_name != args.name:
        raise Error(f"The user defined name reads back as {new_name!r}")
    print(f"User defined name set to {new_name!r} [OK]")


def set_value_command(args: argparse.Namespace) -> None:
    value_type = VALUE_TYPES[args.mode]
    check_register_address(args.address)
    words = value_type.encode(args.value)
    assignments = [Gvcp.Assignment(args.address + 4 * i, word) for i, word in enumerate(words)]
    with Gvcp() as gvcp:
        gvcp.write_registers(device_target(args), assignments)
    print(f"0x{args.address:04x} <= {args.value} [OK]")


def get_command() -> None:
    args = get_parser.parse_args()
    if args.what in VALUE_TYPES:
        get_value_command(args)
    elif args.what == "info":
        get_info_command(args)
    elif args.what in STRING_FIELDS:
        get_string_command(args)
    elif args.what in STRUCTURED_FIELDS:
        get_structured_command(args)


def set_command() -> None:
    args = set_parser.parse_args()
    if args.mode in VALUE_TYPES:
        set_value_command(args)
    elif args.mode == "name":
        set_name_command(args)
    else:
        set_static_command(args)


def set_static_command(args: argparse.Namespace) -> None:
    address = args.device_address
    mac = address.lower()

    def matches(d: Gvcp.DiscoveryEntry) -> bool:
        return address == d.serial or mac in (mac_to_str(d.mac), d.mac.hex())

    with Gvcp() as gvcp:
        # Keyed by MAC: one device answers once per interface the request goes out on.
        devices = {d.mac: d for d in gvcp.discovery() if matches(d)}
        if not devices:
            raise Error(f"No device found with serial or MAC {address}")
        if len(devices) > 1:
            listing = "\n".join(str(d) for d in devices.values())
            raise Error(
                f"More than one device matches {address}, select it by MAC:\n"
                f"{listing}"
            )
        (dev,) = devices.values()

        ip: int = 0
        subnet_mask: int = 0
        gw: int = 0

        if args.ip is not None:
            ip = parse_ip(args.ip)
        if args.subnet_mask is not None:
            subnet_mask = parse_subnet_mask(args.subnet_mask)
        if args.gw is not None:
            gw = parse_ip(args.gw, error_message="Wrong default gateway address")

        # Make visible on subnet
        gvcp.forceip(mac=dev.mac, ip=ip, subnet_mask=subnet_mask, gw=gw, ack_required=True)

        # Set static
        assignments = generate_static_assignments(gvcp, args)
        print("Sending writereg command")
        writereg_ack = gvcp.writereg((args.ip, Gvcp.PORT), assignments)
        evaluate_writereg(writereg_ack)


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1:
            if sys.argv[1] in ("-h", "--help"):
                usage()
            elif "discovery".startswith(sys.argv[1]):
                discovery_command()
            elif "readreg".startswith(sys.argv[1]):
                readreg_command()
            elif "writereg".startswith(sys.argv[1]):
                writereg_command()
            elif "persist".startswith(sys.argv[1]):
                persist_command()
            elif "get".startswith(sys.argv[1]):
                get_command()
            elif "set".startswith(sys.argv[1]):
                set_command()
            elif "forceip".startswith(sys.argv[1]):
                forceip_command()
            else:
                usage()
        else:
            usage()
    except Error as e:
        print(f"Error: {e}")
