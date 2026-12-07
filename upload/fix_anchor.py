"""把 12-04 基板锚**向前倒推**到整段历史：mcap_t = base_mcap × (close_t / close_base)。

为什么
------
之前只修了 11-14 之后的行，11-13 及更早仍是原基线（CRSP）口径，接缝处跳变巨大
（SKYD 0.212→1.000、GOOG 0.448→1.000，共 45 只 >5%）。

做法：对每一行直接按公式赋值，而不是乘常数因子——因为接缝两侧的口径本就不同，
单一常数无法同时满足两侧。预热段（latest_data，2025-12-31 之前）按其与首个
输出行的比例缩放，保证 rolling 窗口跨年不跳变。

用法
----
    python upload/fix_anchor.py --dry-run
    python upload/fix_anchor.py
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "upload"
SRC = ROOT / "latest_data"
START = pd.Timestamp("2025-12-31")

TURN_COLS = ["turnover", "turn20", "turn120", "turn_score",
             "turn20_state", "turn120_state", "turn_score_state"]


def _update_mod():
    spec = importlib.util.spec_from_file_location("upload_update", OUT / "update.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["upload_update"] = mod
    spec.loader.exec_module(mod)
    return mod


up = _update_mod()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    bars = pd.read_parquet(OUT / "bars_daily.parquet")
    base = pd.read_parquet(SRC / "bars_daily.parquet",
                           columns=["date", "permno", "open", "high", "low", "close",
                                    "amount", "mcap"])
    anchor = pd.read_csv(OUT / "mcap_base.csv")
    bm = dict(zip(anchor.permno.astype("int64"), anchor.base_mcap.astype(float)))
    bc = dict(zip(anchor.permno.astype("int64"), anchor.base_close.astype(float)))

    out = bars.copy()
    out["_old"] = out.mcap
    keep = out.permno.isin(bm.keys())
    out["exp"] = np.where(keep,
                         out.permno.map(bm) * (out.close / out.permno.map(bc)),
                         out.mcap)
    moved = (out.exp / out["_old"] - 1).abs() > 1e-6
    print(f"锚定日 {anchor.base_date.iloc[0]}｜需要改写的行 {int(moved.sum())} / {len(out)}")
    out["mcap"] = out.exp

    # 预热段缩放：取每只票在输出段第一行的新旧比例，让 rolling 窗口跨年连续
    first = (out[out.date >= START].sort_values("date")
             .groupby("permno").head(1).set_index("permno"))
    scale = (first.exp / first["_old"]).to_dict()

    n_ind = 0
    for permno in sorted(set(out.permno[out.permno.isin(scale.keys())])):
        pm = out.permno == permno
        if not moved[pm].any():
            continue
        warm = base[base.permno == permno][["date", "open", "high", "low", "close",
                                            "amount", "mcap"]].copy()
        if len(warm):
            warm["mcap"] = warm.mcap * float(scale.get(permno, 1.0))
        cur = out.loc[pm, ["date", "open", "high", "low", "close", "amount", "mcap"]]
        # 必须用稳定排序：同一日期 warm 在前、cur 在后，keep="last" 才能取到锚定值。
        # sort_values 默认 quicksort 不稳定，会把顺序打乱，导致部分行用了未缩放的预热 mcap。
        g = (pd.concat([warm, cur])
             .sort_values("date", kind="mergesort")
             .drop_duplicates("date", keep="last"))
        g["volume"] = float("nan")
        g2 = up.compute_indicators(g.reset_index(drop=True))
        g2.index = g.index
        tail = g2[g2.date >= START]
        idx = out.index[pm]
        dates = out.loc[idx, "date"]
        for col in TURN_COLS:
            if col not in g2.columns:
                continue
            mp = dict(zip(tail.date, tail[col]))
            vals = dates.map(mp).to_numpy()
            # 按位置写回（ndarray），避免 Series 按索引对齐造成错行/漏写
            out.loc[idx, col] = vals.astype(out[col].dtype)
        n_ind += 1

    err = (out.mcap / out.exp - 1).abs()
    print(f"倒推校验：最大相对误差 {err.max():.3e}")
    print(f"换手率重算 {n_ind} 只")
    out = out.drop(columns=["exp", "_old"])

    if a.dry_run:
        d = OUT / "_fix_preview"
        d.mkdir(exist_ok=True)
        out.to_parquet(d / "bars_daily.parquet", index=False, compression="zstd")
        print(f"[dry-run] 已写 {d}")
    else:
        out.to_parquet(OUT / "bars_daily.parquet", index=False, compression="zstd")
        print(f"已覆盖 {OUT / 'bars_daily.parquet'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
