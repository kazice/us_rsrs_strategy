"""新浪 vs 腾讯 联合校验：**只比涨跌幅**。

为什么不再比市值
----------------
市值 = 基板市值 × 涨跌幅。基板（upload/mcap_base.csv）已经逐只矫正，之后市值完全
由涨跌幅决定；而各源的股本/市值字段本身口径不一（KMB 腾讯报 672 实为 365、
ECHO 新浪少一位数），直接比市值没有意义。只要两家的「当日涨跌幅」对得上，市值就对。

判定：|涨跌幅_新浪 − 涨跌幅_腾讯| > 2 个百分点 -> 记异常。
只有「腾讯快照与数据属同一交易日」时才严格可比（收盘后跑）。
"""
from __future__ import annotations

import csv
import datetime as dt
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch_tx import fetch, tx_code        # noqa: E402

OUT = Path("upload/source_anomalies.csv")
TOL_PP = 0.02        # 涨跌幅差 2 个百分点


def main() -> int:
    bars = pd.read_parquet("upload/bars_daily.parquet", columns=["date", "symbol", "close"])
    day = bars.date.max()
    cur = bars[bars.date == day].set_index("symbol")
    prev_day = sorted(bars.date.unique())[-2]
    prev = bars[bars.date == prev_day].set_index("symbol")

    today_et = dt.datetime.now(ZoneInfo("America/New_York")).date()
    if pd.Timestamp(today_et).date() != pd.Timestamp(day).date():
        print(f"::warning::数据末日 {day.date()} ≠ 美东今天 {today_et}，"
              f"本次比对含跨日价格差，结果仅供参考")

    syms = sorted(cur.index)
    print(f"数据 {prev_day.date()} -> {day.date()}，比对 {len(syms)} 只")

    rows, got = [], 0
    for i in range(0, len(syms), 40):
        batch = syms[i:i + 40]
        try:
            data = fetch(batch)
        except Exception as exc:                              # noqa: BLE001
            print(f"  批次失败：{type(exc).__name__}")
            data = {}
        for s in batch:
            p = data.get(tx_code(s))
            if not p or len(p) < 5:
                continue
            try:
                px, pc = float(p[3]), float(p[4])
            except ValueError:
                continue
            if px <= 0 or pc <= 0 or s not in prev.index:
                continue
            got += 1
            ret_tx = px / pc - 1
            ret_sina = float(cur.loc[s, "close"]) / float(prev.loc[s, "close"]) - 1
            rows.append({"symbol": s, "ret_sina": ret_sina, "ret_tx": ret_tx,
                         "diff": abs(ret_sina - ret_tx)})

    d = pd.DataFrame(rows)
    bad = d[d["diff"] > TOL_PP].sort_values("diff", ascending=False)
    print(f"腾讯返回 {got} 只，可比 {len(d)} 只｜涨跌幅差 >{TOL_PP*100:.0f}pp 的 {len(bad)} 只")
    if len(bad):
        print(f"{'代码':7}{'新浪涨跌':>9}{'腾讯涨跌':>9}{'差(pp)':>8}")
        for r in bad.head(15).itertuples():
            print(f"{r.symbol:7}{r.ret_sina*100:>8.2f}%{r.ret_tx*100:>8.2f}%"
                  f"{r['diff']*100 if False else r.diff*100:>7.2f}")

    with OUT.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["symbol", "ret_sina", "ret_tx", "diff"])
        w.writeheader()
        for r in bad.itertuples():
            w.writerow({"symbol": r.symbol, "ret_sina": round(r.ret_sina, 6),
                        "ret_tx": round(r.ret_tx, 6), "diff": round(r.diff, 6)})
    print(f"\n异常清单 -> {OUT}（只记录，不改数）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
