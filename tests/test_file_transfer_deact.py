"""去激活（SCQ=3/7）双向实现测试.

覆盖：
- 子站收到 SCQ=3：整次传输中止并复位（不再是 no-op），文件缓存保留，不回帧；
- 子站收到 SCQ=7：仅中止当前节，滞后 F_AF 不得推进，主站可重新请求该节；
- 主站 ``deactivate_file`` / ``deactivate_section``：发 F_SC(SCQ=3/7, COT=DEACT)
  并清理本地状态（节去激活丢弃半节数据，保留已收齐的节）；
- ``slave_response`` 路由：COT=DEACT 只接受去激活 SCQ。

去激活确认帧的语义无标准原文支撑，按"不推断"原则子站不回任何帧
（见 docs/file_transfer_fls.md §4.5）。
"""

from __future__ import annotations

import asyncio

from core.engine.slave_response import SlaveResponseBuilder
from core.protocol.asdu import ASDU, ASDUBuilder
from core.protocol.file_semantics import resolve
from core.protocol.file_transfer import (
    SCQ_DEACTIVATE_FILE,
    SCQ_DEACTIVATE_SECTION,
    FileTransferMaster,
    FileTransferSlave,
    FileTransferState,
    section_checksum,
)
from core.protocol.types import (
    COT,
    AckFileSection,
    FileReady,
    FileSegment,
    LastSection,
    SectionReady,
)


def _lsq_of(frame: bytes) -> int | None:
    """F_LS(0x7B) 帧的 LSQ 八位组：ASDU 头 9 字节 + NOF(2) + NOS(1) → 偏移 12."""
    return frame[12] if len(frame) > 12 and frame[0] == 0x7B else None


class TestSlaveDeactivate:
    def _slave(self, payload: bytes = b"ABCD") -> tuple[FileTransferSlave, list[bytes]]:
        sent: list[bytes] = []
        slave = FileTransferSlave(1, semantics=resolve("ed1", section_size=2))
        slave.set_callbacks(on_send_asdu=sent.append)
        slave.set_file_data(1, payload)
        return slave, sent

    def test_deactivate_file_resets_transfer_and_keeps_cache(self):
        slave, sent = self._slave()
        slave.handle_file_request(0, 1, 1)   # SELECT → F_FR
        slave.handle_file_request(0, 1, 2)   # REQUEST → F_SR(1)
        sent.clear()

        slave.handle_file_request(0, 1, SCQ_DEACTIVATE_FILE)

        assert sent == []                      # 不回推测性确认帧
        assert slave.state is FileTransferState.IDLE
        assert slave._sections == []
        assert slave._file_data[1] == b"ABCD"  # 文件缓存保留，可重新选择

        slave.handle_file_request(0, 1, 1)
        slave.handle_file_request(0, 1, 2)
        slave.handle_file_request(0, 1, 6)
        assert any(_lsq_of(f) == 3 for f in sent)

    def test_deactivate_section_stops_stale_ack_and_allows_rerequest(self):
        slave, sent = self._slave()
        slave.handle_file_request(0, 1, 1)
        slave.handle_file_request(0, 1, 2)
        slave.handle_file_request(0, 1, 6)          # 发第 1 节（2 节文件）
        assert _lsq_of(sent[-1]) == 3

        slave.handle_file_request(0, 1, SCQ_DEACTIVATE_SECTION)
        sent.clear()
        slave.handle_ack(0, AckFileSection(file_name=1, section_name=1, qualifier=3))

        assert sent == []                           # 滞后确认不得推进到下一节
        assert slave._section_index == 0

        slave.handle_file_request(0, 1, 6)          # 主站重新请求 → 重发第 1 节
        assert any(_lsq_of(f) == 3 for f in sent)


class TestMasterDeactivate:
    def _master(self) -> tuple[FileTransferMaster, list[bytes]]:
        sent: list[bytes] = []
        master = FileTransferMaster(1)
        master.set_callbacks(on_send_asdu=sent.append)
        return master, sent

    def test_deactivate_file_sends_scq3_cot_deact_and_resets(self):
        master, sent = self._master()
        master.handle_file_ready(FileReady(ioa=0, file_name=1, file_length=2, status=0))
        master.handle_section_ready(
            SectionReady(ioa=0, file_name=1, section_name=1, section_length=2, status=0))
        master.handle_file_segment(FileSegment(ioa=0, file_name=1, section_name=1, data=b"AB"))
        sent.clear()

        master.deactivate_file(0)

        asdu = ASDU.decode(sent[0])
        assert asdu.type_id.value == 122 and asdu.cot == COT.DEACT
        assert asdu.objects[0].data.qualifier == SCQ_DEACTIVATE_FILE
        assert master.state is FileTransferState.IDLE
        assert master.context.data == bytearray()
        assert master.context.sections == {}

    def test_deactivate_section_drops_half_section_keeps_completed(self):
        master, sent = self._master()
        master.handle_file_ready(FileReady(ioa=0, file_name=1, file_length=5, status=0))
        master.handle_section_ready(
            SectionReady(ioa=0, file_name=1, section_name=1, section_length=2, status=0))
        master.handle_file_segment(FileSegment(ioa=0, file_name=1, section_name=1, data=b"AB"))
        master.handle_last_section(LastSection(
            ioa=0, file_name=1, section_name=1, lsq=3, chs=section_checksum(b"AB")))
        master.handle_section_ready(
            SectionReady(ioa=0, file_name=1, section_name=2, section_length=3, status=0))
        master.handle_file_segment(FileSegment(ioa=0, file_name=1, section_name=2, data=b"CD"))
        sent.clear()

        master.deactivate_section(0)

        asdu = ASDU.decode(sent[0])
        assert asdu.cot == COT.DEACT
        assert asdu.objects[0].data.qualifier == SCQ_DEACTIVATE_SECTION
        assert asdu.objects[0].data.section_name == 2
        assert master.context.data == bytearray(b"AB")     # 已收齐的第 1 节保留
        assert set(master.context.sections) == {1}
        assert master.state is FileTransferState.SECTION_READY


class _FakeConn:
    name = "c1"


class _FakeState:
    conn = _FakeConn()


class _FakeEngine:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self._file_transfer = FileTransferSlave(1)
        self._file_transfer.set_callbacks(on_send_asdu=self.sent.append)

    def _spawn(self, coro) -> None:
        coro.close()
        raise AssertionError("去激活路径不应回帧")


class TestSlaveResponseRouting:
    def _run(self, qualifier: int, cot: int) -> _FakeEngine:
        engine = _FakeEngine()
        asdu = ASDU.decode(ASDUBuilder.build_call_directory(
            1, 0, 1, qualifier=qualifier, cot=cot))
        asyncio.run(SlaveResponseBuilder(engine)._handle_file_transfer(_FakeState(), asdu))
        return engine

    def test_deact_cot_with_deactivate_scq_reaches_handler(self):
        engine = self._run(SCQ_DEACTIVATE_FILE, COT.DEACT)
        assert engine.sent == []
        assert engine._file_transfer.state is FileTransferState.IDLE

    def test_deact_cot_with_select_scq_is_ignored(self):
        engine = self._run(1, COT.DEACT)
        assert engine.sent == []                                    # 未启动传输
        assert engine._file_transfer.state is FileTransferState.IDLE
