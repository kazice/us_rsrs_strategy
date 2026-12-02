"""板块轮动 + 个股换手率排序 回测（benchmark）。

口径见同目录 README.md。核心规则：
1. 板块池 10 个 SPDR 行业 ETF（不含 XLRE 房地产）
2. 板块层按 RSRS 取前 3；每板块按 turn20^2/turn120 取前 3 → 9 只候选池
3. 趋势闸 6 条全 AND；MA20 只看 10 日斜率、MA60 看 5 日斜率；ADX > 10
4. **熊市判定**：SPY 收盘价低于 MA200 的天数，过去 21 个交易日中占比 > 50%
   （等价于 bear_ratio21 > 0.5，实测与 is_bull 字段 1474/1474 完全一致）
5. **熊市不买个股，改买板块 ETF**（RSRS 前 3 ∩ 120 日加权斜率前 3 的交集）
6. **牛市空仓补选**：调仓日选不出时，次一交易日起逐日重试，直到选出或到下一调仓日
7. 换手率折算：回测 1.0（实盘 0.48）
8. 个股止损 −10%；止损在每月 11 号前可补买 1 次且不得重复该票
9. 同标的跨期继续持有不重复收费
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA = ROOT / "latest_data"      # 默认用基板数据；传 --data-dir upload 即用实盘数据
BASELINE_DIR = ROOT / "reports" / "baseline"   # 基线固定放这里
LOGS_DIR = ROOT / "logs"                       # 参数试验按时间戳归档

SECTOR_ETFS = ["XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU", "XLC"]
BENCH = "SPY"

ADX_MIN = 10.0
MCAP_MIN = 500e8
TURN_CAP = 0.20
TOPN_SECTOR = 3
TOPN_STOCK = 3
STOP_LOSS = 0.10
REFILL_DAY = 15
BEAR_TOPN = 3
BEAR_RATIO = 0.5      # 过去 21 日中跌破 MA200 的比例阈值

# 移动止盈：峰值浮盈超过 TP_PROFIT 之后，固定的 -10% 止损已经离得太远（等于没有保护），
# 改看均线——收盘跌破 MA(TP_MA) 就卖出，空仓交给「牛市空仓逐日补选」处理。
#
# 为什么是 30 天而不是 20 天：MA20 太贴近价格，趋势中的正常回调就会被打掉
# （复测时样本内 -12pp）；MA40 以上又几乎不触发。25~30 之间结果一致，取 30 更保守。
TP_PROFIT = 0.10
TP_MA = 30

# 买入前不能出现「完整的一段连续下跌」：窗口内存在 DOWN_RUN_MAX 连跌就不买。
#
# 挡的是「一根大阳线把均线弄乱」的形态：财报跳空把 MA20 顶上去、MA60/MA200 滞后，
# 六条趋势闸全部满足，但股价其实已经在回吐（ABNB 2025-02 就是这样被买进去的）。
# 这种票没有真正的多头趋势，只是均线被单日跳动拉变形了。
#
# 窗口取 20 天而不是 10 天：6 连跌最后一天滑出 10 日窗口只要 6 个交易日，
# 而「空仓逐日补选」天天重试，第二天连跌数降到 5 就会把同一只票又买回来。
# 20 天窗口能让整段 6 连跌在窗口内停留足够久，真正把它挡在门外。
DOWN_RUN_WIN = 20
DOWN_RUN_MAX = 6

# 末端相位保护：板块自己已经加速到位、个股又大幅偏离 MA60 时不买。
# 两个条件必须同时成立——单看板块斜率会误杀 SNDK/MRNA 那种「板块温和、个股强势」的票，
# 单看个股乖离会误杀所有大牛股（乖离 >25% 那组平均 +18.25%）。
# 典型命中的是 OXY 2026-03-31：XLE 60 日斜率 +0.504 %/天（全样本最陡）、
# 个股离 MA60 +29.3%，板块和个股同处加速末端，买入即见顶。
SECTOR_SLOPE60_MAX = 0.40      # 板块 ETF 最近 60 日斜率上限，%/天
STOCK_BIAS60_MAX = 0.20        # 个股收盘相对 MA60 的乖离上限

DEFAULT_START = "2021-12-31"   # 策略定义的回测起点

PARAM_KEYS = ["ADX_MIN", "MCAP_MIN", "TURN_CAP", "TOPN_SECTOR", "TOPN_STOCK",
              "STOP_LOSS", "REFILL_DAY", "BEAR_TOPN", "BEAR_RATIO",
              "DOWN_RUN_WIN", "DOWN_RUN_MAX",
              "SECTOR_SLOPE60_MAX", "STOCK_BIAS60_MAX",
              "TP_PROFIT", "TP_MA", "DEFAULT_START"]


def _rolling_slope_pct(close: pd.Series, n: int) -> pd.Series:
    """最近 n 日收盘的线性回归斜率，折算成 %/天（与临时脚本的口径一致）。"""
    y = close.astype(float).reset_index(drop=True)
    idx = pd.Series(np.arange(len(y)), dtype=float)
    sy = y.rolling(n).sum()
    sz = (y * idx).rolling(n).sum()
    start = idx.shift(n - 1)
    sxy = sz - start * sy                      # Σ (k - 窗口起点) * y[k]
    sx = n * (n - 1) / 2
    sxx = (n - 1) * n * (2 * n - 1) / 6
    slope = (n * sxy - sx * sy) / (n * sxx - sx ** 2)
    return slope / (sy / n) * 100


def run_dir(tag: str) -> Path:
    """一次回测 = 一个目录。

    baseline 是正式基线，固定落在 reports/baseline；其它 tag 视为改参数的试验，
    按时间戳落到 logs/<时间戳>_<tag>/，以免和基线混在一起。
    """
    tag = (tag or "baseline").strip()
    if tag == "baseline":
        return BASELINE_DIR
    return LOGS_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{tag}"


def _dashboard_mod():
    spec = importlib.util.spec_from_file_location(
        "make_dashboard", ROOT / "backtest" / "make_dashboard.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["make_dashboard"] = m
    spec.loader.exec_module(m)
    return m


@dataclass
class Cfg:
    """start 默认策略起点（数据不足时自动退到数据首日）；end 为 None 时跟随数据末日。"""
    start: str | None = DEFAULT_START
    end: str | None = None
    cost: float = 0.0005
    data_dir: str | Path = DEFAULT_DATA


def load_data(data_dir):
    d = Path(data_dir)
    for f in ["bars_daily.parquet", "etf_daily.parquet", "members_daily.parquet"]:
        if not (d / f).exists():
            raise FileNotFoundError(f"缺少 {d / f}，请检查 --data-dir")
    bars = pd.read_parquet(d / "bars_daily.parquet")[
        ["permno", "date", "symbol", "close", "turn20", "turn120", "turn_score", "mcap",
         "ma20", "ma50", "ma60", "ma200", "slope20_10d", "slope60_5d", "adx14"]
    ]
    etf = pd.read_parquet(d / "etf_daily.parquet")[
        ["date", "etf_symbol", "close", "rsrs20_40_z", "slope120_weighted", "bear_ratio21"]
    ]
    mem = pd.read_parquet(d / "members_daily.parquet")
    return bars, etf, mem


def month_ends(cal: pd.DatetimeIndex) -> pd.DatetimeIndex:
    s = pd.Series(cal, index=cal)
    return pd.DatetimeIndex(s.groupby([cal.year, cal.month]).max().values)


def trend_ok(r, sector_slope60: float = float("nan")) -> bool:
    v = (r.ma20, r.ma50, r.ma60, r.ma200, r.slope20_10d, r.slope60_5d, r.adx14, r.close,
         r.down_streak_20d)
    if any(pd.isna(x) for x in v):
        return False
    if not (
        r.ma20 > r.ma60
        and r.slope20_10d > 0
        and r.slope60_5d > 0
        and r.close > r.ma50
        and r.ma50 > r.ma200
        and r.adx14 > ADX_MIN
        and r.down_streak_20d == 0
    ):
        return False
    # 末端相位：板块在加速 + 个股离 MA60 太远，两个同时成立才否掉
    if pd.notna(sector_slope60):
        if sector_slope60 > SECTOR_SLOPE60_MAX and (r.close / r.ma60 - 1) > STOCK_BIAS60_MAX:
            return False
    return True


def _with_derived(bars: pd.DataFrame) -> pd.DataFrame:
    """算一列跨日指标 down_streak_20d。

    含义：过去 DOWN_RUN_WIN 个交易日里，是否出现过**完整的** DOWN_RUN_MAX 连跌
    （1=有，0=没有）。连续下跌指当日收盘低于前一日。

    注意不能写成「当前连跌天数的 rolling.max()」——那样会把起于窗口之外、
    早已反弹的一段旧连跌也算进来（NFLX 2023-12 就是这样被误伤的）。
    这里要求整段连跌都落在窗口内：6 连跌结束于第 q 天，则 q 必须落在
    窗口后段 [p-WIN+K, p]，等价于对标记做 WIN-K+1 的滚动最大值。
    """
    b = bars.sort_values(["permno", "date"]).copy()
    grp = b.groupby("permno")

    down = (b.close < grp.close.shift(1)).astype(int)
    block = (down == 0).cumsum()                    # 每段连续下跌一个编号
    run = down.groupby(block).cumsum()              # 截至当日的连跌天数
    flag = (run >= DOWN_RUN_MAX).astype(float)      # 这一天正好结束一段 ≥K 连跌
    span = DOWN_RUN_WIN - DOWN_RUN_MAX + 1
    streak = flag.groupby(b.permno).transform(
        lambda s: s.rolling(span, min_periods=1).max())

    return bars.assign(down_streak_20d=streak.reindex(bars.index))


class Engine:
    def __init__(self, data_dir=DEFAULT_DATA):
        self.bars, self.etf, self.mem = load_data(data_dir)
        self.bars = _with_derived(self.bars)
        if f"ma{TP_MA}" not in self.bars.columns:
            # 表里只有 ma20/50/60/200，移动止盈要的周期现算一列
            g = self.bars.sort_values(["permno", "date"]).groupby("permno").close
            self.bars = self.bars.assign(
                **{f"ma{TP_MA}": g.transform(
                    lambda s: s.rolling(TP_MA, min_periods=TP_MA).mean())})
        self.snaps = {d: g for d, g in self.bars.groupby("date")}
        self.etf_by_date = {d: g for d, g in self.etf.groupby("date")}
        self.mem_by_date = {d: g for d, g in self.mem.groupby("date")}
        self.sym = self.bars.drop_duplicates("permno").set_index("permno").symbol.to_dict()
        # 每个板块 ETF 在每天 60 日斜率（%/天），给末端相位判断用
        self.sec_slope60 = {}
        for sym, g in self.etf.groupby("etf_symbol"):
            g = g.sort_values("date")
            s = _rolling_slope_pct(g.close, 60)
            self.sec_slope60.update(
                {(d, sym): float(v) for d, v in zip(g.date, s) if pd.notna(v)})

    def bear(self, dt) -> bool:
        e = self.etf_by_date.get(dt)
        if e is None:
            return False
        r = e.loc[e.etf_symbol == BENCH, "bear_ratio21"]
        if not len(r) or pd.isna(r.iloc[0]):
            return False
        return bool(r.iloc[0] > BEAR_RATIO)

    def stock_candidates(self, dt):
        e = self.etf_by_date.get(dt)
        snap = self.snaps.get(dt)
        mem = self.mem_by_date.get(dt)
        if e is None or snap is None or mem is None:
            return []
        e = e[e.etf_symbol.isin(SECTOR_ETFS)].dropna(subset=["rsrs20_40_z"])
        if not len(e):
            return []
        e = e.sort_values("rsrs20_40_z", ascending=False)
        out = []
        for sec in e.etf_symbol.head(TOPN_SECTOR):
            codes = mem.loc[mem.sector_etf == sec, "permno"].unique()
            c = snap[snap.permno.isin(codes)]
            c = c[c.turn20.notna() & (c.turn20 <= TURN_CAP) & c.turn120.notna() & (c.turn120 > 0)]
            c = c[c.turn_score.notna() & c.mcap.notna() & (c.mcap > MCAP_MIN)]
            c = c.sort_values("turn_score", ascending=False).head(TOPN_STOCK)
            if len(c):
                out.append((sec, c.permno.tolist()))
        return out

    def pick_stock(self, cands, dt, exclude=None):
        snap = self.snaps.get(dt)
        if snap is None:
            return None
        for sec, plist in cands:
            for p in plist:
                if p == exclude:
                    continue
                row = snap[snap.permno == p]
                if not len(row) or not trend_ok(row.iloc[0],
                                                self.sec_slope60.get((dt, sec), float("nan"))):
                    continue
                return sec, p, float(row.iloc[0].close)
        return None

    def pick_bear_etf(self, dt):
        e = self.etf_by_date.get(dt)
        if e is None:
            return None
        e = e[e.etf_symbol.isin(SECTOR_ETFS)].dropna(subset=["rsrs20_40_z"])
        if not len(e):
            return None
        top_r = set(e.nlargest(BEAR_TOPN, "rsrs20_40_z").etf_symbol)
        s = e.dropna(subset=["slope120_weighted"])
        if not len(s):
            return None
        both = top_r & set(s.nlargest(BEAR_TOPN, "slope120_weighted").etf_symbol)
        if not both:
            return None
        c = e[e.etf_symbol.isin(both)].sort_values("rsrs20_40_z", ascending=False).iloc[0]
        return str(c.etf_symbol), float(c.close)


def run(cfg: Cfg, dump: bool = False):
    eng = Engine(cfg.data_dir)
    cal = pd.DatetimeIndex(sorted(eng.bars.date.unique()))
    # 未指定区间时自动跟随数据实际范围，保证 upload 更新后回测能覆盖到最新
    if cfg.start:
        cal = cal[cal >= pd.Timestamp(cfg.start)]
    if cfg.end:
        cal = cal[cal <= pd.Timestamp(cfg.end)]
    if not len(cal):
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    rebal = month_ends(cal)

    px = eng.bars.pivot_table(index="date", columns="permno", values="close")
    epx = eng.etf.pivot_table(index="date", columns="etf_symbol", values="close")

    nav_rows, trades, cand_rows = [], [], []
    capital = 1.0
    cur = None

    for i, dt in enumerate(rebal):
        nxt = rebal[i + 1] if i + 1 < len(rebal) else cal[-1]
        if dt not in px.index:
            continue
        hold_days = cal[(cal > dt) & (cal <= nxt)]
        if not len(hold_days):
            continue

        is_bear = eng.bear(dt)
        cands = eng.stock_candidates(dt) if not is_bear else []
        if dump and not is_bear:
            snap = eng.snaps[dt]
            for sec, pl in cands:
                for p in pl:
                    r = snap[snap.permno == p].iloc[0]
                    cand_rows.append(dict(
                        date=dt, sector=sec, permno=p, symbol=eng.sym.get(p, ""),
                        turn_score=r.turn_score, adx=r.adx14,
                        sector_slope60=eng.sec_slope60.get((dt, sec)),
                        ok=trend_ok(r, eng.sec_slope60.get((dt, sec), float("nan")))))

        # ---------- 调仓日决策
        target = None
        if is_bear:
            got = eng.pick_bear_etf(dt)
            if got:
                target = (got[0], "etf", got[1], got[0], got[0])
        else:
            got = eng.pick_stock(cands, dt)
            if got:
                sec, p, pxf = got
                target = (p, "stock", pxf, sec, eng.sym.get(p, ""))

        if cur is not None and target is not None and cur["key"] == target[0]:
            pass  # 同标的续持
        else:
            if cur is not None:
                pr = (px.at[dt, cur["key"]] if (cur["kind"] == "stock" and cur["key"] in px.columns and dt in px.index)
                      else (epx.at[dt, cur["key"]] if (cur["kind"] == "etf" and cur["key"] in epx.columns and dt in epx.index)
                            else np.nan))
                if pd.notna(pr):
                    capital = cur["shares"] * pr * (1 - cfg.cost)
                    trades.append(dict(buy=cur["buy_dt"], sell=dt, symbol=cur["name"], sector=cur["sector"],
                                       buy_px=cur["buy_px"], sell_px=pr,
                                       ret=pr / cur["buy_px"] - 1, reason="rebalance"))
                cur = None
            if target is not None and pd.notna(target[2]) and target[2] > 0:
                key, kind, pxf, sec, name = target
                capital *= 1 - cfg.cost
                cur = dict(key=key, kind=kind, shares=capital / pxf, buy_px=pxf,
                           buy_dt=dt, sector=sec, name=name)

        # ---------- 持有期（含牛市空仓补选、止损、止损补买）
        after_stop = False      # 止损后待命：只有这种空仓才逐日重判牛熊
        halted = False          # 15 号及以后止损：本月不再补选，空仓到下一调仓日
        for d in hold_days:
            bear_now = eng.bear(d)

            if cur is None:
                if after_stop:
                    # 止损后每个交易日继续判牛熊：熊市找板块 ETF（选不出就继续空仓），
                    # 牛市才回到个股。
                    if bear_now:
                        got_e = eng.pick_bear_etf(d)
                        if got_e:
                            sym_e, px_e = got_e
                            capital *= 1 - cfg.cost
                            cur = dict(key=sym_e, kind="etf", shares=capital / px_e, buy_px=px_e,
                                       buy_dt=d, sector=sym_e, name=sym_e)
                    else:
                        c2 = eng.stock_candidates(d)
                        got2 = eng.pick_stock(c2, d)
                        if got2:
                            sec2, q, qpx = got2
                            if pd.notna(qpx) and qpx > 0:
                                capital *= 1 - cfg.cost
                                cur = dict(key=q, kind="stock", shares=capital / qpx, buy_px=qpx,
                                           buy_dt=d, sector=sec2, name=eng.sym.get(q, ""))
                    if cur is not None:
                        after_stop = False
                elif not is_bear and not halted:
                    # 牛市空仓 -> 逐日补选（原逻辑，未改动）
                    c2 = eng.stock_candidates(d)
                    got2 = eng.pick_stock(c2, d)
                    if got2:
                        sec2, q, qpx = got2
                        if pd.notna(qpx) and qpx > 0:
                            capital *= 1 - cfg.cost
                            cur = dict(key=q, kind="stock", shares=capital / qpx, buy_px=qpx,
                                       buy_dt=d, sector=sec2, name=eng.sym.get(q, ""))

            if cur is None:
                nav_rows.append(dict(date=d, nav=capital, hold="cash"))
                continue

            pr = (px.at[d, cur["key"]] if (cur["kind"] == "stock" and cur["key"] in px.columns and d in px.index)
                  else (epx.at[d, cur["key"]] if (cur["kind"] == "etf" and cur["key"] in epx.columns and d in epx.index)
                        else np.nan))
            if pd.isna(pr):
                continue

            # 移动止盈：峰值浮盈够厚之后，跌破均线就走（比固定的 -10% 更贴住利润）
            if cur["kind"] == "stock":
                prof = pr / cur["buy_px"] - 1
                cur["peak"] = max(cur.get("peak", 0.0), prof)
                if cur["peak"] > TP_PROFIT:
                    snap_d = eng.snaps.get(d)
                    row_d = (snap_d[snap_d.permno == cur["key"]]
                             if snap_d is not None else None)
                    col = f"ma{TP_MA}"
                    ma_v = (float(row_d.iloc[0][col])
                            if row_d is not None and len(row_d)
                            and col in row_d.columns else np.nan)
                    if pd.notna(ma_v) and pr < ma_v:
                        capital = cur["shares"] * pr * (1 - cfg.cost)
                        trades.append(dict(buy=cur["buy_dt"], sell=d, symbol=cur["name"],
                                           sector=cur["sector"], buy_px=cur["buy_px"],
                                           sell_px=pr, ret=pr / cur["buy_px"] - 1,
                                           reason="ma_take_profit"))
                        nav_rows.append(dict(date=d, nav=capital, hold="cash"))
                        cur = None
                        # 卖出后不在这里补买：空仓状态会被下面的「牛市空仓逐日补选」接住，
                        # 而且它会等到换手率排序稳定后再买，比当天急着买更划算。
                        continue

            # 个股止损
            if cur["kind"] == "stock" and pr <= cur["buy_px"] * (1 - STOP_LOSS):
                capital = cur["shares"] * pr * (1 - cfg.cost)
                trades.append(dict(buy=cur["buy_dt"], sell=d, symbol=cur["name"], sector=cur["sector"],
                                   buy_px=cur["buy_px"], sell_px=pr,
                                   ret=pr / cur["buy_px"] - 1, reason="stop_loss"))
                nav_rows.append(dict(date=d, nav=capital, hold="cash"))
                lost = cur["key"]
                cur = None
                # 11 号前补买一次（不同票），同样先判牛熊再决定买什么
                if d.day < REFILL_DAY:
                    if bear_now:
                        got_e = eng.pick_bear_etf(d)
                        if got_e:
                            sym_e, px_e = got_e
                            capital *= 1 - cfg.cost
                            cur = dict(key=sym_e, kind="etf", shares=capital / px_e,
                                       buy_px=px_e, buy_dt=d, sector=sym_e, name=sym_e)
                    else:
                        # 必须用当天 d 的候选与报价：用 cands/dt 会把调仓日的收盘价
                        # 当成当天的买入价，Buy 记录的日期与价格对不上（差出好几天）。
                        c3 = eng.stock_candidates(d)
                        got3 = eng.pick_stock(c3, d, exclude=lost)
                        if got3:
                            sec3, q3, qpx3 = got3
                            if pd.notna(qpx3) and qpx3 > 0:
                                capital *= 1 - cfg.cost
                                cur = dict(key=q3, kind="stock", shares=capital / qpx3,
                                           buy_px=qpx3, buy_dt=d, sector=sec3,
                                           name=eng.sym.get(q3, ""))
                                continue
                    # 当天没买进 -> 进入「止损后待命」，后面每个交易日按牛熊重新决策
                    after_stop = cur is None
                else:
                    # 15 号及以后止损：本月不再补选，空仓到下一个调仓日
                    halted = True
                continue

            nav_rows.append(dict(date=d, nav=cur["shares"] * pr, hold=cur["name"]))

    nav = pd.DataFrame(nav_rows).drop_duplicates("date").sort_values("date").set_index("date")
    return nav, pd.DataFrame(trades), pd.DataFrame(cand_rows)


def perf(nav: pd.Series) -> dict:
    r = nav.pct_change().dropna()
    if len(nav) < 2:
        return {}
    yrs = (nav.index[-1] - nav.index[0]).days / 365.25
    total = nav.iloc[-1] / nav.iloc[0] - 1
    cagr = (1 + total) ** (1 / yrs) - 1 if yrs > 0 else np.nan
    vol = r.std() * np.sqrt(252)
    return dict(累计=total, 年化=cagr, 波动=vol, 夏普=cagr / vol if vol else np.nan,
                最大回撤=(nav / nav.cummax() - 1).min(), 天数=len(nav))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA),
                    help="数据目录：latest_data（默认，1.0 换手率口径）或 upload（0.48，与实盘一致）")
    ap.add_argument("--start", default=DEFAULT_START,
                    help=f"默认 {DEFAULT_START}；数据不足时自动退到数据首日")
    ap.add_argument("--end", default=None, help="默认取数据末日（跟随 upload 更新）")
    ap.add_argument("--cost", type=float, default=0.0005)
    ap.add_argument("--tag", default="baseline",
                    help="baseline = 正式基线（落 reports/baseline）；其它名字 = 参数试验，"
                         "按时间戳落 logs/<时间戳>_<tag>/")
    ap.add_argument("--dump-candidates", action="store_true")
    a = ap.parse_args()

    data_dir = Path(a.data_dir)

    nav, trades, cands = run(Cfg(a.start, a.end, a.cost, data_dir), a.dump_candidates)
    if not len(nav):
        print("no nav")
        return 1

    etf = pd.read_parquet(data_dir / "etf_daily.parquet")
    spy = etf[etf.etf_symbol == BENCH].set_index("date").close.reindex(nav.index).ffill().bfill()
    bench = spy / spy.iloc[0]

    out = run_dir(a.tag)
    out.mkdir(parents=True, exist_ok=True)
    nav["nav"].to_csv(out / "nav_daily.csv")
    nav["hold"].to_csv(out / "hold_daily.csv")
    bench.rename("spy").to_csv(out / "bench_spy.csv")
    if len(trades):
        trades.to_csv(out / "holds.csv", index=False)
    if len(cands):
        cands.to_csv(out / "candidates.csv", index=False)

    st = pd.DataFrame({"策略": perf(nav["nav"]), "SPY": perf(bench)})
    st.to_csv(out / "stats.csv")

    # 参数落盘：事后翻这个目录就知道这轮跑的是什么口径
    cash_ratio = float((nav["hold"] == "cash").mean())
    params = {
        "tag": a.tag,
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_dir": data_dir.name,
        "start": str(nav.index.min().date()),
        "end": str(nav.index.max().date()),
        "cost": a.cost,
        "strategy": {k: globals().get(k) for k in PARAM_KEYS},
        "summary": {
            "trades": int(len(trades)),
            "stops": int((trades.reason == "stop_loss").sum()) if len(trades) else 0,
            "win": round(float((trades.ret > 0).mean()), 4) if len(trades) else 0.0,
            "avg_ret": round(float(trades.ret.mean()), 6) if len(trades) else 0.0,
            "cash_ratio": round(cash_ratio, 4),
        },
    }
    (out / "params.json").write_text(
        json.dumps(params, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"=== 回测 benchmark  数据={data_dir.name}  "
          f"{nav.index.min().date()} ~ {nav.index.max().date()} ===")
    print(st.to_string(float_format=lambda x: f"{x:.4f}"))
    if len(trades):
        print(f"\n交易 {len(trades)} 笔 | 止损 {int((trades.reason == 'stop_loss').sum())} 次 | "
              f"胜率 {(trades.ret > 0).mean()*100:.1f}% | 平均单笔 {trades.ret.mean()*100:.2f}%")
    print(f"空仓天数占比 {cash_ratio*100:.1f}%")
    print(f"\n产出: {out}")

    # 出看板：baseline 写 reports/index.html，其它 run 写自己目录
    try:
        md = _dashboard_mod()
        md.write_run(out)
        print(f"看板: {md.dashboard_path(out)}")
    except Exception as exc:                                  # noqa: BLE001
        print(f"看板生成失败（不影响回测）：{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
