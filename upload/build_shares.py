"""建立 upload/shares.csv：每只票的**真实总股本**（WIND 口径优先）。

为什么是股本而不是市值倍数
--------------------------
总市值 = 总股本 × 价格。市值错的根子是股本错，所以修就应该修股本：
mcap 由「股本 × 当日价格」自然算出，表内自洽、可审计，价格天天变也不用再管。
用倍数缩放 mcap 会让它不再等于 股本×价格，且股本一旦变动就永久失效。

数据来源
--------
1. WIND `get_stock_fundamentals` 的「总股本」（upload/wind_screen.csv，448 只）
2. 用户逐只核对的市值（unit=亿），反推股本 = 市值 / 当日真实价（53 只）
   真实价 = 表内后复权收盘 ÷ k（k 见 upload/adjust_k.csv；无拆股的票 k=1）

输出
----
symbol, permno, shares, source, basis_date
shares 是**未复权口径的真实总股本**，与 update.py 里
`mcap = shares × (close / k)` 的写法配套。
"""
from __future__ import annotations

import pandas as pd

DAY = "2026-12-04"
UNIT = {"亿元": 1e8, "万亿元": 1e12, "万元": 1e4, "元": 1.0}

USER_YI = {
    "A": 520, "AIG": 414, "ALL": 666.78, "C": 1913.3, "CCI": 370, "CI": 720,
    "CME": 1152, "CMS": 223.7, "COO": 117, "COR": 683.5, "DD": 209, "DELL": 2104,
    "DOW": 208, "FANG": 509, "FAST": 616.79, "FLEX": 259, "FOX": 263.5, "FOXA": 295,
    "GD": 1009.7, "GL": 116.58, "GM": 715.33, "GOOG": 35100, "GS": 2322, "HPE": 583.78,
    "ICE": 999.46, "IEX": 172, "INTU": 735.53, "IP": 167, "IR": 339, "IT": 119.56,
    "JBL": 244.09, "KEY": 202, "KIM": 168, "LEN": 188, "LIN": 2403.5, "MGM": 82,
    "MOS": 65, "MSI": 924, "NDAQ": 624, "NOW": 874.81, "P": 360, "PEG": 380,
    "PM": 2956, "PSA": 632.46, "Q": 232.35, "RTX": 2751, "STT": 438.4, "SW": 218.57,
    "TEL": 610.36, "TPL": 195.83, "TXT": 137.5, "USB": 879.14, "WTW": 330.6,
}


def fetch_live_prices(symbols, chunk: int = 50) -> dict[str, float]:
    """从新浪快照取当前价（field[1]）。免费，用于把「当日市值」反推成股本。"""
    import urllib.request

    out: dict[str, float] = {}
    syms = [s.upper().replace("-", ".") for s in symbols]
    for i in range(0, len(syms), chunk):
        batch = syms[i:i + chunk]
        url = "https://hq.sinajs.cn/list=" + ",".join(f"gb_{s.lower()}" for s in batch)
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"})
        try:
            raw = urllib.request.urlopen(req, timeout=20).read().decode("gbk", "ignore")
        except Exception:                                    # noqa: BLE001
            continue
        for line in raw.splitlines():
            if '="' not in line:
                continue
            head, _, body = line.partition('="')
            key = head.rsplit("_", 1)[-1].upper()
            parts = body.rstrip('";').split(",")
            if len(parts) < 2:
                continue
            try:
                px = float(parts[1])
            except ValueError:
                continue
            if px > 0:
                out[key.replace(".", "-")] = px
    return out


def nz(s):
    return str(s).upper().replace(".", "-").replace("_", "-").strip()


def base_code(c):
    return nz(str(c).rsplit(".", 1)[0])


def main() -> int:
    bars = pd.read_parquet("upload/bars_daily.parquet",
                           columns=["date", "permno", "symbol", "close", "mcap"])
    last = bars.date.max()
    cur_df = bars[bars.date == last].drop_duplicates("symbol").copy()
    cur_df["key"] = cur_df.symbol.map(nz)
    cur = cur_df.set_index("key")          # 用规范化后的代码做索引

    k = pd.read_csv("upload/adjust_k.csv", dtype={"symbol": str})
    kmap = dict(zip(k.symbol.str.upper(), k.k.astype(float)))

    # 1) WIND 直接给总股本
    w = pd.read_csv("upload/wind_screen.csv", dtype=str, keep_default_na=False)
    w["shares_win"] = pd.to_numeric(w.shares, errors="coerce")
    w["mcap_abs"] = pd.to_numeric(w.mcap, errors="coerce") * w.unit.map(UNIT)
    rows = []
    for r in w.itertuples():
        if (r.currency != "USD" or pd.isna(r.shares_win) or r.shares_win <= 0
                or base_code(r.windcode) != nz(r.symbol)):
            continue
        rows.append({"symbol": r.symbol, "shares": float(r.shares_win), "source": f"wind:{r.windcode}"})

    have = {nz(r["symbol"]) for r in rows}
    print(f"WIND 总股本 {len(rows)} 只")

    # 2) 剩下的 53 只：WIND 按代码匹配不到，但新浪与腾讯在 12-04 上基本一致，
    #    所以**保持新浪 12-04 的隐含股本**（不拿用户 12-08 的市值去改写 12-04 数据）。
    #    只有核对出异常的那几只才用明确覆盖值。
    MANUAL = {
        "COR": (683.1e8 / 358.81, "腾讯12-04市值683.1亿；新浪错4.3倍(匹配到已退市Coresite)"),
        "P": (374.6e8 / 112.41, "腾讯12-04市值374.6亿；新浪偏低15%"),
        "FOXA": (422e6, "A/B 两类总股本同为4.22亿；原567.9M是错值"),
    }
    n_keep = n_manual = 0
    for sym in USER_YI:
        key = nz(sym)
        if key in have or key not in cur.index:
            continue
        s = cur.loc[key]
        if sym.upper() in MANUAL:
            rows.append({"symbol": s.symbol, "shares": MANUAL[sym.upper()][0],
                         "source": "manual:" + MANUAL[sym.upper()][1][:24]})
            n_manual += 1
        else:
            kk = kmap.get(key, 1.0) or 1.0
            rows.append({"symbol": s.symbol, "shares": float(s.mcap) / (float(s.close) / kk),
                         "source": "sina(与腾讯一致)"})
            n_keep += 1
        have.add(key)
    print(f"其余 53 只：沿用新浪/腾讯一致口径 {n_keep} 只，人工覆盖 {n_manual} 只")

    out = pd.DataFrame(rows)
    out["symbol_key"] = out.symbol.map(nz)
    out = out.merge(cur.reset_index()[["symbol", "permno"]].assign(
        symbol_key=lambda d: d.symbol.map(nz))[["symbol_key", "permno"]],
        on="symbol_key", how="left").drop(columns="symbol_key")
    out["basis_date"] = DAY
    out = out[["symbol", "permno", "shares", "source", "basis_date"]].sort_values("symbol")

    missing = [s for s in cur.index if s not in have]
    if missing:
        print(f"缺股本 {len(missing)} 只：{missing[:20]}")
    out.to_csv("upload/shares.csv", index=False)
    print(f"\n已写 upload/shares.csv：{len(out)} 只")
    print(out.head(6).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
