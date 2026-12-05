"""The host end of the handle table, against a transport that models the
shell's.

``dau_build.tests.test_handle_table_sim`` asserts these same four claims from
inside the RTL, driving the table's ports directly. This asserts them from the
other end of the wire: the only thing the host may do is write the aperture,
and a live handle has to resolve, a freed one has to be refused, a recycled
slot has to refuse the previous generation, and an unarmed job has to be
refused -- all of it produced by the register sequence the driver actually
emits, not by a host-side check standing in for the device.
"""

from __future__ import annotations

import pytest
from dau_core.registers import (
    HandleFaultCode,
    HandleTableControlFlag,
    HandleTableRegisterOffset,
    JobControlFlag,
    JobStatusFlag,
    RegisterOffset,
    SortFaultCode,
    SortRegisterOffset,
)

from dau_driver.handle_table import HandleFaultError, HandleTable, HandleTableError, SortedTable
from dau_driver.pipeline_execution import PipelineJobError
from dau_driver.scan_execution import ScanBatch
from dau_driver.storage import StaleHandleError, StorageAllocator
from dau_driver.testing import FakeTransport, fake_device

CAPACITY = 4
ROW_BYTES = 8
ROWS = 8


class HandleTableTransport(FakeTransport):
    """``dau_shell_handle_table`` plus the shell's job close-out, in Python.

    Entries live exactly as the RTL's do -- a live bit, a base, a length, a
    generation -- and a job start resolves ``JOB_HANDLE_*`` against them before
    anything else happens. A refused job sets ERROR with the fault code in
    LAST_ERROR and records NO run, which is how a test can tell a refusal from
    a job that ran and produced nothing.
    """

    def __init__(self, capacity: int = CAPACITY, *, datapath_error: int = 0) -> None:
        super().__init__()
        self.capacity = capacity
        self.entries: dict[int, tuple[int, int, int]] = {}  # slot -> (base, length, generation)
        self.runs: list[tuple[int, int]] = []  # (base, length) of every job that actually read
        # a core's own error code, reported by a job that RESOLVED and ran: the
        # shell's error mux ranks a refusal above it, so it can only be seen
        # once the handle was good
        self.datapath_error = datapath_error

    def write_u32(self, offset: int, value: int) -> None:
        super().write_u32(offset, value)
        if offset == int(HandleTableRegisterOffset.CONTROL):
            self._commit(value)
        elif offset == int(RegisterOffset.JOB_CONTROL) and value & int(JobControlFlag.START):
            self._start()

    def read_u32(self, offset: int) -> int:
        if offset == int(RegisterOffset.JOB_STATUS):
            status = int(JobStatusFlag.DONE)
            return status | int(JobStatusFlag.ERROR) if self.registers.get(int(RegisterOffset.LAST_ERROR)) else status
        return super().read_u32(offset)

    def _staged(self) -> tuple[int, int, int, int]:
        base = self.registers.get(int(HandleTableRegisterOffset.BASE_LOW), 0) | (
            self.registers.get(int(HandleTableRegisterOffset.BASE_HIGH), 0) << 32
        )
        return (
            self.registers.get(int(HandleTableRegisterOffset.INDEX), 0),
            base,
            self.registers.get(int(HandleTableRegisterOffset.LENGTH), 0),
            self.registers.get(int(HandleTableRegisterOffset.GENERATION), 0),
        )

    def _commit(self, control: int) -> None:
        index, base, length, generation = self._staged()
        if index >= self.capacity:
            return  # out of range: the RTL programs nothing
        if control & int(HandleTableControlFlag.FREE):  # free outranks install
            self.entries.pop(index, None)
        elif control & int(HandleTableControlFlag.INSTALL):
            self.entries[index] = (base, length, generation)

    def _start(self) -> None:
        handle_id = self.registers.get(int(HandleTableRegisterOffset.JOB_HANDLE_ID), 0)
        generation = self.registers.get(int(HandleTableRegisterOffset.JOB_HANDLE_GENERATION), 0)
        length = self.registers.get(int(RegisterOffset.INPUT_LENGTH_LOW), 0)
        entry = self.entries.get(handle_id)
        if handle_id >= self.capacity:
            fault = HandleFaultCode.BAD_ID
        elif entry is None or entry[2] != generation:
            fault = HandleFaultCode.STALE
        elif length > entry[1]:
            fault = HandleFaultCode.OUT_OF_BOUNDS
        else:
            self.registers[int(RegisterOffset.LAST_ERROR)] = self.datapath_error
            self.runs.append((entry[0], length))
            return
        self.registers[int(RegisterOffset.LAST_ERROR)] = int(fault)


def _table(tmp_path, transport=None, *, capacity=CAPACITY, tier_bytes=1 << 20, align=64):
    transport = transport if transport is not None else HandleTableTransport(capacity)
    device = fake_device(tmp_path, transport)
    allocator = StorageAllocator(tier="ddr-onboard", capacity_bytes=tier_bytes, align=align)
    return HandleTable(device, allocator, capacity=capacity), allocator, transport


def _run(table, handle, **kwargs):
    return table.run_resident_scan(handle, row_count=ROWS, row_bytes=ROW_BYTES, collect=lambda _d: "collected", **kwargs)


def test_a_live_handle_resolves_to_its_region(tmp_path) -> None:
    """The baseline the refusals are measured against: the allocator's grant
    is programmed into the slot, the job names the handle instead of an
    address, and the read lands on the region the allocator handed out."""
    table, allocator, transport = _table(tmp_path)
    handle = allocator.allocate(ROWS * ROW_BYTES)
    table.install(handle)

    assert _run(table, handle) == ["collected"]
    assert transport.runs == [(handle.base, ROWS * ROW_BYTES)]
    assert transport.h2c_writes == [], "a resident run stages nothing"
    # the job named a handle, not an address: INPUT_ADDRESS was never written
    assert int(RegisterOffset.INPUT_ADDRESS_LOW) not in transport.registers


def test_a_freed_handle_is_refused(tmp_path) -> None:
    """Freeing the slot stops it resolving even though the memory is untouched
    and the base the handle used to mean still reads fine."""
    table, allocator, transport = _table(tmp_path)
    handle = allocator.allocate(ROWS * ROW_BYTES)
    table.install(handle)
    table.free(handle)

    with pytest.raises(HandleFaultError) as raised:
        _run(table, handle)
    assert raised.value.code is HandleFaultCode.STALE
    assert transport.runs == [], "a refused job must not have read anything"


def test_a_recycled_slot_refuses_the_previous_generation(tmp_path) -> None:
    """THE CASE THE TABLE EXISTS FOR. The allocator recycles the id, so the
    second allocation lands in the same SLOT over a different region. The first
    caller's handle is byte-for-byte what it always was and its base still
    reads -- the generation is the only thing that can refuse it. It does, and
    the reissued handle reaches the new tenant's region, proving the slot was
    really reused underneath."""
    table, allocator, transport = _table(tmp_path)
    first = allocator.allocate(ROWS * ROW_BYTES)
    table.install(first)
    table.free(first)
    allocator.free(first)
    second = allocator.allocate(ROWS * ROW_BYTES)
    assert second.id == first.id and second.generation != first.generation
    table.install(second)

    with pytest.raises(HandleFaultError) as raised:
        _run(table, first)
    assert raised.value.code is HandleFaultCode.STALE
    assert transport.runs == []

    assert _run(table, second) == ["collected"]
    assert transport.runs == [(second.base, ROWS * ROW_BYTES)]


def test_an_unarmed_job_handle_is_refused(tmp_path) -> None:
    """Generation zero is one the allocator never issues, so a host that
    starts a job without arming a handle is refused rather than quietly
    reading slot zero -- which is live here, and would otherwise answer."""
    table, allocator, transport = _table(tmp_path)
    handle = allocator.allocate(ROWS * ROW_BYTES)
    table.install(handle)
    assert handle.id == 0 and transport.entries[0][2] == handle.generation

    device = table.device
    device.write_register(RegisterOffset.INPUT_LENGTH_LOW, ROWS * ROW_BYTES)
    device.write_register(RegisterOffset.JOB_CONTROL, int(JobControlFlag.START))
    assert transport.registers[int(RegisterOffset.LAST_ERROR)] == int(HandleFaultCode.STALE)
    assert transport.runs == []


def test_a_job_longer_than_the_grant_is_refused(tmp_path) -> None:
    """The grant bounds the read: asking past it would walk into whatever
    follows the region, the same wrong answer by a different route."""
    table, allocator, transport = _table(tmp_path)
    handle = allocator.allocate(ROWS * ROW_BYTES)
    table.install(handle)

    with pytest.raises(HandleFaultError) as raised:
        table.run_resident_scan(handle, row_count=ROWS * 2, row_bytes=ROW_BYTES, collect=lambda _d: None)
    assert raised.value.code is HandleFaultCode.OUT_OF_BOUNDS
    assert transport.runs == []


def test_an_id_past_the_table_is_refused_before_the_device_sees_it(tmp_path) -> None:
    """A slot the built table does not have is a fault on silicon (BAD_ID) and
    a refusal here, because capacity is a design fact the host was told, not
    one it discovers -- and the cheapest place to learn a personality is too
    small is before the run."""
    table, allocator, _ = _table(tmp_path, capacity=2, tier_bytes=1 << 20)
    for _ in range(3):
        handle = allocator.allocate(64)
    assert handle.id >= 2
    with pytest.raises(HandleTableError, match="names no slot"):
        table.install(handle)


def test_installing_a_stale_handle_is_a_host_bug_not_a_device_refusal(tmp_path) -> None:
    """The host allocator's generation is the authority for what a slot is
    programmed from. Installing a handle it will not resolve would teach the
    device a grant the host does not believe in -- the one direction the
    generation check cannot catch, since the device would then agree."""
    table, allocator, transport = _table(tmp_path)
    handle = allocator.allocate(4096)
    allocator.free(handle)
    with pytest.raises(StaleHandleError):
        table.install(handle)
    assert transport.entries == {}, "nothing may be programmed from a handle the allocator refuses"


def test_freeing_a_slot_works_after_the_allocator_released_the_span(tmp_path) -> None:
    """Freeing a slot can only make the table refuse more, so it must not
    depend on the allocator still holding the handle: a caller who released
    host-side first would otherwise be unable to close the device-side hole at
    all, which is the exposure inverted."""
    table, allocator, transport = _table(tmp_path)
    handle = allocator.allocate(4096)
    table.install(handle)
    allocator.free(handle)
    table.free(handle)
    assert transport.entries == {}


def test_the_install_sequence_stages_the_whole_grant_before_committing(tmp_path) -> None:
    """A commit is a pulse over whatever is staged, so every field has to be
    written first. A half-staged entry commits a grant made of one allocation's
    base and another's length."""
    table, allocator, transport = _table(tmp_path)
    handle = allocator.allocate(4096)
    table.install(handle)

    assert transport.registers[int(HandleTableRegisterOffset.INDEX)] == handle.id
    assert transport.registers[int(HandleTableRegisterOffset.BASE_LOW)] == handle.base & 0xFFFF_FFFF
    assert transport.registers[int(HandleTableRegisterOffset.BASE_HIGH)] == handle.base >> 32
    assert transport.registers[int(HandleTableRegisterOffset.LENGTH)] == handle.capacity
    assert transport.registers[int(HandleTableRegisterOffset.GENERATION)] == handle.generation
    assert transport.entries[handle.id] == (handle.base, handle.capacity, handle.generation)


def test_a_datapath_error_is_not_reported_as_a_handle_fault(tmp_path) -> None:
    """The refusal type is only worth having if it means what it says: a code
    from a core is a job that RAN, and calling that a stale handle would send
    a caller looking for an allocation bug that is not there."""
    transport = HandleTableTransport(datapath_error=0x03)  # a core code
    table, allocator, _ = _table(tmp_path, transport)
    handle = allocator.allocate(ROWS * ROW_BYTES)
    table.install(handle)

    with pytest.raises(PipelineJobError) as raised:
        _run(table, handle)
    assert not isinstance(raised.value, HandleFaultError)
    assert raised.value.last_error == 0x03
    assert transport.runs, "a datapath error means the job ran, which is the whole distinction"


def test_repeats_amortize_one_staging_over_many_jobs(tmp_path) -> None:
    """The residency claim itself, through a handle: the rows are staged once
    and the job runs against the same grant repeatedly, arming it once."""
    table, allocator, transport = _table(tmp_path)
    handle = allocator.allocate(ROWS * ROW_BYTES)
    allocator.stage(table.device, handle, bytes(ROWS * ROW_BYTES))
    table.install(handle)

    assert _run(table, handle, repeats=3) == ["collected"] * 3
    assert len(transport.h2c_writes) == 1, "one staging, three jobs"
    assert transport.runs == [(handle.base, ROWS * ROW_BYTES)] * 3


def test_an_off_grid_length_is_refused_before_it_becomes_a_length_gate_fault(tmp_path) -> None:
    """The shell's 0xFE length gate fires before the table is asked, so an
    off-grid length would arrive as a fault that says nothing about the
    handle."""
    table, allocator, _ = _table(tmp_path)
    handle = allocator.allocate(4096)
    table.install(handle)
    with pytest.raises(ValueError, match="DMA grid"):
        table.run_resident_scan(handle, row_count=3, row_bytes=ROW_BYTES, collect=lambda _d: None)


def test_an_unaligned_grant_never_becomes_a_slot(tmp_path) -> None:
    """A finer-grained allocator can hand out a base the DMA path cannot read
    from, and through a handle nobody ever writes that address down to notice.
    Refuse it where the mistake is still cheap, as the raw-address runner
    does."""
    transport = HandleTableTransport()
    device = fake_device(tmp_path, transport)
    allocator = StorageAllocator(tier="ddr-onboard", capacity_bytes=1 << 20, align=8)
    table = HandleTable(device, allocator, capacity=CAPACITY)
    allocator.allocate(8)
    handle = allocator.allocate(64)
    assert handle.base % 64
    with pytest.raises(HandleTableError, match="aligned"):
        table.install(handle)
    assert transport.entries == {}


def test_a_capacity_of_zero_is_not_a_table(tmp_path) -> None:
    _, allocator, transport = _table(tmp_path)
    with pytest.raises(ValueError, match="capacity must be positive"):
        HandleTable(fake_device(tmp_path, transport), allocator, capacity=0)


class OverlappingHandleTransport(HandleTableTransport):
    """JOB_STATUS reports DONE only once the NEXT batch's H2C write has
    landed (the last job completes unconditionally), as the raw-address
    runner's test does: a runner that staged only after the job finished
    would time out here, so a green run proves the two grants ping-pong."""

    def __init__(self, total_batches: int) -> None:
        super().__init__()
        self.total = total_batches
        # set by a test whose staging fails: the running job then finishes
        # on its own, as a real one would, and the runner's drain sees it
        self.finish_current = False
        self.status_polls = 0

    def read_u32(self, offset: int) -> int:
        if offset == int(RegisterOffset.JOB_STATUS):
            self.status_polls += 1
            if self.registers.get(int(RegisterOffset.LAST_ERROR)):
                return int(JobStatusFlag.DONE) | int(JobStatusFlag.ERROR)
            required = min(len(self.runs) + 1, self.total)
            return int(JobStatusFlag.DONE) if self.finish_current or len(self.h2c_writes) >= required else 0
        return super().read_u32(offset)


def _batches(rows_per_batch, row_bytes=ROW_BYTES):
    return [ScanBatch(payload=bytes(rows * row_bytes), row_count=rows) for rows in rows_per_batch]


def _pair(table, allocator, grant_rows=64):
    first, second = allocator.allocate(grant_rows * ROW_BYTES), allocator.allocate(grant_rows * ROW_BYTES)
    table.install(first)
    table.install(second)
    return first, second


def test_batches_ping_pong_between_two_grants_and_overlap_staging(tmp_path) -> None:
    """Each batch is staged into its grant's region through the allocator,
    the job names that grant (never an address), the next batch lands while
    the job runs, and the results come back in batch order."""
    table, allocator, transport = _table(tmp_path, OverlappingHandleTransport(total_batches=3))
    first, second = _pair(table, allocator)
    armed = []

    def collect(_device):
        armed.append(transport.registers[int(HandleTableRegisterOffset.JOB_HANDLE_ID)])
        return len(armed) - 1

    results = table.run_scan_batches(_batches([8, 16, 8]), (first, second), row_bytes=ROW_BYTES, collect=collect, timeout_seconds=5.0)

    assert results == [0, 1, 2]
    assert [address for address, _ in transport.h2c_writes] == [first.base, second.base, first.base]
    assert transport.runs == [(first.base, 64), (second.base, 128), (first.base, 64)]
    assert armed == [first.id, second.id, first.id]
    assert int(RegisterOffset.INPUT_ADDRESS_LOW) not in transport.registers, "a handle job never names an address"


def test_a_lazy_batch_iterator_is_consumed_one_ahead(tmp_path) -> None:
    table, allocator, transport = _table(tmp_path, OverlappingHandleTransport(total_batches=2))
    first, second = _pair(table, allocator)
    produced = []

    def lazy():
        for rows in (8, 24):
            produced.append(rows)
            yield ScanBatch(payload=bytes(rows * ROW_BYTES), row_count=rows)

    results = table.run_scan_batches(lazy(), (first, second), row_bytes=ROW_BYTES, collect=lambda _d: transport.runs[-1][1], timeout_seconds=5.0)
    assert results == [64, 192] and produced == [8, 24]


@pytest.mark.parametrize(
    ("batches", "message"),
    [
        (_batches([3]), "DMA grid"),
        ([ScanBatch(payload=bytes(8 * ROW_BYTES - 1), row_count=8)], "not row_count"),
        ([ScanBatch(payload=b"", row_count=0)], "zero rows"),
    ],
)
def test_a_batch_the_shell_would_refuse_is_refused_before_it_moves(tmp_path, batches, message) -> None:
    table, allocator, transport = _table(tmp_path)
    first, second = _pair(table, allocator)
    with pytest.raises(ValueError, match=message):
        table.run_scan_batches(batches, (first, second), row_bytes=ROW_BYTES, collect=lambda _d: None, timeout_seconds=5.0)
    assert transport.h2c_writes == [] and transport.runs == []


def test_one_grant_is_not_a_pair(tmp_path) -> None:
    table, allocator, _ = _table(tmp_path)
    handle = allocator.allocate(64)
    with pytest.raises(ValueError, match="two slots"):
        table.run_scan_batches(_batches([8]), (handle, handle), row_bytes=ROW_BYTES, collect=lambda _d: None)


def test_a_batch_past_its_grant_is_refused_by_the_allocator_before_the_dma(tmp_path) -> None:
    table, allocator, transport = _table(tmp_path)
    first, second = _pair(table, allocator, grant_rows=8)
    with pytest.raises(ValueError, match="exceeds the handle"):
        table.run_scan_batches(_batches([16]), (first, second), row_bytes=ROW_BYTES, collect=lambda _d: None, timeout_seconds=5.0)
    assert transport.h2c_writes == []


def test_a_grant_released_mid_stream_stops_the_stream(tmp_path) -> None:
    """The host frees the second grant while the first job runs. Staging
    into it goes through the allocator, which no longer resolves the handle,
    and the failure surfaces from the running job's wait rather than after a
    timeout -- with nothing collected for the batches that did run."""
    table, allocator, transport = _table(tmp_path, OverlappingHandleTransport(total_batches=3))
    first, second = _pair(table, allocator)

    def lazy():
        yield ScanBatch(payload=bytes(8 * ROW_BYTES), row_count=8)
        allocator.free(second)
        transport.finish_current = True
        yield ScanBatch(payload=bytes(8 * ROW_BYTES), row_count=8)
        yield ScanBatch(payload=bytes(8 * ROW_BYTES), row_count=8)

    with pytest.raises(StaleHandleError):
        table.run_scan_batches(lazy(), (first, second), row_bytes=ROW_BYTES, collect=lambda _d: None, timeout_seconds=5.0)
    assert [address for address, _ in transport.h2c_writes] == [first.base], "the freed grant received no bytes"


def test_a_staging_failure_waits_for_the_running_job_before_it_escapes(tmp_path) -> None:
    """The failure is raised from the running job's poll, but only once
    that job is DONE: the caller frees the grants on the way out, and a job
    still reading one would then read the next tenant's bytes."""
    table, allocator, transport = _table(tmp_path, OverlappingHandleTransport(total_batches=2))
    first, second = _pair(table, allocator)
    polls_at_failure = []

    def lazy():
        yield ScanBatch(payload=bytes(8 * ROW_BYTES), row_count=8)
        polls_at_failure.append(transport.status_polls)
        # the job is NOT done yet; the fake finishes it only after a few polls
        raise RuntimeError("encoder failed")

    original = transport.read_u32

    def finish_after_three_polls(offset):
        if offset == int(RegisterOffset.JOB_STATUS) and polls_at_failure and transport.status_polls >= polls_at_failure[0] + 3:
            transport.finish_current = True
        return original(offset)

    transport.read_u32 = finish_after_three_polls
    with pytest.raises(RuntimeError, match="encoder failed"):
        table.run_scan_batches(lazy(), (first, second), row_bytes=ROW_BYTES, collect=lambda _d: None, timeout_seconds=5.0)
    assert transport.finish_current, "the runner kept polling until the job finished"
    assert transport.status_polls >= polls_at_failure[0] + 3


def test_a_slot_freed_on_the_device_refuses_its_batch(tmp_path) -> None:
    """The device side of the same story: the slot is freed on the table but
    the host still holds the handle, so the bytes land (the allocator still
    believes in the grant) and the JOB is refused, as HandleFaultError."""
    table, allocator, transport = _table(tmp_path)
    first, second = _pair(table, allocator)
    table.free(second)

    with pytest.raises(HandleFaultError) as raised:
        table.run_scan_batches(_batches([8, 8, 8]), (first, second), row_bytes=ROW_BYTES, collect=lambda _d: None, timeout_seconds=5.0)
    assert raised.value.code is HandleFaultCode.STALE
    assert transport.runs == [(first.base, 64)], "the first batch ran; the second was refused, not read"


def test_a_yielding_poll_sleeps_between_status_reads_instead_of_spinning(tmp_path, monkeypatch) -> None:
    """A spinning poll holds a core the host arm of a split is using; with
    ``poll_yield_seconds`` the runner sleeps between JOB_STATUS reads. Both
    runners take it; the fake finishes the job after a few polls so the
    sleeps are counted, not just possible."""
    import dau_driver.handle_table as module

    naps: list[float] = []
    monkeypatch.setattr(module.time, "sleep", lambda seconds: naps.append(seconds))
    transport = OverlappingHandleTransport(total_batches=1)
    table, allocator, transport = _table(tmp_path, transport)
    handle = allocator.allocate(ROWS * ROW_BYTES)
    table.install(handle)
    original = transport.read_u32

    def finish_after_three_polls(offset):
        if offset == int(RegisterOffset.JOB_STATUS) and transport.status_polls >= 3:
            transport.finish_current = True
        return original(offset)

    transport.read_u32 = finish_after_three_polls
    assert table.run_resident_scan(handle, row_count=ROWS, row_bytes=ROW_BYTES, collect=lambda _d: "ok", poll_yield_seconds=0.0002) == ["ok"]
    assert naps and set(naps) == {0.0002}
    naps.clear()
    transport.finish_current = False
    transport.status_polls = 0
    first, second = _pair(table, allocator)
    table.run_scan_batches(
        _batches([8]), (first, second), row_bytes=ROW_BYTES, collect=lambda _d: None, timeout_seconds=5.0, poll_yield_seconds=0.0005
    )
    assert naps and set(naps) == {0.0005}


def test_a_resident_scan_whose_rows_run_past_memory_is_refused(tmp_path) -> None:
    from dataclasses import replace

    from dau_driver.scan_execution import run_resident_scan
    from dau_driver.testing import FakeTransport, fake_device

    device = replace(fake_device(tmp_path, FakeTransport()), memory_bytes=4096)
    with pytest.raises(ValueError, match="end past the device's 4096 byte memory"):
        run_resident_scan(device, address=4096 - 64, row_count=3, row_bytes=64, collect=lambda _d: None)


class SortTransport(HandleTableTransport):
    """The sort top's job start: the table and the two regions resolved in
    turn, the step it stopped on left in SORT_RESULT, and the engine run
    only when all three answer."""

    BEAT_BYTES = 64

    def __init__(self, *, passes: int = 3, memory_error: bool = False) -> None:
        super().__init__()
        self.passes = passes
        self.memory_error = memory_error

    def _start(self) -> None:
        length = self.registers.get(int(RegisterOffset.INPUT_LENGTH_LOW), 0)
        region_length = -(-length // self.BEAT_BYTES) * self.BEAT_BYTES
        named = (
            (HandleTableRegisterOffset.JOB_HANDLE_ID, HandleTableRegisterOffset.JOB_HANDLE_GENERATION, length),
            (SortRegisterOffset.REGION_A_HANDLE_ID, SortRegisterOffset.REGION_A_HANDLE_GENERATION, region_length),
            (SortRegisterOffset.REGION_B_HANDLE_ID, SortRegisterOffset.REGION_B_HANDLE_GENERATION, region_length),
        )
        self.registers[int(RegisterOffset.RESULT_LENGTH_LOW)] = 0
        for step, (id_offset, generation_offset, needed) in enumerate(named):
            handle_id = self.registers.get(int(id_offset), 0)
            entry = self.entries.get(handle_id)
            fault = None
            if handle_id >= self.capacity:
                fault = HandleFaultCode.BAD_ID
            elif entry is None or entry[2] != self.registers.get(int(generation_offset), 0):
                fault = HandleFaultCode.STALE
            elif needed > entry[1]:
                fault = HandleFaultCode.OUT_OF_BOUNDS
            if fault is not None:
                self.registers[int(RegisterOffset.LAST_ERROR)] = int(fault)
                self.registers[int(SortRegisterOffset.RESULT)] = step << 16
                return
        table = self.entries[self.registers[int(HandleTableRegisterOffset.JOB_HANDLE_ID)]]
        self.runs.append((table[0], length))
        if self.memory_error:
            self.registers[int(RegisterOffset.LAST_ERROR)] = int(SortFaultCode.MEMORY)
            return
        self.registers[int(RegisterOffset.LAST_ERROR)] = 0
        self.registers[int(RegisterOffset.RESULT_LENGTH_LOW)] = length
        # the first pass writes region A and each later one the other region
        self.registers[int(SortRegisterOffset.RESULT)] = (2 << 16) | (self.passes << 8) | ((self.passes - 1) % 2)


def _sort_setup(tmp_path, **transport_kwargs):
    table, allocator, transport = _table(tmp_path, SortTransport(**transport_kwargs), align=4096)
    rows = 1000
    handles = (allocator.allocate(rows * 16), allocator.allocate(rows * 16 + 48), allocator.allocate(rows * 16 + 48))
    for handle in handles:
        table.install(handle)
    return table, allocator, transport, handles, rows


@pytest.mark.parametrize(("passes", "region"), [(1, 1), (2, 2), (3, 1)])
def test_a_sort_job_names_three_handles_and_reports_the_region_with_the_rows(tmp_path, passes, region) -> None:
    table, _, transport, handles, rows = _sort_setup(tmp_path, passes=passes)

    sorted_table = table.run_sort(handles[0], (handles[1], handles[2]), row_count=rows)

    assert sorted_table == SortedTable(region=handles[region], length=rows * 16, passes=passes)
    assert transport.runs == [(handles[0].base, rows * 16)]
    assert transport.registers[int(SortRegisterOffset.REGION_A_HANDLE_ID)] == handles[1].id
    assert transport.registers[int(SortRegisterOffset.REGION_B_HANDLE_GENERATION)] == handles[2].generation


@pytest.mark.parametrize("stale", [0, 1, 2])
def test_a_refused_sort_job_names_the_handle_the_shell_stopped_on(tmp_path, stale) -> None:
    """Any of the three can be the stale one, and the device says which: a
    host that only knew the code could not tell a table that was evicted
    from a region that was handed on."""
    table, allocator, transport, handles, rows = _sort_setup(tmp_path)
    allocator.free(handles[stale])
    table.free(handles[stale])

    with pytest.raises(HandleFaultError) as refused:
        table.run_sort(handles[0], (handles[1], handles[2]), row_count=rows)

    assert refused.value.code is HandleFaultCode.STALE
    assert (refused.value.handle_id, refused.value.generation) == (handles[stale].id, handles[stale].generation)
    assert transport.runs == []


def test_a_region_smaller_than_the_table_refuses_the_sort_job(tmp_path) -> None:
    table, allocator, transport, handles, rows = _sort_setup(tmp_path)
    small = allocator.allocate(rows * 16 - 64)
    table.install(small)

    with pytest.raises(HandleFaultError) as refused:
        table.run_sort(handles[0], (handles[1], small), row_count=rows)

    assert refused.value.code is HandleFaultCode.OUT_OF_BOUNDS and refused.value.handle_id == small.id
    assert transport.runs == []


def test_a_sort_job_that_faults_in_memory_is_a_job_error_not_a_refusal(tmp_path) -> None:
    table, _, transport, handles, rows = _sort_setup(tmp_path, memory_error=True)

    with pytest.raises(PipelineJobError) as failed:
        table.run_sort(handles[0], (handles[1], handles[2]), row_count=rows)

    assert not isinstance(failed.value, HandleFaultError)
    assert failed.value.last_error == int(SortFaultCode.MEMORY)
    assert len(transport.runs) == 1


def test_a_sort_job_needs_three_slots_and_a_row(tmp_path) -> None:
    table, _, _, handles, rows = _sort_setup(tmp_path)

    with pytest.raises(ValueError, match="three slots"):
        table.run_sort(handles[0], (handles[1], handles[1]), row_count=rows)
    with pytest.raises(ValueError, match="row_count"):
        table.run_sort(handles[0], (handles[1], handles[2]), row_count=0)


def test_a_sort_job_refuses_a_region_off_the_4_kib_grid(tmp_path) -> None:
    """The engine lays its bursts out from each base. A base on the 64-byte
    DMA grid only would let one cross a 4 KiB boundary on the memory bus."""
    table, allocator, transport = _table(tmp_path, SortTransport())
    handles = (allocator.allocate(1024), allocator.allocate(1024), allocator.allocate(1024))
    for handle in handles:
        table.install(handle)

    with pytest.raises(HandleTableError, match="4 KiB"):
        table.run_sort(handles[0], (handles[1], handles[2]), row_count=64)
    assert transport.runs == []
