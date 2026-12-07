"""生成 upload/mcap_base.csv：以当前（已矫正）基板为锚，供 update.py 按涨跌幅外推市值。

为什么不再用股本
----------------
总市值 = 股本 × 价格。基板本次已把 501 只的市值全部核对矫正过，之后市值只需
**随涨跌幅变化**：mcap_t = mcap_base × (close_t / close_base)。
不再需要股本表，也就绕开了各数据源股本字段不一致的问题。

前提：app/close 用的是同一套后复权价，比值即该票的累计涨跌幅（含分红再投）。
"""
from __future__ import annotations

import pandas as pd

bars = pd.read_parquet("upload/bars_daily.parquet",
                       columns=["date", "permno", "symbol", "close", "mcap"])
day = bars.date.max()
cur = bars[bars.date == day].copy()

out = cur[["permno", "symbol", "close", "mcap"]].rename(
    columns={"close": "base_close", "mcap": "base_mcap"})
out["base_date"] = day.strftime("%Y-%m-%d")
out = out.sort_values("symbol")
out.to_csv("upload/mcap_base.csv", index=False)

print(f"锚定日 {day.date()}，写入 {len(out)} 只 -> upload/mcap_base.csv")
print(out.head(5).to_string(index=False, formatters={
    "base_close": "{:.2f}".format, "base_mcap": "{:,.0f}".format}))
print(f"\n市值合计 {out.base_mcap.sum()/1e12:.3f} 万亿美元")
