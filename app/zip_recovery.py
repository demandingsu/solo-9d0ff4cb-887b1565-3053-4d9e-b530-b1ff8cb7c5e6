"""断电 ZIP 扫描页恢复核心。

场景
----
扫描机断电时，扫描页正在被写入 ZIP。中央目录（及 EOCD）通常还没来得及
写，因此不能依赖 ``zipfile`` 的目录索引；本模块直接从字节 0 开始顺序扫描
**本地文件头**（``PK\\x03\\x04``），按头内声明的尺寸定界并逐条核验。

支持范围（与任务约定一致，超出范围一律明确报告而不是静默猜测）
-------------------------------------------------------------
* 未加密（general purpose flag bit 0 = 0）；
* 压缩方式仅 Stored(0) / Deflate(8)；
* 本地文件头内含权威 CRC32 与压缩/未压缩尺寸（flag bit 3 = 0，即不使用
  数据描述符）；
* 非 ZIP64（尺寸字段不出现 ``0xFFFFFFFF`` 哨兵）。

内存约束
--------
扫描核验与重新打包全部按 ``chunk_size``（默认 1 MiB）分块读写，CRC 增量
计算、Deflate 增量解压；任何单页的大小都不会导致整页读入内存。

停止语义
--------
* 读到 EOF 且上一条目完整 -> ``completed / eof_after_local_entries``
  （中央目录缺失的典型形态，已写入条目全部可核验）；
* 遇到中央目录签名 -> ``completed / central_directory_reached``；
* 签名/固定头/文件名被截断、期望位置出现无法识别的签名、条目数据不足声明
  尺寸 -> ``stopped``，并在 ``StopInfo`` 中给出偏移；
* 遇到加密 / 数据描述符 / ZIP64 / 不支持的压缩方式：能按头内尺寸安全跳过
  的（加密、其他压缩法）记录该条目后继续；无法定界或明确超出支持范围的
  （数据描述符、ZIP64）在该条目偏移处停止。

注意：条目数据完整但 CRC/尺寸/解压失败属于“该页损坏”，边界仍然确定，
因此记录失败原因后继续扫描后续条目，以尽量多恢复。
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import struct
import zlib
from contextlib import contextmanager
from typing import BinaryIO, Callable, Iterator, Optional

# ---- ZIP 常量 ---------------------------------------------------------------

LOCAL_FILE_SIGNATURE = 0x04034B50  # PK\x03\x04（小端存储为 50 4B 03 04）
CENTRAL_DIRECTORY_SIGNATURE = 0x02014B50
EOCD_SIGNATURE = 0x06054B50

LOCAL_SIG_BYTES = b"PK\x03\x04"
CENTRAL_SIG_BYTES = b"PK\x01\x02"

# 本地文件头：签名(4) + 版本(2)+标志(2)+方式(2)+时间(2)+日期(2)
#             +CRC(4)+压缩尺寸(4)+未压缩尺寸(4)+名长(2)+额外长(2) = 30
LOCAL_HEADER_STRUCT = "<IHHHHHIIIHH"
LOCAL_HEADER_SIZE = struct.calcsize(LOCAL_HEADER_STRUCT)

# 中央目录头固定部分 = 46 字节
CENTRAL_HEADER_STRUCT = "<IHHHHHHIIIHHHHHII"
CENTRAL_HEADER_SIZE = struct.calcsize(CENTRAL_HEADER_STRUCT)
EOCD_STRUCT = "<IHHHHIIH"
EOCD_SIZE = struct.calcsize(EOCD_STRUCT)

METHOD_STORED = 0
METHOD_DEFLATE = 8
METHOD_NAMES = {
    METHOD_STORED: "stored",
    METHOD_DEFLATE: "deflate",
}

FLAG_ENCRYPTED = 0x0001
FLAG_DATA_DESCRIPTOR = 0x0008
FLAG_UTF8_NAMES = 0x0800

ZIP64_SENTINEL = 0xFFFFFFFF

DEFAULT_CHUNK_SIZE = 1 << 20  # 1 MiB

# 失败原因代码 -> 中文说明
REASON_ZH: dict[str, str] = {
    "duplicate_name": "预期页名在原包中出现多次（重名），无法确定哪一份是最终扫描页",
    "missing": "原包中未找到该预期页",
    "truncated_signature": "本地文件头签名被截断，扫描无法继续定界",
    "truncated_header": "本地文件头（固定字段/文件名/额外字段）被截断",
    "truncated_data": "条目数据未写完（断电截断），不足头内声明的尺寸",
    "bad_signature": "在预期的条目边界遇到无法识别的签名，无法定界",
    "crc_mismatch": "CRC32 校验不通过，页数据已损坏",
    "size_mismatch": "实际解压/读取尺寸与头内声明不一致",
    "inflate_error": "Deflate 解压失败，压缩数据损坏或不完整",
    "unsupported_encrypted": "加密条目不在本工具支持范围内（仅支持未加密包）",
    "unsupported_data_descriptor": "条目使用数据描述符（bit 3），本地头内没有权威 CRC/尺寸",
    "unsupported_zip64": "ZIP64 条目不在本工具支持范围内（仅限非 ZIP64）",
    "unsupported_method": "使用了 Stored/Deflate 以外的压缩方式",
    "not_scanned": "扫描在该页之前已停止，未能覆盖此页",
}


class RecoveryError(RuntimeError):
    """恢复流程中的可预期错误（如输出包二次校验失败）。"""


class TruncatedArchive(Exception):
    """读取超出文件实际长度时抛出，携带停止偏移信息。"""

    def __init__(self, reason: str, offset: int, message: str,
                 expected: Optional[int] = None, remaining: Optional[int] = None):
        super().__init__(message)
        self.reason = reason
        # offset：出问题条目本地头的起始偏移（最后一个完整边界之后的位置）
        self.offset = offset
        self.message = message
        self.expected = expected
        self.remaining = remaining


# ---- 数据模型 ---------------------------------------------------------------

@dataclasses.dataclass
class EntryRecord:
    index: int
    name: str
    header_offset: int
    data_offset: int
    compression: str
    method: int
    flags: int
    encrypted: bool
    utf8_name: bool
    zip64: bool
    crc_expected: int
    compressed_size: int
    uncompressed_size: int
    verification: str = "pending"          # ok / 各失败原因代码
    detail: str = ""
    crc_actual: Optional[int] = None
    uncompressed_size_actual: Optional[int] = None

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        if self.crc_actual is not None:
            d["crc_actual_hex"] = f"{self.crc_actual:08x}"
        d["crc_expected_hex"] = f"{self.crc_expected:08x}"
        return d


@dataclasses.dataclass
class StopInfo:
    status: str                         # "completed" | "stopped"
    reason: Optional[str]               # 见 REASON_ZH 键 / eof_after_local_entries ...
    stop_offset: int                   # 停止逻辑边界：出问题条目头起始偏移
    error_offset: int                   # 实际检测到异常时的读位置（截断时≈文件长度）
    eof_offset: int                    # 归档文件总长度
    last_complete_offset: int           # 最后一个完整定界条目的结束偏移
    message: str

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class ScanReport:
    path: str
    file_size: int
    entries: list[EntryRecord]
    stop: StopInfo

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "file_size": self.file_size,
            "entries": [e.to_dict() for e in self.entries],
            "stop": self.stop.to_dict(),
        }


# ---- 名称与预期页解析 --------------------------------------------------------

def normalize_expected_pages(values) -> list[str]:
    """把表单传入的预期页名规范化为去重、保序的字符串列表。

    兼容三种传法：
      * 重复表单字段：``expected_pages=a.png&expected_pages=b.png``；
      * 一个 JSON 数组字符串：``["a.png", "b.png"]``；
      * 换行/逗号分隔的纯文本。
    """
    names: list[str] = []
    for value in values or []:
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, list):
                for item in parsed:
                    if item is None:
                        continue
                    name = str(item).strip()
                    if name:
                        names.append(name)
                continue
        for part in re.split(r"[\r\n,]+", text):
            name = part.strip()
            if name:
                names.append(name)

    seen: set[str] = set()
    result: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            result.append(name)
    return result


def name_matches(expected: str, entry_name: str) -> bool:
    """预期页名与包内条目名是否指向同一页。

    优先精确匹配；当预期名是纯文件名（不含路径分隔符）时，也允许匹配
    ``目录/预期名`` 形式的条目（扫描包常见带前缀目录）。
    """
    if expected == entry_name:
        return True
    if "/" not in expected and "\\" not in expected:
        base = re.split(r"[\\/]", entry_name)[-1]
        return base == expected
    return False


def sanitize_zip_entry_name(name: str) -> str:
    """把运营给出的页名净化为安全的 ZIP 条目路径（防绝对路径/``..`` 穿越）。"""
    normalized = name.replace("\\", "/")
    parts: list[str] = []
    for part in normalized.split("/"):
        if part in ("", ".", ".."):
            continue
        parts.append(part)
    if not parts:
        return "recovered_page.bin"
    return "/".join(parts)


# ---- 底层读取辅助 -----------------------------------------------------------

def _read_exact_header_bytes(fp: BinaryIO, size: int, what: str,
                             header_offset: int) -> bytes:
    """读取定长小字段（头部/文件名），不足则抛 TruncatedArchive。"""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = fp.read(remaining)
        if not chunk:
            raise TruncatedArchive(
                reason="truncated_header",
                offset=header_offset,
                message=(f"在偏移 {header_offset} 读取{what}时到达 EOF："
                         f"需要 {size} 字节，尚缺 {remaining} 字节"),
                expected=size,
                remaining=remaining,
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _decode_name(raw: bytes, flags: int) -> str:
    if flags & FLAG_UTF8_NAMES:
        return raw.decode("utf-8", errors="replace")
    try:
        return raw.decode("cp437")  # ZIP 传统编码
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


# ---- 流式核验条目数据 -------------------------------------------------------

def _verify_supported_data(fp: BinaryIO, rec: EntryRecord,
                           chunk_size: int) -> None:
    """读取并核验一个 Stored/Deflate 条目；就地更新 rec 的校验字段。"""
    crc = 0
    actual_size = 0
    remaining = rec.compressed_size

    def _next_chunk() -> bytes:
        nonlocal remaining
        want = min(chunk_size, remaining)
        chunk = fp.read(want) if want else b""
        if not chunk:
            raise TruncatedArchive(
                reason="truncated_data",
                offset=rec.header_offset,
                message=(f"条目 {rec.name!r}（本地头偏移 {rec.header_offset}，"
                         f"数据偏移 {rec.data_offset}）数据截断：头内声明压缩尺寸 "
                         f"{rec.compressed_size} 字节，读取到 EOF 时还缺 "
                         f"{remaining} 字节（文件长度见 scan.eof_offset）"),
                expected=rec.compressed_size,
                remaining=remaining,
            )
        if len(chunk) < want:
            raise TruncatedArchive(
                reason="truncated_data",
                offset=rec.header_offset,
                message=(f"条目 {rec.name!r} 数据读取不完整：请求 {want} 字节，"
                         f"实得 {len(chunk)} 字节"),
                expected=want,
                remaining=want - len(chunk),
            )
        remaining -= len(chunk)
        return chunk

    if rec.method == METHOD_STORED:
        while remaining > 0:
            chunk = _next_chunk()
            crc = zlib.crc32(chunk, crc) & 0xFFFFFFFF
            actual_size += len(chunk)
        rec.crc_actual = crc
        rec.uncompressed_size_actual = actual_size
        if actual_size != rec.uncompressed_size:
            rec.verification = "size_mismatch"
            rec.detail = (f"Stored 尺寸不符：头声明未压缩 {rec.uncompressed_size} 字节，"
                          f"实际 {actual_size} 字节")
        elif crc != rec.crc_expected:
            rec.verification = "crc_mismatch"
            rec.detail = (f"CRC32 不符：头声明 {rec.crc_expected:08x}，"
                          f"实算 {crc:08x}（页数据可能已损坏）")
        else:
            rec.verification = "ok"
            rec.detail = "Stored 条目，尺寸与 CRC32 均校验通过"
        return

    # Deflate（raw deflate，wbits = -15）
    decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
    inflate_failed: Optional[str] = None
    try:
        while remaining > 0:
            chunk = _next_chunk()
            try:
                out = decompressor.decompress(chunk)
            except zlib.error as exc:
                inflate_failed = str(exc)
                break
            if out:
                crc = zlib.crc32(out, crc) & 0xFFFFFFFF
                actual_size += len(out)
        if inflate_failed is None:
            tail = decompressor.flush()
            if tail:
                crc = zlib.crc32(tail, crc) & 0xFFFFFFFF
                actual_size += len(tail)
    except TruncatedArchive:
        raise
    except zlib.error as exc:  # flush 等环节兜底
        inflate_failed = str(exc)

    rec.crc_actual = crc
    rec.uncompressed_size_actual = actual_size

    if inflate_failed is not None:
        rec.verification = "inflate_error"
        rec.detail = f"Deflate 解压失败：{inflate_failed}"
        return
    if not decompressor.eof:
        rec.verification = "inflate_error"
        rec.detail = ("Deflate 流在声明的压缩数据结束前未正常终止"
                      "（压缩流截断或损坏）")
        return
    if decompressor.unused_data:
        rec.verification = "inflate_error"
        rec.detail = (f"Deflate 流提前结束，声明的压缩数据区内还有 "
                      f"{len(decompressor.unused_data)} 字节多余数据")
        return
    if actual_size != rec.uncompressed_size:
        rec.verification = "size_mismatch"
        rec.detail = (f"解压后尺寸不符：头声明 {rec.uncompressed_size} 字节，"
                      f"实际 {actual_size} 字节")
        return
    if crc != rec.crc_expected:
        rec.verification = "crc_mismatch"
        rec.detail = (f"CRC32 不符：头声明 {rec.crc_expected:08x}，"
                      f"实算 {crc:08x}（解压后页数据已损坏）")
        return
    rec.verification = "ok"
    rec.detail = "Deflate 条目，解压尺寸与 CRC32 均校验通过"


def _discard_data(fp: BinaryIO, compressed_size: int, rec: EntryRecord,
                  chunk_size: int) -> None:
    """按头内声明的压缩尺寸跳过不支持条目的数据（不做校验）。"""
    remaining = compressed_size
    while remaining > 0:
        want = min(chunk_size, remaining)
        chunk = fp.read(want)
        if not chunk:
            raise TruncatedArchive(
                reason="truncated_data",
                offset=rec.header_offset,
                message=(f"跳过条目 {rec.name!r} 数据时到达 EOF：声明 "
                         f"{compressed_size} 字节，尚缺 {remaining} 字节"),
                expected=compressed_size,
                remaining=remaining,
            )
        remaining -= len(chunk)


# ---- 顺序扫描 ---------------------------------------------------------------

def scan_archive(path: str | os.PathLike[str],
                  chunk_size: int = DEFAULT_CHUNK_SIZE) -> ScanReport:
    """顺序扫描 ZIP 本地文件头并核验所有受支持条目。

    永不因归档损坏而抛出（除文件本身无法打开外）：所有截断/损坏都转化为
    ``ScanReport.stop`` 与条目的 ``verification`` 状态。
    """
    path = os.fspath(path)
    file_size = os.path.getsize(path)
    entries: list[EntryRecord] = []
    last_complete_offset = 0
    stop: Optional[StopInfo] = None

    def stopped(reason: str, offset: int, error_offset: int,
                message: str) -> StopInfo:
        return StopInfo(
            status="stopped", reason=reason, stop_offset=offset,
            error_offset=error_offset, eof_offset=file_size,
            last_complete_offset=last_complete_offset, message=message,
        )

    def completed(reason: str, offset: int, message: str) -> StopInfo:
        return StopInfo(
            status="completed", reason=reason, stop_offset=offset,
            error_offset=offset, eof_offset=file_size,
            last_complete_offset=last_complete_offset, message=message,
        )

    with open(path, "rb") as fp:
        while True:
            header_offset = fp.tell()
            sig = fp.read(4)

            if len(sig) == 0:
                stop = completed(
                    "eof_after_local_entries", header_offset,
                    "本地条目区已到文件尾：所有已写入的本地条目均已解析；"
                    "未见中央目录/EOCD（断电时中央目录通常未及写入），"
                    "不影响本地条目核验结果。",
                )
                break

            if len(sig) < 4:
                stop = stopped(
                    "truncated_signature", header_offset, fp.tell(),
                    f"在字节偏移 {header_offset} 处本地头签名被截断："
                    f"仅读到 {len(sig)} 字节（期望 PK\\x03\\x04），扫描停止。",
                )
                entries.append(EntryRecord(
                    index=len(entries), name="", header_offset=header_offset,
                    data_offset=fp.tell(), compression="unknown", method=-1,
                    flags=0, encrypted=False, utf8_name=False, zip64=False,
                    crc_expected=0, compressed_size=0,
                    uncompressed_size=0, verification="truncated_signature",
                    detail="签名不完整",
                ))
                break

            if sig != LOCAL_SIG_BYTES:
                if sig == CENTRAL_SIG_BYTES:
                    stop = completed(
                        "central_directory_reached", header_offset,
                        f"在偏移 {header_offset} 遇到中央目录头 PK\\x01\\x02，"
                        "全部本地条目已顺序解析完成。",
                    )
                else:
                    stop = stopped(
                        "bad_signature", header_offset, fp.tell(),
                        f"在字节偏移 {header_offset} 处期望本地文件头签名 "
                        f"PK\\x03\\x04，实际读到 {sig!r}，条目边界无法确定，"
                        "扫描停止。",
                    )
                break

            # 解析 26 字节固定字段（签名已读走）
            try:
                fixed = _read_exact_header_bytes(
                    fp, LOCAL_HEADER_SIZE - 4, "本地文件头固定字段",
                    header_offset)
            except TruncatedArchive as exc:
                stop = stopped("truncated_header", header_offset, fp.tell(),
                                exc.message)
                entries.append(EntryRecord(
                    index=len(entries), name="", header_offset=header_offset,
                    data_offset=fp.tell(), compression="unknown", method=-1,
                    flags=0, encrypted=False, utf8_name=False, zip64=False,
                    crc_expected=0, compressed_size=0,
                    uncompressed_size=0, verification="truncated_header",
                    detail=exc.message,
                ))
                break

            (version_needed, flags, method, _mod_time, _mod_date,
             crc_expected, compressed_size, uncompressed_size,
             name_len, extra_len) = struct.unpack("<HHHHHIIIHH", fixed)

            name_bytes = b""
            try:
                name_bytes = (_read_exact_header_bytes(
                    fp, name_len, "文件名", header_offset)
                    if name_len else b"")
                extra_bytes = (_read_exact_header_bytes(
                    fp, extra_len, "额外字段", header_offset)
                    if extra_len else b"")
            except TruncatedArchive as exc:
                name = _decode_name(name_bytes, flags)
                rec = EntryRecord(
                    index=len(entries), name=name,
                    header_offset=header_offset, data_offset=fp.tell(),
                    compression=METHOD_NAMES.get(method, f"method_{method}"),
                    method=method, flags=flags,
                    encrypted=bool(flags & FLAG_ENCRYPTED),
                    utf8_name=bool(flags & FLAG_UTF8_NAMES),
                    zip64=(compressed_size == ZIP64_SENTINEL
                           or uncompressed_size == ZIP64_SENTINEL),
                    crc_expected=crc_expected,
                    compressed_size=compressed_size,
                    uncompressed_size=uncompressed_size,
                    verification="truncated_header", detail=exc.message,
                )
                entries.append(rec)
                stop = stopped("truncated_header", header_offset, fp.tell(),
                                exc.message)
                break

            data_offset = fp.tell()
            name = _decode_name(name_bytes, flags)
            is_encrypted = bool(flags & FLAG_ENCRYPTED)
            has_descriptor = bool(flags & FLAG_DATA_DESCRIPTOR)
            # 约定仅支持非 ZIP64：32 位尺寸字段出现 0xFFFFFFFF 哨兵即 ZIP64
            is_zip64 = (compressed_size == ZIP64_SENTINEL
                        or uncompressed_size == ZIP64_SENTINEL)

            rec = EntryRecord(
                index=len(entries), name=name, header_offset=header_offset,
                data_offset=data_offset,
                compression=METHOD_NAMES.get(method, f"method_{method}"),
                method=method, flags=flags, encrypted=is_encrypted,
                utf8_name=bool(flags & FLAG_UTF8_NAMES), zip64=is_zip64,
                crc_expected=crc_expected, compressed_size=compressed_size,
                uncompressed_size=uncompressed_size,
            )
            entries.append(rec)

            # ---- 超出支持范围 / 无法定界的分类 ---------------------------
            if is_zip64:
                rec.verification = "unsupported_zip64"
                rec.detail = REASON_ZH["unsupported_zip64"]
                stop = stopped(
                    "unsupported_zip64", header_offset, data_offset,
                    f"偏移 {header_offset} 的条目 {name!r} 为 ZIP64"
                    "（尺寸字段为 0xFFFFFFFF 哨兵），按约定不支持，扫描停止。")
                break

            if has_descriptor:
                rec.verification = "unsupported_data_descriptor"
                rec.detail = REASON_ZH["unsupported_data_descriptor"]
                stop = stopped(
                    "unsupported_data_descriptor", header_offset, data_offset,
                    f"偏移 {header_offset} 的条目 {name!r} 设置了 bit 3"
                    "（数据描述符），本地头内 CRC/尺寸非权威，不符合仅支持"
                    "“头带大小和 CRC32”的约定，扫描停止。")
                break

            if is_encrypted:
                rec.verification = "unsupported_encrypted"
                rec.detail = (REASON_ZH["unsupported_encrypted"]
                              + "；已按头内压缩尺寸跳过该条目并继续。")
                try:
                    _discard_data(fp, compressed_size, rec, chunk_size)
                except TruncatedArchive as exc:
                    rec.verification = "truncated_data"
                    rec.detail = exc.message
                    stop = stopped("truncated_data", header_offset, fp.tell(),
                                   exc.message)
                    break
                # 显式对齐到下一条目边界（与读取结束位置一致，双保险）
                fp.seek(data_offset + compressed_size)
                last_complete_offset = data_offset + compressed_size
                continue

            if method not in (METHOD_STORED, METHOD_DEFLATE):
                rec.verification = "unsupported_method"
                rec.detail = (f"压缩方式 {method}（{rec.compression}）不在"
                              " Stored/Deflate 支持范围；已按头内压缩尺寸跳过"
                              "该条目并继续。")
                try:
                    _discard_data(fp, compressed_size, rec, chunk_size)
                except TruncatedArchive as exc:
                    rec.verification = "truncated_data"
                    rec.detail = exc.message
                    stop = stopped("truncated_data", header_offset, fp.tell(),
                                   exc.message)
                    break
                fp.seek(data_offset + compressed_size)
                last_complete_offset = data_offset + compressed_size
                continue

            # ---- 受支持条目：流式核验 -----------------------------------
            try:
                _verify_supported_data(fp, rec, chunk_size)
            except TruncatedArchive as exc:
                rec.verification = "truncated_data"
                rec.detail = exc.message
                stop = stopped("truncated_data", header_offset, fp.tell(),
                               exc.message)
                break

            # 数据按声明尺寸定界。注意：Deflate 解压若在中途报错，核验函数会
            # 提前返回且读指针可能停在数据中部；这里必须按头内尺寸 seek 到
            # 下一条目边界，否则会把后续压缩字节误判成坏签名而提前停止。
            # CRC/解压失败只代表该页损坏，边界仍确定，应继续扫描后续条目。
            fp.seek(data_offset + compressed_size)
            last_complete_offset = data_offset + compressed_size

    assert stop is not None
    return ScanReport(path=path, file_size=file_size, entries=entries,
                      stop=stop)


# ---- 流式写新 ZIP（输出包） -------------------------------------------------

class _EntrySink:
    __slots__ = ("fp", "header_pos", "crc", "size")

    def __init__(self, fp: BinaryIO, header_pos: int):
        self.fp = fp
        self.header_pos = header_pos
        self.crc = 0
        self.size = 0

    def write(self, chunk: bytes) -> int:
        if chunk:
            self.crc = zlib.crc32(chunk, self.crc) & 0xFFFFFFFF
            self.size += len(chunk)
            self.fp.write(chunk)
        return len(chunk)

    def finish(self) -> tuple[int, int]:
        return self.crc, self.size


class StreamingZipWriter:
    """把已校验的页以 Stored 方式流式写入新 ZIP。

    本地头先写占位 CRC/尺寸，数据写完后回跳补丁（输出目标是可 seek 的
    临时文件）；最后统一写中央目录与 EOCD。全程分块，内存与页大小无关。
    """

    def __init__(self, path: str | os.PathLike[str]):
        self.path = os.fspath(path)
        self.fp: BinaryIO = open(self.path, "wb")
        self._entries: list[tuple[bytes, int, int, int]] = []
        self._closed = False

    @contextmanager
    def entry(self, name: str) -> Iterator[_EntrySink]:
        name_bytes = name.encode("utf-8")
        if len(name_bytes) > 0xFFFF:
            raise RecoveryError(f"ZIP 条目名过长: {name!r}")
        header_pos = self.fp.tell()
        header = struct.pack(
            LOCAL_HEADER_STRUCT,
            LOCAL_FILE_SIGNATURE,
            20,                       # version needed: 2.0
            FLAG_UTF8_NAMES,         # 始终按 UTF-8 写名
            METHOD_STORED,           # 输出统一 Stored（内容已是解压后的页）
            0, 0,                    # DOS 时间/日期
            0, 0, 0,                 # CRC / csize / usize 占位，稍后补丁
            len(name_bytes), 0,      # 名长 / 额外字段长
        ) + name_bytes
        self.fp.write(header)
        sink = _EntrySink(self.fp, header_pos)
        try:
            yield sink
        finally:
            crc, size = sink.finish()
            if size > ZIP64_SENTINEL:
                raise RecoveryError("单页超过 4 GiB，超出非 ZIP64 输出范围")
            # 补丁本地头中的 CRC32、压缩尺寸、未压缩尺寸（Stored 二者相等）
            self.fp.seek(header_pos + 14)
            self.fp.write(struct.pack("<III", crc, size, size))
            self.fp.seek(0, os.SEEK_END)
            self._entries.append((name_bytes, header_pos, crc, size))

    def close(self) -> None:
        if self._closed:
            return
        cd_offset = self.fp.tell()
        for name_bytes, header_pos, crc, size in self._entries:
            cd = struct.pack(
                CENTRAL_HEADER_STRUCT,
                CENTRAL_DIRECTORY_SIGNATURE,
                20,                   # version made by
                20,                   # version needed
                FLAG_UTF8_NAMES,
                METHOD_STORED,
                0, 0,                 # 时间/日期
                crc, size, size,      # CRC / csize / usize
                len(name_bytes),      # 文件名长度
                0,                    # extra length
                0,                    # comment length
                0,                    # disk number start
                0,                    # internal attributes
                0,                    # external attributes
                header_pos,           # 本地头偏移
            ) + name_bytes
            self.fp.write(cd)
        cd_size = self.fp.tell() - cd_offset
        self.fp.write(struct.pack(
            EOCD_STRUCT, EOCD_SIGNATURE,
            0, 0,                    # 当前盘 / 中央目录起始盘
            len(self._entries), len(self._entries),
            cd_size, cd_offset, 0,  # 中央目录尺寸 / 偏移 / 注释长
        ))
        self.fp.close()
        self._closed = True

    def __enter__(self) -> "StreamingZipWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.close()
        else:
            self.fp.close()


def write_empty_zip(path: str | os.PathLike[str]) -> None:
    with StreamingZipWriter(path):
        pass


def build_recovered_zip(input_path: str | os.PathLike[str],
                        items: list[tuple[str, EntryRecord]],
                        output_path: str | os.PathLike[str],
                        chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
    """按 (输出条目名, 已核验记录) 列表从原包二次顺序抽取并打包。

    第二遍扫描只 seek 到各记录的数据偏移，分块读取/解压后直接写入输出
    ZIP；不在内存中持有整页。
    """
    input_path = os.fspath(input_path)
    output_path = os.fspath(output_path)
    with open(input_path, "rb") as src, StreamingZipWriter(output_path) as out:
        for zip_name, rec in items:
            src.seek(rec.data_offset)
            with out.entry(zip_name) as sink:
                remaining = rec.compressed_size
                if rec.method == METHOD_STORED:
                    while remaining > 0:
                        chunk = src.read(min(chunk_size, remaining))
                        if not chunk:
                            raise RecoveryError(
                                f"抽取 {rec.name!r} 时意外 EOF（偏移 "
                                f"{rec.data_offset}）")
                        sink.write(chunk)
                        remaining -= len(chunk)
                elif rec.method == METHOD_DEFLATE:
                    decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                    while remaining > 0:
                        chunk = src.read(min(chunk_size, remaining))
                        if not chunk:
                            raise RecoveryError(
                                f"抽取 {rec.name!r} 时意外 EOF（偏移 "
                                f"{rec.data_offset}）")
                        plain = decompressor.decompress(chunk)
                        if plain:
                            sink.write(plain)
                        remaining -= len(chunk)
                    tail = decompressor.flush()
                    if tail:
                        sink.write(tail)
                else:
                    raise RecoveryError(
                        f"条目 {rec.name!r} 方法 {rec.method} 不受支持，"
                        "无法重新打包")
            # 输出流增量计算的 CRC/尺寸必须与首遍核验一致，否则视为内部错误
            if sink.crc != rec.crc_expected or sink.size != rec.uncompressed_size:
                raise RecoveryError(
                    f"重打包 {rec.name!r} 交叉校验失败：输出 "
                    f"crc={sink.crc:08x} size={sink.size}，"
                    f"原核验 crc={rec.crc_expected:08x} "
                    f"size={rec.uncompressed_size}")
    # 交叉校验：用 zipfile 无关的轻量方式重读输出头? 交给自测/HTTP 下载校验。


# ---- 决策与高层编排 ----------------------------------------------------------

def decide_expected(report: ScanReport,
                    expected: list[str]) -> list[dict]:
    """对每个预期页给出 recover / rescan 决策。"""
    decisions: list[dict] = []
    for name in expected:
        occurrences = [e for e in report.entries
                       if name_matches(name, e.name)]
        occ_dicts = [e.to_dict() for e in occurrences]

        if len(occurrences) >= 2:
            decisions.append({
                "name": name,
                "decision": "rescan",
                "reason": "duplicate_name",
                "reason_zh": REASON_ZH["duplicate_name"],
                "message": (f"预期页 {name!r} 在原包中出现 {len(occurrences)} "
                            "次（偏移："
                            + ", ".join(str(e.header_offset)
                                        for e in occurrences)
                            + "）；按规则即使其中一份 CRC 完好也必须补扫，"
                              "不装入结果 ZIP。"),
                "occurrences": occ_dicts,
                "entry": None,
            })
            continue

        if len(occurrences) == 1:
            rec = occurrences[0]
            if rec.verification == "ok":
                decisions.append({
                    "name": name,
                    "decision": "recover",
                    "reason": None,
                    "reason_zh": None,
                    "message": f"唯一匹配且 CRC32/尺寸校验通过（偏移 "
                               f"{rec.header_offset}）。",
                    "occurrences": occ_dicts,
                    "entry": rec,
                })
            else:
                reason = rec.verification if rec.verification in REASON_ZH \
                    else "crc_mismatch"
                decisions.append({
                    "name": name,
                    "decision": "rescan",
                    "reason": reason,
                    "reason_zh": REASON_ZH.get(reason, rec.detail),
                    "message": f"预期页 {name!r} 仅出现一次但未通过核验："
                               f"{rec.detail}",
                    "occurrences": occ_dicts,
                    "entry": None,
                })
            continue

        # 0 次匹配
        if report.stop.status == "stopped":
            message = (f"原包中未找到预期页 {name!r}；扫描在偏移 "
                       f"{report.stop.stop_offset} 因 "
                       f"{report.stop.reason} 停止，该页可能位于未扫描区域。")
        else:
            message = f"原包中未找到预期页 {name!r}（扫描已覆盖全部本地条目）。"
        decisions.append({
            "name": name,
            "decision": "rescan",
            "reason": "missing",
            "reason_zh": REASON_ZH["missing"],
            "message": message,
            "occurrences": [],
            "entry": None,
        })
    return decisions


def recover_package(input_path: str | os.PathLike[str],
                    expected_pages,
                    output_zip_path: str | os.PathLike[str],
                    chunk_size: int = DEFAULT_CHUNK_SIZE,
                    gate_callback: Optional[Callable[[str], None]] = None) -> dict:
    """完整恢复流程：扫描 -> 决策 -> 写新 ZIP -> 返回可序列化报告。

    ``expected_pages`` 可以是字符串列表（原始表单值）或已规范化的列表。

    ``gate_callback`` 为可选的检查点回调，在“扫描核验完成、输出临时包
    即将创建”之前以阶段名 ``"pack_start"`` 调用一次；用于在途任务暂停/
    切卷演练，生产路径不传即无任何额外行为。
    """
    expected = normalize_expected_pages(expected_pages)
    report = scan_archive(input_path, chunk_size)
    decisions = decide_expected(report, expected)

    recovered: list[dict] = []
    rescan_list: list[dict] = []
    build_items: list[tuple[str, EntryRecord]] = []

    for d in decisions:
        if d["decision"] == "recover":
            rec: EntryRecord = d["entry"]
            zip_name = sanitize_zip_entry_name(d["name"])
            build_items.append((zip_name, rec))
            page_size = (rec.uncompressed_size_actual
                         if rec.uncompressed_size_actual is not None
                         else rec.uncompressed_size)
            page_crc = (rec.crc_actual if rec.crc_actual is not None
                        else rec.crc_expected)
            recovered.append({
                "name": d["name"],
                "zip_entry": zip_name,
                "size": page_size,
                "crc32": f"{page_crc:08x}",
                "source_name": rec.name,
                "source_header_offset": rec.header_offset,
                "source_data_offset": rec.data_offset,
                "compression": rec.compression,
            })
        else:
            rescan_list.append({
                "name": d["name"],
                "reason": d["reason"],
                "reason_zh": d["reason_zh"],
                "message": d["message"],
                "occurrences": d["occurrences"],
            })

    if gate_callback is not None:
        gate_callback("pack_start")

    if build_items:
        build_recovered_zip(input_path, build_items, output_zip_path,
                            chunk_size)
    else:
        write_empty_zip(output_zip_path)

    return {
        "expected_pages": expected,
        "scan": report.stop.to_dict(),
        "entries": [e.to_dict() for e in report.entries],
        "recovered": recovered,
        "rescan_list": rescan_list,
        "summary": {
            "expected": len(expected),
            "recovered": len(recovered),
            "rescan": len(rescan_list),
            "entries_scanned": len(report.entries),
            "scan_status": report.stop.status,
            "stop_reason": report.stop.reason,
        },
    }
