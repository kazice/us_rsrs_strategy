"""按 upload/shares.csv 的股本重算市值：mcap = 总股本 × 当日真实价。

为什么不用「市值倍数」
----------------------
总市值 = 总股本 × 价格。倍率缩放虽然能让数字对上，但 mcap 就不再等于
「股本 × 价格」，表内自相矛盾、无法审计，且股本一旦变动就永久失效。
按股本重算则恒等自洽，价格天天变也自动正确。

真实价 = 表内后复权收盘 ÷ k（k 见 upload/adjust_k.csv，无拆股的票 k=1）。

用法
----
    python upload/fix_shares.py --dry-run
    python upload/fix_shares.py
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

    sh = pd.read_csv(OUT / "shares.csv")
    sh["permno"] = sh.permno.astype("int64")
    sh_map = dict(zip(sh.permno, sh.shares.astype(float)))

    kt = pd.read_csv(OUT / "adjust_k.csv", dtype={"symbol": str})
    kmap = dict(zip(kt.symbol.str.upper(), kt.k.astype(float)))

    bars = pd.read_parquet(OUT / "bars_daily.parquet")
    base = pd.read_parquet(SRC / "bars_daily.parquet",
                           columns=["date", "permno", "open", "high", "low", "close",
                                    "amount", "mcap"])
    base_last = base.date.max()

    print(f"股本表 {len(sh)} 只｜基线末日 {base_last.date()}｜表末日 {bars.date.max().date()}")
    out = bars.copy()
    mask = out.date > base_last
    hit = out.loc[mask, "permno"].map(sh_map)
    todo = hit.notna()
    print(f"基线之后可重算 {int(todo.sum())} 行 / {mask.sum()} 行")

    kcol = out.loc[mask, "symbol"].str.upper().map(kmap).fillna(1.0)
    real_px = out.loc[mask, "close"] / kcol
    before = out.loc[mask, "mcap"].copy()
    out.loc[mask, "mcap"] = (hit * real_px).where(todo, out.loc[mask, "mcap"])

    # 市值变了 -> 依赖 mcap 的换手率重算；拼接基线预热段，避免 rolling 缺值
    changed = sorted(set(out.loc[mask, "permno"][todo].unique()))
    for permno in changed:
        pm = (out.permno == permno) & (out.date > base_last)
        warm = base[base.permno == permno][["date", "open", "high", "low", "close",
                                            "amount", "mcap"]]
        cur = out.loc[pm, ["date", "open", "high", "low", "close", "amount", "mcap"]]
        g = pd.concat([warm, cur]).sort_values("date").drop_duplicates("date", keep="last")
        g["volume"] = float("nan")
        g2 = up.compute_indicators(g.reset_index(drop=True))
        g2.index = g.index
        tail = g2[g2.date > base_last]
        for col in TURN_COLS:
            if col not in g2.columns:
                continue
            mp = dict(zip(tail.date, tail[col]))
            vals = out.loc[pm, "date"].map(mp)
            out.loc[pm, col] = vals.astype(out[col].dtype)

    diff = (out.loc[mask, "mcap"] / before.replace(0, pd.NA) - 1).abs()
    big = int((diff > 0.15).sum())
    print(f"重算完成：{len(changed)} 只 permno，市值变动 >15% 的 {big} 行")

    # 自洽性校验：mcap 必须等于 股本 × 真实价
    chk = out.loc[mask].copy()
    chk["sh"] = chk.permno.map(sh_map)
    chk = chk.dropna(subset=["sh"])
    kk = chk.symbol.str.upper().map(kmap).fillna(1.0)
    err = (chk.mcap / (chk.sh * chk.close / kk) - 1).abs()
    print(f"自洽校验：最大相对误差 {err.max():.3e}（应为 0）")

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
