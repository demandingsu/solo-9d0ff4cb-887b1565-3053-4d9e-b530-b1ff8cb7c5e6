#!/usr/bin/env python3
"""重新生成 samples/ 下的完好包与损坏样例。

用法：
    python3 -I scripts/make_samples.py [输出目录]
默认输出到仓库根目录的 samples/。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.sample_factory import generate_all  # noqa: E402


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "samples"
    expected = generate_all(out_dir)
    print(f"样例已生成到 {out_dir}")
    for name, pages in expected.items():
        print(f"  {name}: {len(pages)} 个预期页 -> {pages}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
