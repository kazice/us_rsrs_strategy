"""生成 / 增量更新 upload 下的三个数据文件（与 latest_data 隔离）。

数据流
------
    预热段  latest_data[2024-06 : 末日]     ← 只读，提供指标所需的历史
    新增段  新浪[末日+1 : today]             ← 拉取
    拼接 → 重算指标 → 只输出 date >= OUTPUT_START(2025-12-31) 的行

口径
----
- **价格**：新浪返回的是**未复权原始价**（不是拆股调整价，旧注释写错了）。
  每票算 `k = bars.close[末日] / sina.close[末日]` 接上 latest_data 后复权尺度，
  新增行 `close = sina × k`。拆股会在原始序列里留下整倍数断层，由 `back_adjust()`
  检测并按「最接近的常见拆股比例」把断层之后的价格复权回去，使序列连续。
- **市值**：`mcap = 实时股本 × 新浪当日收盘`。已验证与 latest_data 同日误差 ≤0.23%。
- **成交额**：新浪 `a` 字段（真实值）。
- **permno**：老票沿用 latest_data；新票从 1_000_001 起分配，写 permno_map.csv。

用法
----
    python upload/update.py --init          # 首次：从 latest_data 建立基线，并补最新
    python upload/update.py                 # 增量更新到最新
    python upload/update.py --limit 20      # 小样本试跑
    python upload/update.py --verify        # 只做质量校验，不写盘
"""
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "latest_data"
OUT = ROOT / "upload"

OUTPUT_START = "2025-12-31"        # upload 只保留这一天之后
WARMUP_START = "2024-06-01"        # 指标预热起点
SECTOR_ETFS = ["XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU", "XLC", "XLRE"]
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Referer": "https://finance.sina.com.cn"}

MA_WIN = {"ma20": (20, 10), "ma50": (50, 50), "ma60": (60, 30), "ma200": (200, 200)}


def sina_sym(s: str) -> str:
    """新浪美股代码用点号（BRK.B / BF.B），本地成分表用连字符（BRK-B / BF-B）。

    不改这一步，这两只每天都会被当成抓取失败，直接从成分池里消失。
    """
    return str(s).replace("-", ".")
SLOPES = {"slope20_5d": ("ma20", 5), "slope60_5d": ("ma60", 5), "slope20_10d": ("ma20", 10)}
ADX_N, RSRS_N, RSRS_M = 14, 20, 40
TURN_WIN = [(20, 10), (120, 60)]
# 当日换手率折算权重。
#
# 历史口径 0.48 的来源是「收盘前 30 分钟决策，当日成交额只走完约 48%」。
# 但现在 upload 拉的是**收盘后**新浪完整日线，当日成交额已经是全天值，
# 再乘 0.48 会系统性低估当日换手率（远端 us_rsrs_strategy 也在文档里
# 明确写了「实盘不再乘 0.48，乘两遍会重复折价」）。
# 因此这里改为 1.0，与 latest_data（回测）保持一致。
TODAY_W = 1.0


# ---------------------------------------------------------------- 抓取


def fetch_daily(symbol: str, retries: int = 3) -> pd.DataFrame | None:
    """新浪日线：返回 date/open/high/low/close/vol/amt（拆股调整价）。"""
    url = ("https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20_x=/"
           f"US_MinKService.getDailyK?symbol={symbol}&___qn=3")
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA["User-Agent"]})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode("utf-8", errors="ignore")
            m = re.search(r"\((\[.*\])\)", raw, re.S)
            if not m:
                return None
            df = pd.DataFrame(json.loads(m.group(1)))
            if not len(df):
                return None
            df["date"] = pd.to_datetime(df["d"])
            for c in ["o", "h", "l", "c", "v", "a"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            return df.rename(columns={"o": "open", "h": "high", "l": "low",
                                      "c": "close", "v": "vol", "a": "amt"})[
                ["date", "open", "high", "low", "close", "vol", "amt"]
            ]
        except Exception:
            if i == retries - 1:
                return None
            time.sleep(1.0 * (i + 1))
    return None


SIMPLE_RATIOS = np.array([1/20, 1/15, 1/12, 1/10, 1/8, 1/6, 1/5, 1/4, 1/3, 1/2,
                          2, 3, 4, 5, 6, 8, 10, 12, 15, 20])

# 市值以 upload/mcap_base.csv 为锚：mcap_t = 基板市值 × (close_t / close_base)。
# 基板是逐只核对矫正过的 501 只市值，之后只随涨跌幅变化，不依赖任何数据源的股本字段
# （KMB 新浪报 1.85 倍、ECHO 少一位数、COR 匹到已退市公司，靠股本算市值就会跟着错）。
# 日常校验见 upload/check_sources.py：新浪 vs 腾讯只比当日涨跌幅，差 >2pp 记异常。


def back_adjust(df: pd.DataFrame, anchor: pd.Timestamp | None = None) -> tuple[pd.DataFrame, float]:
    """检测拆股/并股并把断层之后的行情复权，使序列连续（后复权口径）。

    新浪返回的是**未复权原始价**（注释里曾写「拆股调整价」，实测不成立）：
    SNDK 2026-11-20 十拆一，前收 755.16、当日 79.24，序列直接断成两截，
    均线/斜率/ADX/RSRS 全都被这一刀带偏，之后 60~200 个交易日都过不了趋势闸。

    做法：找到日环比落在 [(1/20),(20)] 之外、且接近某个常见拆股比例的断点，
    把该日及之后的价格除以累计比例（等价于以最早的价格为基准做后复权），
    同时把成交量乘回去，保证 amount = 价 × 量 不变。

    比例的估法很关键：**用「前收 ÷ 当日开盘」估，不要用收盘**。
    收盘环比含了整天的涨跌，拆股当天又常常波动很大，会把比例估偏——
    SNDK 8 拆 1 且当天 −16%，收盘环比是 0.1049，反而更接近 1/10，会被误判成十拆一
    （后复权价会算成 853 而不是行情软件的 682）。开盘价只含隔夜跳空，稳定得多：
    755.16 / 89.98 = 8.39 → 落回 8。

    返回 (复权后的 df, 累计复权因子)。无拆股时因子为 1。
    """
    c = df.close.to_numpy(float)
    o = df.open.to_numpy(float) if "open" in df.columns else c
    if len(c) < 2:
        return df, 1.0
    factor = np.ones(len(c))
    for i in range(1, len(c)):
        r = c[i] / c[i - 1]
        if 0.3 < r < 3.0:                      # 单日 ±200% 以内视为正常波动
            continue
        basis = o[i] if np.isfinite(o[i]) and o[i] > 0 else c[i]
        est = c[i - 1] / basis                 # ≈ 价格倍数（只含跳空，不含全天涨跌）
        near = SIMPLE_RATIOS[np.argmin(np.abs(np.log(SIMPLE_RATIOS) - np.log(est)))]
        if abs(est / near - 1) < 0.25:         # 落在常见比例 25% 以内才认
            # near 是「1 股拆成几股」的倍数（8），累乘因子要取倒数（1/8），
            # 因为复权是「价格 ÷ 累计因子」= 价格 × 8
            factor[i] = 1.0 / near
    if np.all(factor == 1.0):
        return df, 1.0
    cum = np.cumprod(factor)
    # 新浪返回的是**上市至今**的全历史，几十年前的拆股也会被检出。
    # 绝不能把它们累乘进来（否则 AAPL 会被乘 32、V 乘 4），必须以基线日为锚点归一化：
    # 锚点当天因子=1，只有锚点之后的拆股才真正影响拼接。
    if anchor is not None:
        pos = np.where(df.date.to_numpy() <= np.datetime64(anchor))[0]
        if len(pos):
            cum = cum / cum[pos[-1]]
    out = df.copy()
    for col in ("open", "high", "low", "close"):
        out[col] = out[col] / cum
    if "vol" in out.columns:
        out["vol"] = out["vol"] * cum
    return out, float(cum[-1])


def fetch_shares(symbols: list[str], chunk: int = 40) -> dict[str, float]:
    """实时快照，返回 {symbol: 总股本}（字段 [19]）。"""
    out: dict[str, float] = {}
    for i in range(0, len(symbols), chunk):
        batch = symbols[i: i + chunk]
        url = "https://hq.sinajs.cn/list=" + ",".join(f"gb_{s.lower()}" for s in batch)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                raw = r.read().decode("gbk", errors="ignore")
            for line in raw.strip().split("\n"):
                if '="' not in line:
                    continue
                k = line.split("=")[0].replace("var hq_str_gb_", "").strip().upper()
                p = line.split('="', 1)[1].rstrip('";').split(",")
                if len(p) > 19 and p[19]:
                    try:
                        out[k] = float(p[19])
                    except ValueError:
                        pass
        except Exception:
            pass
        time.sleep(0.3)
    return out


# ---------------------------------------------------------------- 指标


def compute_indicators(g: pd.DataFrame) -> pd.DataFrame:
    g = g.sort_values("date").reset_index(drop=True)
    c, h, l = g.close, g.high, g.low

    for name, (w, mp) in MA_WIN.items():
        g[name] = c.rolling(w, min_periods=mp).mean()
    for name, (src, lag) in SLOPES.items():
        g[name] = g[src] - g[src].shift(lag)

    up, dn = h.diff(), -l.diff()
    pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=g.index)
    mdm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=g.index)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / ADX_N, adjust=False, min_periods=ADX_N).mean()
    pdi = 100 * pdm.ewm(alpha=1 / ADX_N, adjust=False, min_periods=ADX_N).mean() / atr
    mdi = 100 * mdm.ewm(alpha=1 / ADX_N, adjust=False, min_periods=ADX_N).mean() / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    g["plus_di14"], g["minus_di14"] = pdi, mdi
    g["adx14"] = dx.ewm(alpha=1 / ADX_N, adjust=False, min_periods=ADX_N).mean()

    hv, lv = h.to_numpy(), l.to_numpy()
    raw = np.full(len(g), np.nan)
    for i in range(RSRS_N - 1, len(g)):
        y, x = hv[i - RSRS_N + 1: i + 1], lv[i - RSRS_N + 1: i + 1]
        if np.isnan(y).any() or np.isnan(x).any():
            continue
        vx = np.var(x)
        if vx <= 0:
            continue
        b = np.cov(x, y, bias=True)[0, 1] / vx
        rr = np.corrcoef(x, y)[0, 1]
        if np.isnan(b) or np.isnan(rr) or abs(b) > 10 or rr ** 2 < 0.5:
            continue
        raw[i] = b * rr ** 2
    g["rsrs20_40_raw"] = raw
    s = pd.Series(raw, index=g.index)
    z = np.full(len(g), np.nan)
    for i in range(RSRS_M, len(g)):
        hist = s.iloc[i - RSRS_M: i].dropna()
        if len(hist) >= RSRS_M * 0.5 and hist.std() > 0:
            z[i] = (s.iloc[i] - hist.mean()) / hist.std()
    g["rsrs20_40_z"] = z

    tv = g.amount / g.mcap.where(g.mcap > 0)
    g["turnover"] = tv

    def _wmean(s, w, mp):
        """当日按 TODAY_W 折算的加权均值（实盘口径：收盘前下单，当日只走了 48%）。"""
        ssum = s.rolling(w, min_periods=1).sum()
        cnt = s.notna().rolling(w, min_periods=1).sum()
        return ((ssum - s + TODAY_W * s) / cnt).where(cnt >= mp)

    g["turn20"] = _wmean(tv, 20, 10)
    g["turn120"] = _wmean(tv, 120, 60)
    g["turn_score"] = g.turn20 ** 2 / g.turn120.where(g.turn120 > 0)

    for col, mp in [("ma20", 10), ("ma50", 50), ("ma60", 30), ("ma200", 200),
                    ("slope20_5d", 5), ("slope60_5d", 5), ("slope20_10d", 10),
                    ("adx14", ADX_N), ("rsrs20_40_raw", RSRS_N), ("rsrs20_40_z", RSRS_M),
                    ("turn20", 10), ("turn120", 60), ("turn_score", 60)]:
        idx = np.arange(len(g))
        st = np.zeros(len(g), dtype="int8")
        st[idx < mp] = 1
        st[g[col].isna().to_numpy() & (idx >= mp)] = 2
        g[f"{col}_state"] = st
    return g


# ---------------------------------------------------------------- 主流程


def load_baseline():
    bars = pd.read_parquet(SRC / "bars_daily.parquet")
    etf = pd.read_parquet(SRC / "etf_daily.parquet")
    mem = pd.read_parquet(SRC / "members_daily.parquet")
    return bars, etf, mem


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true", help="首次建立基线")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()

    OUT.mkdir(exist_ok=True)
    bars0, etf0, mem0 = load_baseline()
    last = bars0.date.max()
    print(f"基线: latest_data 至 {last.date()}, {bars0.permno.nunique()} 只")

    # 1) 每票 k（后复权 / 新浪）
    kmap_file = OUT / "adjust_k.csv"
    base_last = (bars0[bars0.date == last]
                 .set_index("permno")[["symbol", "close", "mcap"]])
    # 票池来自 permno_map（由 update_members.py 维护，含新纳入的合成 permno）
    pm = pd.read_csv(OUT / "permno_map.csv", dtype={"symbol": str})
    permnos = pm.permno.astype("int64").tolist()
    syms = pm.symbol.tolist()
    if a.limit:
        permnos, syms = permnos[: a.limit], syms[: a.limit]

    print(f"拉取 {len(syms)} 只的末段数据用于算 k ...")
    sina_last = {}
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(fetch_daily, sina_sym(s)): s for s in syms}
        for f in as_completed(futs):
            s = futs[f]
            try:
                df = f.result()
                if df is not None and len(df):
                    row = df[df.date == last]
                    if len(row):
                        sina_last[s] = float(row.close.iloc[0])
            except Exception:
                pass
    print(f"  成功 {len(sina_last)}/{len(syms)}")

    krows = []
    for p, s in zip(permnos, syms):
        if p in base_last.index:
            # 老票：用最后一天的 bars 后复权价 / 新浪价 求复权比例
            if s in sina_last and sina_last[s] > 0:
                k = float(base_last.loc[p, "close"]) / sina_last[s]
                krows.append({"permno": int(p), "symbol": s, "k": k,
                              "bars_close": float(base_last.loc[p, "close"]),
                              "sina_close": sina_last[s]})
        else:
            # 新纳入的票（合成 permno）：无历史后复权基准，k=1，
            # 即直接采用新浪的拆股调整价，并按实时股本 × 该价算市值
            krows.append({"permno": int(p), "symbol": s, "k": 1.0,
                          "bars_close": np.nan, "sina_close": np.nan})
    kdf = pd.DataFrame(krows)
    print(f"k 计算完成: {len(kdf)} 只 | 中位 {kdf.k.median():.4f}")

    if a.verify:
        print("\n=== 抽样 ===")
        print(kdf.head(10).to_string(index=False))
        return 0

    # adjust_k.csv 要等拆股修正完再写（见下），这里先不落盘

    # 2) 拉新浪全段（2024-06 起），与 latest_data 拼接
    print("\n拉取全段日线 ...")
    frames = []
    fails = []
    done = 0
    cums: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(fetch_daily, sina_sym(s)): (p, s) for p, s in zip(permnos, syms)}
        for f in as_completed(futs):
            p, s = futs[f]
            done += 1
            try:
                df = f.result()
                if df is None or not len(df):
                    fails.append(s)
                    continue
                df, cum = back_adjust(df, anchor=last)
                if cum != 1.0:
                    print(f"  [拆股复权] {s}: 累计因子 {cum:.4f}")
                cums[s] = cum
                k = kdf.loc[kdf.permno == p, "k"]
                if not len(k):
                    continue
                k = float(k.iloc[0])
                df = df[df.date >= pd.Timestamp(WARMUP_START)].copy()
                df["permno"] = int(p)
                df["symbol"] = s
                df["close"] = df.close * k
                df["open"] = df.open * k
                df["high"] = df.high * k
                df["low"] = df.low * k
                df["amount"] = df.amt
                df = df.rename(columns={"vol": "volume"})
                frames.append(df[["permno", "date", "symbol", "open", "high", "low",
                                  "close", "volume", "amount"]])
            except Exception:
                fails.append(s)
            if done % 100 == 0:
                print(f"  {done}/{len(syms)}")
    print(f"  成功 {len(frames)}, 失败 {len(fails)}")

    if not frames:
        print("无数据，退出")
        return 1

    sina_all = pd.concat(frames, ignore_index=True)

    # 拆股修正后重写换算因子：表里 close = 原始价 / 累计因子 × k，而实时报价是原始价，
    # 所以喂给实盘的 k 要再除以累计因子（SNDK 十拆一后 k 从 ~1 变成 ~10）。
    if cums:
        kdf["k"] = [k / cums.get(s, 1.0) for k, s in zip(kdf.k, kdf.symbol)]
    kdf.to_csv(kmap_file, index=False)
    print(f"已写 {kmap_file}")

    # 3) 实时股本 -> 市值
    print("拉取实时股本 ...")
    # 快照也用点号取，取回来再按本地连字符名映射
    raw_shares = fetch_shares(sorted({sina_sym(s) for s in syms if s in set(kdf.symbol)}))
    shares = {s: raw_shares[sina_sym(s)] for s in syms if sina_sym(s) in raw_shares}
    # 新浪快照对 BRK.B / BF.B 返回空，用 latest_data 末日 mcap/close 反推股本兜底
    # （股本变动极慢，差一两周不影响市值门槛判断）
    last_rows = bars0.sort_values("date").groupby("permno").tail(1).set_index("permno")
    implied = (last_rows.mcap / last_rows.close).to_dict()
    filled = 0
    for p, s in zip(permnos, syms):
        if s not in shares and p in implied and np.isfinite(implied[p]):
            shares[s] = float(implied[p])
            filled += 1
    print(f"  成功 {len(shares)}/{len(syms)}（其中 {filled} 只用 latest_data 反推）")
    sina_all["shares"] = sina_all.symbol.map(shares)
    # close 已被 k 缩放为后复权价，除以 k 还原为新浪原始价，再乘股本得真实市值
    # 去掉 .OLD 后可能出现同名（如 SKYD 有两个 permno），去重后再做映射
    kmap_s = kdf.drop_duplicates("symbol", keep="first").set_index("symbol").k
    sina_all["mcap"] = sina_all.shares * (sina_all.close / sina_all.symbol.map(kmap_s))

    # 基板锚定：市值只随涨跌幅走，不再依赖任何数据源的股本字段。
    #    mcap_t = mcap_base × (close_t / close_base)
    # 基板（upload/mcap_base.csv）是逐只核对矫正过的 501 只市值，锚定在那一天。
    # 这样各源股本口径不一致（KMB 1.85 倍、ECHO 少一位数）就彻底绕开了；
    # 涨跌幅只要和新浪/腾讯对得上，市值自然对得上。
    base_path = OUT / "mcap_base.csv"
    if base_path.exists():
        bt = pd.read_csv(base_path)
        b_map = dict(zip(bt.permno.astype("int64"), bt.base_mcap.astype(float)))
        c_map = dict(zip(bt.permno.astype("int64"), bt.base_close.astype(float)))
        bm = sina_all.permno.map(b_map)
        bc = sina_all.permno.map(c_map)
        ok = bm.notna() & bc.notna() & (bc > 0)
        if int(ok.sum()):
            print(f"  按基板锚定市值 {int(ok.sum())} 行"
                  f"（锚定日 {bt.base_date.iloc[0]}，表内 {len(bt)} 只）")
            sina_all["mcap"] = np.where(ok, bm * (sina_all.close / bc), sina_all["mcap"])

    # 4) 拼上 latest_data 的预热段 + 计算指标
    print("合并并计算指标 ...")
    cols = ["permno", "date", "symbol", "open", "high", "low", "close",
            "volume", "amount", "mcap"]
    base = bars0[["permno", "date", "symbol", "open", "high", "low", "close",
                  "amount", "mcap"]].copy()
    base["volume"] = np.nan   # latest_data 无 volume 列，预热段留空（策略不用）
    base = base[cols]
    merged = pd.concat([base, sina_all[cols]], ignore_index=True)
    # keep="first"：重叠区优先用 latest_data 的原值（真实后复权价与真实市值），
    # 新浪数据只补 latest_data 之后的新增段。
    # 若用 keep="last"，等于拿「最新 k」和「最新股本」去反推历史，会造成
    # close 偏 0.2%、mcap 偏到 +15%（p95）。
    merged = merged.drop_duplicates(["permno", "date"], keep="first").sort_values(["permno", "date"])

    out_frames = []
    for p, g in merged.groupby("permno"):
        out_frames.append(compute_indicators(g))
    result = pd.concat(out_frames, ignore_index=True)
    result = result[result.date >= pd.Timestamp(OUTPUT_START)].sort_values(["permno", "date"])

    # 只保留最新交易日在册的成分股（约 503 只），剔除期内已退市的票。
    # 必须用 upload/members_daily 的最新一天：latest_data 的 mem0 冻结在基线日，
    # 用它会把 update_members 新分配的 permno（1_000_001+）全部滤掉，新票永远进不来。
    mem_new_path = OUT / "members_daily.parquet"
    mem_alive = pd.read_parquet(mem_new_path) if mem_new_path.exists() else mem0
    mem_alive = mem_alive[mem_alive.date <= result.date.max()]
    alive_day = mem_alive.date.max()
    alive = mem_alive.loc[mem_alive.date == alive_day, "permno"].astype("int64").unique()
    before = result.permno.nunique()
    result = result[result.permno.isin(alive)].reset_index(drop=True)
    print(f"成分股过滤（{alive_day.date()} 在册）: {before} -> {result.permno.nunique()} 只")

    print(f"输出 {len(result):,} 行, {result.date.min().date()} ~ {result.date.max().date()}")

    # 5) 写盘
    result.to_parquet(OUT / "bars_daily.parquet", index=False, compression="zstd")
    print(f"已写 {OUT/'bars_daily.parquet'}")

    # 注意：etf_daily 由 update_etf.py 负责，members_daily 由 update_members.py 负责，
    # 这里不写这两张表，避免覆盖它们各自的增量结果。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
