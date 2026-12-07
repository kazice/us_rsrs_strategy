import pandas as pd

b = pd.read_parquet("upload/bars_daily.parquet",
                    columns=["date", "symbol", "close", "volume", "amount", "mcap"])

for s in ["HONA", "VMRK"]:
    g = b[b.symbol == s].sort_values("date")
    na = g[g.amount.isna()]
    print(f"=== {s} ===")
    print(f"  行数 {len(g)}  日期 {g.date.min().date()} ~ {g.date.max().date()}")
    print(f"  amount 缺失 {len(na)} 行: "
          + ", ".join(str(d.date()) for d in na.date.tolist()[:12]))
    print(f"  缺 amount 时 close 是否有值: {int(g[g.amount.isna()].close.notna().sum())}/{len(na)}")
    print(f"  缺 amount 时 volume 是否有值: {int(g[g.amount.isna()].volume.notna().sum())}/{len(na)}")
    print(f"  volume>0 但 amount 空缺: {int(((g.amount.isna()) & (g.volume > 0)).sum())} 行")
    head = g.head(4)[["date", "close", "volume", "amount"]]
    print("  最早 4 行:")
    for r in head.itertuples():
        print(f"    {r.date.date()} close={r.close} vol={r.volume} amt={r.amount}")
    print()
