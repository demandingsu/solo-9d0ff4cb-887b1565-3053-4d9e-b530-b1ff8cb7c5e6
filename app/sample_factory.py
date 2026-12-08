"""演示样例与自测夹具的生成器（仅使用 Python 标准库）。

生成的样例全部符合本工具声明的输入画像：本地头内含权威 CRC32 与尺寸、
flag bit3=0、未加密、非 ZIP64、Stored/Deflate。损坏样例在正确的字节
偏移处做截断/翻字节，便于端到端演示与自测。
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

from .zip_recovery import (
    CENTRAL_DIRECTORY_SIGNATURE,
    EOCD_SIGNATURE,
    LOCAL_FILE_SIGNATURE,
    LOCAL_HEADER_STRUCT,
    CENTRAL_HEADER_STRUCT,
    EOCD_STRUCT,
    METHOD_STORED,
    METHOD_DEFLATE,
    FLAG_UTF8_NAMES,
)

PAGE_NAMES = [f"page_{i:03d}.png" for i in range(1, 7)]


def make_png(width: int = 160, height: int = 96,
             rgb: tuple[int, int, int] = (46, 125, 210),
             seed: int = 0) -> bytes:
    """生成带确定性扫描图案的合法 8-bit RGB PNG（无第三方依赖）。"""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # PNG filter: None
        for x in range(width):
            r = (rgb[0] + x * 3 + seed * 17) & 0xFF
            g = (rgb[1] + y * 2 + seed * 7) & 0xFF
            b = (rgb[2] + (x + y + seed) * 5) & 0xFF
            # 模拟扫描页上的深色“文字行/条带”
            if (y + seed) % 16 in (4, 5, 6) and 10 < x < width - 10 \
                    and (x // 9 + seed) % 3 != 0:
                r = g = b = 28
            raw.extend((r, g, b))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + chunk(b"IEND", b""))


def demo_pages() -> dict[str, bytes]:
    """六个互不相同的演示扫描页（名称 -> PNG 字节）。"""
    colors = [
        (46, 125, 210), (210, 90, 60), (70, 160, 90),
        (180, 140, 40), (120, 80, 190), (40, 160, 170),
    ]
    return {name: make_png(rgb=colors[i], seed=i + 1)
            for i, name in enumerate(PAGE_NAMES)}


def build_zip_bytes(entries: list[tuple[str, bytes, int]]
                    ) -> tuple[bytes, list[dict]]:
    """把 (名称, 内容, 方式) 列表打成标准 ZIP 字节，返回 (字节, 清单)。

    所有本地头都写入真实 CRC32/尺寸且 bit3=0；末尾附中央目录与 EOCD。
    """
    out = bytearray()
    manifest: list[dict] = []

    for name, data, method in entries:
        name_b = name.encode("utf-8")
        crc = zlib.crc32(data) & 0xFFFFFFFF
        if method == METHOD_STORED:
            payload = bytes(data)
        elif method == METHOD_DEFLATE:
            compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
            payload = compressor.compress(data) + compressor.flush()
        else:
            raise ValueError(f"sample builder 不支持方法 {method}")

        header_offset = len(out)
        out += struct.pack(
            LOCAL_HEADER_STRUCT,
            LOCAL_FILE_SIGNATURE, 20, FLAG_UTF8_NAMES, method,
            0, 0, crc, len(payload), len(data), len(name_b), 0,
        )
        out += name_b
        data_offset = len(out)
        out += payload
        end_offset = len(out)

        manifest.append({
            "name": name,
            "method": method,
            "crc32": crc,
            "uncompressed_size": len(data),
            "compressed_size": len(payload),
            "header_offset": header_offset,
            "data_offset": data_offset,
            "end_offset": end_offset,
        })

    cd_offset = len(out)
    for m in manifest:
        name_b = m["name"].encode("utf-8")
        out += struct.pack(
            CENTRAL_HEADER_STRUCT,
            CENTRAL_DIRECTORY_SIGNATURE,
            20, 20, FLAG_UTF8_NAMES, m["method"], 0, 0,
            m["crc32"], m["compressed_size"], m["uncompressed_size"],
            len(name_b), 0, 0, 0, 0, 0, m["header_offset"],
        ) + name_b
    cd_size = len(out) - cd_offset
    out += struct.pack(
        EOCD_STRUCT, EOCD_SIGNATURE,
        0, 0, len(manifest), len(manifest), cd_size, cd_offset, 0,
    )
    return bytes(out), manifest


def _write(path: Path, data: "bytes | str") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)


def generate_all(samples_dir: str | Path) -> dict[str, list[str]]:
    """在 ``samples_dir`` 生成全部演示样例与 expected_pages.json。

    返回 ``{样例文件名: 预期页名列表}``。
    """
    samples_dir = Path(samples_dir)
    samples_dir.mkdir(parents=True, exist_ok=True)
    pages = demo_pages()

    # 1) 完好包：6 页，Stored/Deflate 交替，带完整中央目录
    good_entries = [
        (PAGE_NAMES[i], pages[PAGE_NAMES[i]],
         METHOD_STORED if i % 2 == 0 else METHOD_DEFLATE)
        for i in range(6)
    ]
    good_raw, good_manifest = build_zip_bytes(good_entries)
    _write(samples_dir / "good_scan.zip", good_raw)

    # 2) 断电截断包：与完好包同构，但在 page_005（索引 4）数据写到约 1/3 处
    #    被切断；page_006 的头都不存在，中央目录缺失。
    trunc_entries = good_entries
    trunc_raw, trunc_manifest = build_zip_bytes(trunc_entries)
    target = trunc_manifest[4]
    cut = target["data_offset"] + max(1, target["compressed_size"] // 3)
    _write(samples_dir / "truncated_scan.zip", trunc_raw[:cut])

    # 3) 重名包：page_002 出现两次（内容不同，且两份都 CRC 完好）
    dup_pages = demo_pages()
    second_page_002 = make_png(rgb=(20, 200, 120), seed=99)
    dup_entries = [
        ("page_001.png", dup_pages["page_001.png"], METHOD_DEFLATE),
        ("page_002.png", dup_pages["page_002.png"], METHOD_STORED),
        ("page_003.png", dup_pages["page_003.png"], METHOD_DEFLATE),
        ("page_004.png", dup_pages["page_004.png"], METHOD_STORED),
        ("page_002.png", second_page_002, METHOD_DEFLATE),
    ]
    dup_raw, _ = build_zip_bytes(dup_entries)
    _write(samples_dir / "duplicate_names.zip", dup_raw)

    # 4) CRC 损坏包：4 个 Stored 页，翻转 page_003 数据区一个字节
    bad_entries = [
        ("page_001.png", pages["page_001.png"], METHOD_STORED),
        ("page_002.png", pages["page_002.png"], METHOD_STORED),
        ("page_003.png", pages["page_003.png"], METHOD_STORED),
        ("page_004.png", pages["page_004.png"], METHOD_STORED),
    ]
    bad_raw, bad_manifest = build_zip_bytes(bad_entries)
    bad = bytearray(bad_raw)
    victim = bad_manifest[2]
    flip_at = victim["data_offset"] + 24
    bad[flip_at] ^= 0xFF
    _write(samples_dir / "bad_crc.zip", bytes(bad))

    # 5) 无中央目录包：4 页本地条目完整，但砍掉中央目录与 EOCD
    nocd_entries = [
        ("page_001.png", pages["page_001.png"], METHOD_DEFLATE),
        ("page_002.png", pages["page_002.png"], METHOD_STORED),
        ("page_003.png", pages["page_003.png"], METHOD_DEFLATE),
        ("page_004.png", pages["page_004.png"], METHOD_STORED),
    ]
    nocd_raw, nocd_manifest = build_zip_bytes(nocd_entries)
    cut_no_cd = nocd_manifest[-1]["end_offset"]
    _write(samples_dir / "no_central_dir.zip", nocd_raw[:cut_no_cd])

    expected = {
        "good_scan.zip": list(PAGE_NAMES),
        "truncated_scan.zip": list(PAGE_NAMES),
        "duplicate_names.zip": [
            "page_001.png", "page_002.png", "page_003.png", "page_004.png",
        ],
        "bad_crc.zip": [
            "page_001.png", "page_002.png", "page_003.png", "page_004.png",
        ],
        "no_central_dir.zip": [
            "page_001.png", "page_002.png", "page_003.png", "page_004.png",
        ],
    }
    _write(samples_dir / "expected_pages.json",
           json.dumps(expected, ensure_ascii=False, indent=2))
    return expected
