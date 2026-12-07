"""定点修复市值口径：把「新浪股本 × 收盘」算出来的 mcap 改回「基线股本 × 收盘」。

为什么需要
----------
``update.py`` 给基线之后的行重算 mcap 时用的是新浪快照股本（field 19）。新浪对
一部分票给的不是 CRSP 口径：KMB 报 613.8M（基线 332.6M，1.85 倍）、GOOG/GOOGL 报
公司总股本（每类各放大约 2.2 倍）、COR 只报 44.2M（基线 190.8M，0.23 倍）。

后果不只是市值筛选：``turn20 = amount / mcap``，市值错 1.85 倍换手率就错 1.85 倍，
``turn_score = turn20² / turn120`` 会被放大或缩小 3 倍以上，直接影响板块内排序。

为什么不全表重刷
----------------
整表重下要几分钟，而且会把同样的口径再引进来。这里只动「隐含股本相对基线偏离超过
25%」的票，其余行原样保留。

用法
----
    python upload/fix_mcap.py --dry-run     # 只写到 upload/_fix_preview/ 供核对
    python upload/fix_mcap.py               # 覆盖 upload/bars_daily.parquet
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "upload"
SRC = ROOT / "latest_data"


def _update_mod():
    spec = importlib.util.spec_from_file_location("upload_update", OUT / "update.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["upload_update"] = mod
    spec.loader.exec_module(mod)
    return mod


up = _update_mod()

TOL = 1.25        # 隐含股本相对基线偏离超过 25% 就认定口径跑偏

# 双重股权（两个代码的股本完全一致 = 新浪报的是「公司总股本」）：
# 这时 mcap 就是**公司总市值**，GOOG/GOOGL 3.46T/3.51T、NWS/NWSA 与行情软件一致，
# 属于口径惯例而不是错误，不能按 CRSP 的单类股本去砍半。
# 注意 FOX/FOXA 的股本不一致（567.9M vs 422.9M），不属于这一类，仍按基线修正。
COMPANY_TOTAL_PERMNO = {14542: "GOOG", 90319: "GOOGL", 13963: "NWSA", 13964: "NWS"}
# 只重算「依赖 mcap」的列。均线/斜率/ADX/RSRS 只跟价格有关，不该动——
# 一旦重算就必须有预热段（update.py 用 2024-06 起的数据算），而 upload 表里
# 只有 2025-12-31 之后的行，硬算会让开头几十行凭空变 NaN。
TURN_COLS = ["turnover", "turn20", "turn120", "turn_score",
             "turn20_state", "turn120_state", "turn_score_state"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="写到 upload/_fix_preview/ 供核对")
    a = ap.parse_args()

    bars = pd.read_parquet(OUT / "bars_daily.parquet")
    base = pd.read_parquet(SRC / "bars_daily.parquet",
                           columns=["date", "permno", "open", "high", "low", "close",
                                    "amount", "mcap"])
    base_last = base.date.max()
    b_last_rows = base[base.date == base_last].copy()
    b_last_rows["shares"] = b_last_rows.mcap / b_last_rows.close
    shares = b_last_rows.set_index("permno").shares.to_dict()

    # 用「最后一天」判断口径是否跑偏
    last_date = bars.date.max()
    tail = bars[bars.date == last_date].copy()
    tail["shares_base"] = tail.permno.map(shares)
    tail = tail.dropna(subset=["shares_base"])
    tail["ratio"] = (tail.mcap / tail.close) / tail.shares_base
    bad = tail[(tail.ratio > TOL) | (tail.ratio < 1 / TOL)].copy()
    skipped = bad[bad.permno.isin(COMPANY_TOTAL_PERMNO)]
    bad = bad[~bad.permno.isin(COMPANY_TOTAL_PERMNO)]

    print(f"基线末日 {base_last.date()}｜upload 末日 {last_date.date()}")
    print(f"可对比 {len(tail)} 只，口径跑偏 {len(bad) + len(skipped)} 只"
          f"（阈值 ±{int((TOL - 1) * 100)}%），其中 {len(skipped)} 只是双重股权、按公司总市值保留")
    if len(skipped):
        print("  保留不动：" + "、".join(f"{r.symbol}({r.ratio:.2f}x)"
                                     for r in skipped.itertuples()))
    print()
    if bad.empty:
        print("没有需要修的票")
        return 0

    out = bars.copy()
    report = []
    for permno in bad.permno.tolist():
        sh = shares[permno]
        mask = (out.permno == permno) & (out.date > base_last)
        if not mask.any():
            continue
        old_last = float(out.loc[mask, "mcap"].iloc[-1])
        close_last = float(out.loc[mask, "close"].iloc[-1])
        out.loc[mask, "mcap"] = sh * out.loc[mask, "close"]

        # 市值变了 -> 依赖 mcap 的换手率要重算。
        # 必须把基线那段（latest_data）拼在前面当预热，否则 rolling 窗口会凭空缺值。
        warm = base[base.permno == permno][["date", "open", "high", "low", "close",
                                            "amount", "mcap"]]
        cur = out.loc[mask, ["date", "open", "high", "low", "close", "amount", "mcap"]]
        g = pd.concat([warm, cur]).sort_values("date").drop_duplicates("date", keep="last")
        g["volume"] = float("nan")
        g2 = up.compute_indicators(g.reset_index(drop=True))
        g2.index = g.index
        tail_rows = g2[g2.date > base_last]
        for col in TURN_COLS:
            if col not in g2.columns:
                continue
            mapping = dict(zip(tail_rows.date, tail_rows[col]))
            out.loc[mask, col] = out.loc[mask, "date"].map(mapping)

        after = float(out.loc[mask, "mcap"].iloc[-1])
        report.append((int(permno), str(bad.set_index("permno").loc[permno, "symbol"]),
                       float(bad.set_index("permno").loc[permno, "ratio"]),
                       old_last, after, sh * close_last))

    print(f"{'permno':>9} {'代码':7}{'倍数':>7}{'原市值亿':>10}{'新市值亿':>10}")
    for permno, sym, ratio, old, new, _ in sorted(report, key=lambda x: -x[2]):
        print(f"{permno:>9} {sym:7}{ratio:>7.2f}{old / 1e8:>10.1f}{new / 1e8:>10.1f}")

    if a.dry_run:
        d = OUT / "_fix_preview"
        d.mkdir(exist_ok=True)
        out.to_parquet(d / "bars_daily.parquet", index=False, compression="zstd")
        print(f"\n[dry-run] 已写 {d}（原文件未动）")
    else:
        out.to_parquet(OUT / "bars_daily.parquet", index=False, compression="zstd")
        print(f"\n已覆盖 {OUT / 'bars_daily.parquet'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
