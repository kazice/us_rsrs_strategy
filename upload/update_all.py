"""一键更新：成分股 → 个股行情 → ETF 行情 → 成分股（补到最新）。

顺序不能乱，其中成分股要跑两次：
1. `update_members.py`  第一遍：抓 GitHub 名单、分配 permno、写 permno_map.csv
                        （`update.py` 依赖这个映射表，所以必须先跑）
2. `update.py`          按 permno_map 拉个股日线 + 股本，算全部指标
3. `update_etf.py`      拉 12 个 ETF/SPY 的日线与 RSRS
4. `update_members.py`  第二遍：此时 bars_daily 已更新到最新交易日，
                        成分股才能补到同一天
                        （只跑一遍会落后一天：第一遍时 bars 还是旧日期）

用法：
    python upload/update_all.py
    python upload/update_all.py --limit 20      # 小样本（透传给 update.py）
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
STEPS = [
    ("成分股(建映射)", "update_members.py", []),
    ("个股行情", "update.py", ["--limit"]),
    ("ETF 行情", "update_etf.py", []),
    ("成分股(补最新)", "update_members.py", []),
]


def main() -> int:
    extra = sys.argv[1:]
    for name, script, accepts in STEPS:
        cmd = [sys.executable, str(HERE / script)]
        if accepts:
            cmd += extra
        print("\n" + "=" * 70)
        print(f"[{name}] {script} {' '.join(extra) if accepts else ''}")
        print("=" * 70)
        r = subprocess.run(cmd, cwd=HERE.parent)
        if r.returncode != 0:
            print(f"[失败] {script} 退出码 {r.returncode}")
            return r.returncode
    print("\n" + "=" * 70)
    print("全部完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
