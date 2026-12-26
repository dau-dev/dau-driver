from __future__ import annotations

import dataclasses
import struct
from dataclasses import dataclass
from pathlib import Path

import pytest
from dau_core.registers import (
    CURRENT_REGISTER_MAP_VERSION,
    DAU_MAGIC_WORD,
    RegisterBlockSnapshot,
    RegisterMapVersion,
    RegisterOffset,
    StreamProtocolVersion,
)
from dau_core.stream import LogicalType, OperationCode

import dau_driver.discovery as discovery_module
from dau_driver import (
    DmaDirection,
    TransferValidationError,
    UnhealthyBarError,
    WrongBitstreamError,
    device as device_module,
    discover_devices,
    identify_device,
)


@dataclass(frozen=True)
class FakeXdmaPaths:
    user: Path
    h2c: Path
    c2h: Path


def test_discover_devices_returns_empty_list_when_no_xdma_paths(tmp_path: Path) -> None:
    assert discover_devices(tmp_path, memory_bytes=None) == []


def test_discover_devices_uses_macos_backend_on_darwin_default_dev_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery_module.sys, "platform", "darwin")
    monkeypatch.setattr(discovery_module.linux_xdma, "discover_devices", lambda root, *, memory_bytes: [])
    monkeypatch.setattr(discovery_module, "_discover_macos_devices", lambda *, memory_bytes: [("mac-device", memory_bytes)])

    assert discover_devices(memory_bytes=1 << 30) == [("mac-device", 1 << 30)]


@pytest.mark.posix_only
def test_identify_device_rejects_generic_xdma_bitstream(tmp_path: Path) -> None:
    paths = write_fake_xdma_device(tmp_path, magic=0x58584D41)

    with pytest.raises(WrongBitstreamError, match="DAU magic"):
        identify_device(paths.user, memory_bytes=None)


@pytest.mark.posix_only
def test_identify_device_reports_unhealthy_bar_when_magic_reads_all_ones(tmp_path: Path) -> None:
    paths = write_fake_xdma_device(tmp_path, magic=0xFFFF_FFFF)

    with pytest.raises(UnhealthyBarError, match="all ones"):
        identify_device(paths.user, memory_bytes=None)

    assert discover_devices(tmp_path, memory_bytes=None) == []


@pytest.mark.posix_only
def test_discover_devices_reports_one_matching_fake_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dau_driver import linux_xdma

    write_fake_xdma_device(tmp_path)
    sysfs = tmp_path / "sys"
    _sysfs_owner(sysfs, "0000:04:00.0", "xdma0_user")
    (sysfs / "0000:04:00.0" / "vendor").write_text("0x10ee\n")
    (sysfs / "0000:04:00.0" / "device").write_text("0x7011\n")
    monkeypatch.setattr(linux_xdma, "DEFAULT_SYSFS_PCI_ROOT", sysfs)

    devices = discover_devices(tmp_path, memory_bytes=None)

    assert len(devices) == 1
    device = devices[0]
    assert device.name == "xdma0"
    assert device.backend == "linux-xdma"
    assert device.user_path == tmp_path / "xdma0_user"
    assert device.h2c_path == tmp_path / "xdma0_h2c_0"
    assert device.c2h_path == tmp_path / "xdma0_c2h_0"
    assert device.capabilities.platform_id == "PRB1"
    assert device.capabilities.pci_vendor_id == 0x10EE
    assert device.capabilities.pci_device_id == 0x7011
    assert device.capabilities.register_map_version == CURRENT_REGISTER_MAP_VERSION
    assert device.capabilities.stream_protocol_version == StreamProtocolVersion(0, 1)
    assert device.capabilities.dma.is_aligned(128)
    # the bitmap words make a concrete INT32 claim; per-core types travel
    # in the manifest capability contract, not in registers
    assert device.capabilities.supports(OperationCode.AVERAGE, LogicalType.INT32)
    assert not device.capabilities.supports(OperationCode.AVERAGE, LogicalType.FLOAT32)


@pytest.mark.posix_only
def test_a_device_sysfs_does_not_place_reports_no_pci_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ids are the endpoint's, read from sysfs; a node no endpoint owns
    is not given some board's ids."""
    from dau_driver import linux_xdma

    write_fake_xdma_device(tmp_path)
    monkeypatch.setattr(linux_xdma, "DEFAULT_SYSFS_PCI_ROOT", tmp_path / "absent")

    [device] = discover_devices(tmp_path, memory_bytes=None)

    assert (device.capabilities.pci_vendor_id, device.capabilities.pci_device_id) == (0, 0)


@pytest.mark.posix_only
def test_discover_devices_decodes_the_concrete_contract_on_register_map_0_2(tmp_path: Path) -> None:
    """Register map 0.2: OPERATOR_BITMAP is hardware truth (typed INT32 at
    register level, no five-type expansion) and HOST_OPCODE_BITMAP carries
    the host-computed opcodes (AVERAGE = SUM/COUNT divide) separately."""
    write_fake_xdma_device(
        tmp_path,
        register_map_version=RegisterMapVersion(0, 2),
        operator_bitmap=0x1E,
        host_opcode_bitmap=0x20,
        lane_count=4,
        sort_capacity=16,
    )

    device = discover_devices(tmp_path, memory_bytes=None)[0]

    assert device.capabilities.register_map_version == RegisterMapVersion(0, 2)
    assert device.capabilities.supports(OperationCode.SUM, LogicalType.INT32)
    assert not device.capabilities.supports(OperationCode.SUM, LogicalType.FLOAT32)
    assert not device.capabilities.supports(OperationCode.AVERAGE, LogicalType.INT32)
    assert device.capabilities.supports_host_computed(OperationCode.AVERAGE, LogicalType.INT32)
    snapshot = device.read_register_block_snapshot()
    assert snapshot.lane_count == 4
    assert snapshot.host_opcode_bitmap == 0x20
    assert snapshot.sort_capacity == 16


@pytest.mark.posix_only
def test_a_discovered_device_bounds_addresses_by_the_memory_its_caller_states(tmp_path: Path) -> None:
    """The registers do not state the board's memory, so discovery takes it
    from the caller and every address the device is given is checked
    against it. A device left at None never had the wrap guard on."""
    from dau_driver.device import write_address
    from dau_driver.errors import RegisterAccessError

    write_fake_xdma_device(tmp_path)
    [device] = discover_devices(tmp_path, memory_bytes=1 << 20)

    assert device.memory_bytes == 1 << 20
    with pytest.raises(RegisterAccessError, match="past the device"):
        write_address(device, RegisterOffset.INPUT_ADDRESS_LOW, RegisterOffset.INPUT_ADDRESS_HIGH, 1 << 20)
    with pytest.raises(TransferValidationError, match="past the device"):
        device.prepare_transfer(DmaDirection.H2C, device_address=(1 << 20) - 64, byte_count=128)


@pytest.mark.posix_only
def test_identify_device_supports_register_window_offset(tmp_path: Path) -> None:
    paths = write_fake_xdma_device(tmp_path, register_window_offset=0x1000)

    device = identify_device(paths.user, memory_bytes=None)

    assert device.register_window_offset == 0x1000
    assert device.read_register(RegisterOffset.MAGIC) == DAU_MAGIC_WORD
    assert device.capabilities.platform_id == "PRB1"


@pytest.mark.posix_only
def test_identify_device_retries_transient_zero_magic_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # the first AXI-Lite reads after a PCIe rescan can transiently return 0
    # before the link settles; the window probe must retry rather than raise
    # WrongBitstreamError on a healthy shell
    from dau_driver import linux_xdma
    from dau_driver.capability_decode import REGISTER_WINDOW_OFFSETS

    paths = write_fake_xdma_device(tmp_path, register_window_offset=0x1000)
    real_read_u32 = linux_xdma.read_u32
    reads = {"n": 0}

    def flaky_read_u32(path: Path, offset: int) -> int:
        reads["n"] += 1
        # zero out the first full window sweep, then read for real
        if reads["n"] <= len(REGISTER_WINDOW_OFFSETS):
            return 0
        return real_read_u32(path, offset)

    monkeypatch.setattr(linux_xdma, "read_u32", flaky_read_u32)

    device = identify_device(paths.user, memory_bytes=None)

    assert device.register_window_offset == 0x1000
    assert device.read_register(RegisterOffset.MAGIC) == DAU_MAGIC_WORD


@pytest.mark.posix_only
def test_identify_device_reports_unadvertised_metadata_honestly(tmp_path: Path) -> None:
    user_path = tmp_path / "xdma0_user"
    h2c_path = tmp_path / "xdma0_h2c_0"
    c2h_path = tmp_path / "xdma0_c2h_0"
    register_image = bytearray(0x1100)
    struct.pack_into("<I", register_image, 0x1000 + int(RegisterOffset.MAGIC), DAU_MAGIC_WORD)
    struct.pack_into("<I", register_image, 0x1000 + int(RegisterOffset.REGISTER_MAP_VERSION), 0xFFFF_FFFF)
    struct.pack_into("<I", register_image, 0x1000 + int(RegisterOffset.STREAM_PROTOCOL_VERSION), StreamProtocolVersion(0, 1).to_u32())
    struct.pack_into("<I", register_image, 0x1000 + int(RegisterOffset.PLATFORM_ID), 0xFFFF_FFFF)
    struct.pack_into("<I", register_image, 0x1000 + int(RegisterOffset.OPERATOR_BITMAP), 1 << OperationCode.AVERAGE)
    user_path.write_bytes(register_image)
    h2c_path.write_bytes(b"")
    c2h_path.write_bytes(b"")

    device = identify_device(user_path, memory_bytes=None)

    assert device.register_window_offset == 0x1000
    # the platform word is all-ones, so the device identifies as NOTHING.
    # This asserted a board id -- in a test named for reporting unadvertised
    # metadata honestly -- which is how a dead aperture came to be reported
    # as a working Artix.
    assert device.capabilities.platform_id == ""
    # the shell decodes MAGIC (so the path is healthy) but not this offset:
    # report that it said nothing rather than inventing a version for it
    assert device.capabilities.register_map_version == RegisterMapVersion(0, 0)


@pytest.mark.posix_only
def test_an_undecoded_operator_word_advertises_nothing(tmp_path: Path) -> None:
    """MAGIC reads, so the path is healthy, but the operator word is
    all-ones. Read literally that word claims every opcode the encoding has
    a bit for — including AVERAGE, which is host-computed and must never be
    submitted to a device. Silence is the only honest decode."""
    user_path = tmp_path / "xdma0_user"
    (tmp_path / "xdma0_h2c_0").write_bytes(b"")
    (tmp_path / "xdma0_c2h_0").write_bytes(b"")
    register_image = bytearray(0x1100)
    struct.pack_into("<I", register_image, 0x1000 + int(RegisterOffset.MAGIC), DAU_MAGIC_WORD)
    for offset in (
        RegisterOffset.REGISTER_MAP_VERSION,
        RegisterOffset.STREAM_PROTOCOL_VERSION,
        RegisterOffset.PLATFORM_ID,
        RegisterOffset.OPERATOR_BITMAP,
    ):
        struct.pack_into("<I", register_image, 0x1000 + int(offset), 0xFFFF_FFFF)
    user_path.write_bytes(register_image)

    device = identify_device(user_path, memory_bytes=None)

    assert device.capabilities.operators == ()
    assert OperationCode.AVERAGE not in {operator.opcode for operator in device.capabilities.operators}


@pytest.mark.posix_only
def test_device_decodes_status_and_counters_from_register_block(tmp_path: Path) -> None:
    write_fake_xdma_device(
        tmp_path,
        status=0b0111,
        last_error=0x42,
        h2c_bytes=0x1_0000_0040,
        c2h_bytes=0x2_0000_0080,
        rows=0x3_0000_0007,
        batches=9,
        stalls=13,
    )
    device = discover_devices(tmp_path, memory_bytes=None)[0]

    status = device.read_status()
    counters = device.read_counters()

    assert status.raw_status == 0b0111
    assert status.last_error == 0x42
    assert counters.h2c_bytes == 0x1_0000_0040
    assert counters.c2h_bytes == 0x2_0000_0080
    assert counters.rows == 0x3_0000_0007
    assert counters.batches == 9
    assert counters.stalls == 13


@pytest.mark.posix_only
def test_device_reads_register_block_snapshot_from_dau_core_contract(tmp_path: Path) -> None:
    write_fake_xdma_device(
        tmp_path,
        platform_id="PRB1",
        status=0b0011,
        last_error=0x24,
        h2c_bytes=0x1000_0040,
        c2h_bytes=0x2000_0080,
        rows=0x3000_0007,
        batches=11,
        stalls=17,
    )
    device = discover_devices(tmp_path, memory_bytes=None)[0]

    assert device.read_register_block_snapshot() == RegisterBlockSnapshot(
        platform_id="PRB1",
        register_map_version=CURRENT_REGISTER_MAP_VERSION,
        stream_protocol_version=StreamProtocolVersion(0, 1),
        status=0b0011,
        operator_bitmap=1 << OperationCode.AVERAGE,
        last_error=0x24,
        h2c_bytes=0x1000_0040,
        c2h_bytes=0x2000_0080,
        rows=0x3000_0007,
        batches=11,
        stalls=17,
    )


def test_read_u64_uses_two_u32_register_reads_for_xdma_user_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user_path = tmp_path / "xdma0_user"
    user_path.write_bytes(b"")
    reads: list[tuple[int, int, str]] = []

    def fake_read_register_bytes(path: Path, offset: int, byte_count: int, offset_name: str) -> bytes:
        assert path == user_path
        reads.append((offset, byte_count, offset_name))
        values = {0x1014: 0x89ABCDEF, 0x1018: 0x01234567}
        return struct.pack("<I", values[offset])

    monkeypatch.setattr(device_module, "_read_register_bytes", fake_read_register_bytes)

    assert device_module.read_u64(user_path, 0x1014) == 0x01234567_89ABCDEF
    assert reads == [(0x1014, 4, "0x1014"), (0x1018, 4, "0x1018")]


@pytest.mark.posix_only
def test_device_bar_health_check_reports_all_ones_for_selected_register(tmp_path: Path) -> None:
    paths = write_fake_xdma_device(tmp_path, status=0xFFFF_FFFF)
    device = identify_device(paths.user, memory_bytes=None)

    with pytest.raises(UnhealthyBarError, match="STATUS.*all ones"):
        device.check_bar_health(offsets=(RegisterOffset.STATUS,))


@pytest.mark.posix_only
def test_a_device_holds_its_register_node_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One open per access mode for the device's lifetime, not one per
    register access; close releases them, and the next access reopens."""
    import os

    paths = write_fake_xdma_device(tmp_path)
    device = identify_device(paths.user, memory_bytes=None)
    opened: list[int] = []
    real_open = os.open

    def counting_open(path, flags, *args):
        if Path(path) == paths.user:
            opened.append(flags)
        return real_open(path, flags, *args)

    monkeypatch.setattr(device_module.os, "open", counting_open)
    for _ in range(5):
        device.read_register(RegisterOffset.MAGIC)
        device.write_register(RegisterOffset.JOB_CONTROL, 0)
    assert device.resolved_transport is device.resolved_transport
    assert sorted(opened) == sorted([os.O_RDONLY, os.O_WRONLY])

    device.close()
    device.read_register(RegisterOffset.MAGIC)
    assert opened.count(os.O_RDONLY) == 2


@pytest.mark.posix_only
def test_device_validates_dma_transfer_shape_before_real_xdma_io(tmp_path: Path) -> None:
    write_fake_xdma_device(tmp_path)
    device = discover_devices(tmp_path, memory_bytes=1 << 32)[0]

    transfer = device.prepare_transfer(DmaDirection.H2C, device_address=0x1000, byte_count=4096)

    assert transfer.direction == DmaDirection.H2C
    assert transfer.device_address == 0x1000
    assert transfer.byte_count == 4096
    assert transfer.channel_path == tmp_path / "xdma0_h2c_0"

    with pytest.raises(TransferValidationError, match="aligned"):
        device.prepare_transfer(DmaDirection.H2C, device_address=0x1003, byte_count=4096)

    with pytest.raises(TransferValidationError, match="max_transfer_bytes"):
        device.prepare_transfer(DmaDirection.C2H, device_address=0x1000, byte_count=device.capabilities.dma.max_transfer_bytes + 64)


def _sysfs_owner(root: Path, bdf: str, node: str) -> None:
    xdma = root / bdf / "xdma"
    xdma.mkdir(parents=True)
    (xdma / node).touch()


def test_a_fake_device_is_identified_by_its_node_and_says_so(tmp_path: Path) -> None:
    from dau_driver import DeviceIdentity
    from dau_driver.testing import FakeTransport, fake_device

    identity = fake_device(tmp_path, FakeTransport()).identity

    assert identity == DeviceIdentity("node", "xdma0")
    assert str(identity) == "node:xdma0"


@pytest.mark.posix_only
def test_endpoint_for_devnode_reads_the_owning_pci_device_from_sysfs(tmp_path: Path) -> None:
    from dau_driver.linux_xdma import endpoint_for_devnode

    _sysfs_owner(tmp_path, "0000:04:00.0", "xdma0_user")
    _sysfs_owner(tmp_path, "0000:05:00.0", "xdma1_user")

    assert endpoint_for_devnode(Path("/dev/xdma0_user"), sysfs_root=tmp_path) == "0000:04:00.0"
    assert endpoint_for_devnode(Path("/dev/xdma1_user"), sysfs_root=tmp_path) == "0000:05:00.0"
    assert endpoint_for_devnode(Path("/dev/xdma2_user"), sysfs_root=tmp_path) is None
    assert endpoint_for_devnode(Path("/dev/xdma0_user"), sysfs_root=tmp_path / "absent") is None
    # a node two endpoints claim is not resolved by picking one
    _sysfs_owner(tmp_path, "0000:06:00.0", "xdma0_user")
    assert endpoint_for_devnode(Path("/dev/xdma0_user"), sysfs_root=tmp_path) is None


@pytest.mark.posix_only
def test_a_discovered_linux_device_is_identified_by_its_pci_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dau_driver import DeviceIdentity, linux_xdma

    write_fake_xdma_device(tmp_path)
    [device] = discover_devices(tmp_path, memory_bytes=None)
    sysfs = tmp_path / "sys"
    monkeypatch.setattr(linux_xdma, "DEFAULT_SYSFS_PCI_ROOT", sysfs)

    assert device.identity == DeviceIdentity("node", "xdma0"), "no sysfs: the node name, marked as such"
    _sysfs_owner(sysfs, "0000:04:00.0", "xdma0_user")
    assert device.identity == DeviceIdentity("bdf", "0000:04:00.0")
    assert str(device.identity) == "bdf:0000:04:00.0"
    # the macOS backend has no sysfs to ask; its devnode paths are not files
    macos = dataclasses.replace(device, backend="macos-xdma", user_path=Path("macos-xdma0_bar0_user"))
    assert macos.identity == DeviceIdentity("node", "xdma0")


def write_fake_xdma_device(
    root: Path,
    *,
    index: int = 0,
    magic: int = DAU_MAGIC_WORD,
    platform_id: str = "PRB1",
    register_map_version: RegisterMapVersion | None = None,
    stream_protocol_version: StreamProtocolVersion | None = None,
    operator_bitmap: int = 1 << OperationCode.AVERAGE,
    lane_count: int = 0,
    host_opcode_bitmap: int = 0,
    sort_capacity: int = 0,
    status: int = 0,
    last_error: int = 0,
    h2c_bytes: int = 0,
    c2h_bytes: int = 0,
    rows: int = 0,
    batches: int = 0,
    stalls: int = 0,
    register_window_offset: int = 0,
) -> FakeXdmaPaths:
    if register_map_version is None:
        register_map_version = CURRENT_REGISTER_MAP_VERSION
    if stream_protocol_version is None:
        stream_protocol_version = StreamProtocolVersion(0, 1)

    user_path = root / f"xdma{index}_user"
    h2c_path = root / f"xdma{index}_h2c_0"
    c2h_path = root / f"xdma{index}_c2h_0"

    register_image = bytearray(register_window_offset + 256)
    write_u32(register_image, register_window_offset, RegisterOffset.MAGIC, magic)
    write_u32(register_image, register_window_offset, RegisterOffset.REGISTER_MAP_VERSION, register_map_version.to_u32())
    write_u32(register_image, register_window_offset, RegisterOffset.STREAM_PROTOCOL_VERSION, stream_protocol_version.to_u32())
    write_u32(register_image, register_window_offset, RegisterOffset.PLATFORM_ID, int.from_bytes(platform_id.encode("ascii"), "little"))
    write_u32(register_image, register_window_offset, RegisterOffset.STATUS, status)
    write_u32(register_image, register_window_offset, RegisterOffset.OPERATOR_BITMAP, operator_bitmap)
    write_u32(register_image, register_window_offset, RegisterOffset.LANE_COUNT, lane_count)
    write_u32(register_image, register_window_offset, RegisterOffset.HOST_OPCODE_BITMAP, host_opcode_bitmap)
    write_u32(register_image, register_window_offset, RegisterOffset.SORT_CAPACITY, sort_capacity)
    write_u32(register_image, register_window_offset, RegisterOffset.LAST_ERROR, last_error)
    write_u64(register_image, register_window_offset, RegisterOffset.H2C_BYTES_LOW, h2c_bytes)
    write_u64(register_image, register_window_offset, RegisterOffset.C2H_BYTES_LOW, c2h_bytes)
    write_u64(register_image, register_window_offset, RegisterOffset.ROWS_LOW, rows)
    write_u32(register_image, register_window_offset, RegisterOffset.BATCHES, batches)
    write_u32(register_image, register_window_offset, RegisterOffset.STALLS, stalls)
    user_path.write_bytes(register_image)
    h2c_path.write_bytes(b"")
    c2h_path.write_bytes(b"")

    return FakeXdmaPaths(user=user_path, h2c=h2c_path, c2h=c2h_path)


def write_u32(register_image: bytearray, register_window_offset: int, offset: RegisterOffset, value: int) -> None:
    struct.pack_into("<I", register_image, register_window_offset + int(offset), value)


def write_u64(register_image: bytearray, register_window_offset: int, offset: RegisterOffset, value: int) -> None:
    struct.pack_into("<Q", register_image, register_window_offset + int(offset), value)
