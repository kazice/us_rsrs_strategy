"""实时看板：一行 4 格（ETF + 换手 TOP3 个股），K 线可缩放，鼠标悬停显示 OHLC。

启动：
    python live/realtime_board.py
    浏览器打开 http://127.0.0.1:8777（端口可用 RSRS_BOARD_PORT 覆盖）

数据口径
--------
历史 = upload/bars_daily.parquet + upload/etf_daily.parquet（后复权，到上一交易日）
实时 = hq.sinajs.cn（**未复权**，需乘 k 对齐到后复权）

会话校验（关键）
----------------
报价值只有在「美东交易日 > 历史最后一天」时才拼成新 bar。
否则会把上一交易日的收盘快照当成「今天」重复插一根，把 RSRS 算歪。
交易日一律用 ``quote.Quote.session_date``（已从北京时间转成美东日期）。

复权对齐
--------
k = 历史最后一日 close / 报价的昨收，实时 open/high/low/price 全部 × k。
这样图上和表里的价格序列都是用后复权表示，历史与实时连贯。
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import market_calendar as mcal  # noqa: E402
import quote  # noqa: E402

DATA = ROOT / "upload"
PORT = int(os.environ.get("RSRS_BOARD_PORT", "8777"))
ECHARTS_CDN = "https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js"

SECTOR_ETFS = ["XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU", "XLC"]
BENCH = "SPY"

RSRS_N, RSRS_M = 20, 40
TOPN_SECTOR, TOPN_STOCK = 3, 3
ADX_MIN = 10.0
MCAP_MIN = 500e8
TURN_CAP = 0.20
SECTOR_SLOPE60_MAX = 0.40
STOCK_BIAS60_MAX = 0.20
DOWN_RUN_WIN, DOWN_RUN_MAX = 20, 6

CST = dt.timezone(dt.timedelta(hours=8))
UTC = dt.timezone.utc

_cache: dict = {"bars": None, "etf": None, "mem": None, "ts": None}


def load_hist():
    now = dt.datetime.now(UTC)
    if _cache["bars"] is not None and (now - _cache["ts"]).total_seconds() < 1800:
        return _cache["bars"], _cache["etf"], _cache["mem"]
    bars = pd.read_parquet(DATA / "bars_daily.parquet").drop_duplicates(["date", "symbol"])
    etf = pd.read_parquet(DATA / "etf_daily.parquet").drop_duplicates(["date", "etf_symbol"])
    mem = pd.read_parquet(DATA / "members_daily.parquet")
    _cache.update(bars=bars, etf=etf, mem=mem, ts=now)
    return bars, etf, mem


# --------------------------------------------------------------------------- #
# 指标
# --------------------------------------------------------------------------- #
def rsrs_raw(high, low, n=RSRS_N) -> float:
    if len(high) < n:
        return float("nan")
    x, y = low[-n:], high[-n:]
    if not (np.all(np.isfinite(x)) and np.all(np.isfinite(y))) or np.std(x) < 1e-12:
        return float("nan")
    b, a = np.polyfit(x, y, 1)
    pred = a + b * x
    ss_res = float(np.sum((y - pred) ** 2))
    ss_tot = float(np.sum((y - np.mean(y)) ** 2))
    if ss_tot <= 0:
        return float("nan")
    r2 = 1.0 - ss_res / ss_tot
    if abs(b) > 10 or r2 < 0.5:
        return float("nan")
    return b * r2


def rsrs_z(high, low, m=RSRS_M):
    need = max(m, RSRS_N) + 1
    if len(high) < need:
        return float("nan"), float("nan")
    raws = np.array([rsrs_raw(high[:i], low[:i])
                     for i in range(len(high) - m, len(high) + 1)], float)
    if len(raws) < 3 or not np.isfinite(raws[-1]):
        return float("nan"), float("nan")
    hist = raws[:-1][np.isfinite(raws[:-1])]
    if len(hist) < max(10, m // 2):
        return float(raws[-1]), float("nan")
    sd = float(np.std(hist))
    if sd <= 1e-12:
        return float(raws[-1]), float("nan")
    return float(raws[-1]), float((raws[-1] - np.mean(hist)) / sd)


def adx14(high, low, close, n=14):
    m = len(close)
    if m < n * 2 + 1:
        return float("nan")
    tr = np.zeros(m); pdm = np.zeros(m); ndm = np.zeros(m)
    for i in range(1, m):
        h, l, pc = high[i], low[i], close[i - 1]
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = high[i] - high[i - 1], low[i - 1] - low[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        ndm[i] = dn if (dn > up and dn > 0) else 0.0

    def w(a):
        o = np.full(m, np.nan); s = float(np.mean(a[1:n + 1])); o[n] = s
        for i in range(n + 1, m):
            s = s - s / n + a[i]; o[i] = s
        return o

    atr = w(tr)
    pdi = 100 * w(pdm) / np.where(atr == 0, np.nan, atr)
    ndi = 100 * w(ndm) / np.where(atr == 0, np.nan, atr)
    dx = 100 * np.abs(pdi - ndi) / np.where((pdi + ndi) == 0, np.nan, pdi + ndi)
    v = np.isfinite(dx)
    if v.sum() < n:
        return float("nan")
    s = float(np.mean(dx[v][:n]))
    for x in dx[v][n:]:
        s = (s * (n - 1) + x) / n
    return s


def has_down_run(close, win=DOWN_RUN_WIN, k=DOWN_RUN_MAX) -> int:
    m = len(close)
    if m < win + k:
        return 0
    p = m - 1
    for q in range(p - win + k, p + 1):
        if q - k + 1 < 0:
            continue
        if all(close[t] < close[t - 1] for t in range(q - k + 1, q + 1)):
            return 1
    return 0


def slope_pct(arr, n) -> float:
    s = np.asarray(arr, float)
    s = s[np.isfinite(s)]
    if len(s) < n:
        return float("nan")
    y = s[-n:]
    x = np.arange(n, dtype=float)
    xm = x - x.mean()
    b = float(np.sum(xm * (y - y.mean())) / np.sum(xm ** 2))
    return b / float(np.mean(y)) * 100.0


def ma_hist(g: pd.DataFrame, n: int) -> np.ndarray:
    """取历史均线序列：**优先用表里的 maN 列**，缺列才现算。

    用表里的值是为了和 update/回测对齐：ETF 的 ma200 在表里是按更长预热算的，
    拿 231 天现算会差 0.6 以上，而趋势闸和牛熊判断用的都是表里那个数。
    """
    col = f"ma{n}"
    if col in g.columns:
        return g[col].to_numpy(float)
    return pd.Series(g.close.to_numpy(float)).rolling(n).mean().to_numpy()


def ma_push_live(v: np.ndarray, closes: np.ndarray, n: int,
                 live_close: float | None) -> np.ndarray:
    """拼了实时 bar 时，追加一个用「完整序列 + 今日价」重算的均线点。

    表里没有今天，只能重算；其余历史点仍用表里的值，保证对齐。
    """
    if live_close is None:
        return v
    full = np.append(np.asarray(closes, float), float(live_close))
    return np.append(v, float(pd.Series(full).rolling(n).mean().iloc[-1]))


def slice_scale(v: np.ndarray, length: int, scale: float = 1.0):
    """裁到与 kdata 等长、乘显示缩放、NaN 转 None（前端断线不连）。"""
    v = np.asarray(v, float)
    v = v[-length:] if len(v) >= length else np.concatenate(
        [np.full(length - len(v), np.nan), v])
    return [None if not np.isfinite(x) else round(float(x) * scale, 3) for x in v]


def to_kdata(dates, o, h, l, c, n=260, scale: float = 1.0):
    rows = []
    for i in range(max(0, len(dates) - n), len(dates)):
        d = dates[i]
        ds = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)[:10]
        rows.append([ds, round(float(o[i]) * scale, 3), round(float(c[i]) * scale, 3),
                     round(float(l[i]) * scale, 3), round(float(h[i]) * scale, 3)])
    return rows


# --------------------------------------------------------------------------- #
def build_board(view_day: str | None = None) -> str:
    bars, etf, mem = load_hist()
    now = dt.datetime.now(UTC)

    # 历史回放：只用截止所选交易日的已入库数据，不拉实时报价、不拼当日 bar。
    replay_day = None
    if view_day:
        try:
            ts = pd.Timestamp(view_day).date()
            if ts in set(pd.to_datetime(bars.date.unique()).date):
                replay_day = ts
        except Exception:                                    # noqa: BLE001
            replay_day = None

    all_days = [d.strftime("%Y-%m-%d")
                for d in sorted(pd.to_datetime(bars.date.unique()), reverse=True)]

    if replay_day is not None:
        bars = bars[bars.date <= pd.Timestamp(replay_day)].copy()
        etf = etf[etf.date <= pd.Timestamp(replay_day)].copy()
        mem = mem[mem.date <= pd.Timestamp(replay_day)].copy()
        hist_last = replay_day
        bt_day = replay_day.strftime("%Y-%m-%d")
        quotes: dict = {}
        live_day = None
        now_et = now.astimezone(quote.ET)
        session_open = False
        live_ok = False
        status = f"历史回放 {bt_day}（只读已入库数据）"
    else:
        hist_last = pd.Timestamp(etf.date.max()).date()
        bt_day = hist_last.strftime("%Y-%m-%d")
        quotes = quote.fetch_full(SECTOR_ETFS + [BENCH], timeout=20)

        # 会话校验：报价必须比历史数据新，**并且该交易日已经开盘**，才拼成新 bar。
        #
        # 只看 session_day 是不够的：新浪的 ts 是它自己的服务器时间（北京时间），
        # 不是这笔报价的成交时间。北京 12-02 20:13（美东 12-02 07:13）还没开盘，
        # 报价仍是 12-01 的收盘快照，但 ts 已经是 12-02 —— 直接拼就会凭空多出一根
        # 「12-02」的假 K 线，而且是把昨天的收盘价当成今天的开盘价。
        sample = quotes.get(BENCH) or (next(iter(quotes.values())) if quotes else None)
        live_day = sample.session_day if sample else None
        now_et = now.astimezone(quote.ET)
        session_open = bool(
            live_day
            and mcal.is_trading_day(live_day)          # 周末/节假日不拼
            and now_et.date() == live_day
            and now_et.time() >= dt.time(9, 30)        # 开盘前不拼
        )
        live_ok = bool(live_day and live_day > hist_last and session_open)
        if live_ok:
            status = f"实时合成 {live_day} bar"
        elif live_day and live_day > hist_last:
            status = (f"未开盘（美东 {now_et:%m-%d %H:%M}），{live_day} 还没有成交，"
                      f"仅显示历史到 {bt_day}")
        elif live_day:
            status = f"报价属 {live_day}（已入库），走势仅显示历史"
        else:
            status = "报价不可用，仅显示历史"

    sector_rows = []
    for sec in SECTOR_ETFS:
        h = etf[etf.etf_symbol == sec].sort_values("date")
        if not len(h):
            continue
        hi = h.high.to_numpy(float); lo = h.low.to_numpy(float)
        cl = h.close.to_numpy(float); op = h.open.to_numpy(float)
        q = quotes.get(sec)

        raw = z = float("nan")
        dates = list(h.date)
        oo, hh, ll, cc = op, hi, lo, cl
        k = 1.0
        used_live = False

        if q is not None and q.prev > 0:
            k = float(cl[-1]) / q.prev
            if live_ok:
                bo, bh, bl, bc = q.open * k, q.high * k, q.low * k, q.price * k
                raw, z = rsrs_z(np.append(hi, bh), np.append(lo, bl))
                if np.isfinite(z):
                    dates = dates + [pd.Timestamp(live_day)]
                    oo = np.append(op, bo); hh = np.append(hi, bh)
                    ll = np.append(lo, bl); cc = np.append(cl, bc)
                    used_live = True
            else:
                # 不拼 bar，但要显示实时涨跌（用未复权的 pct）
                raw, z = rsrs_z(hi, lo)
        else:
            raw, z = rsrs_z(hi, lo)

        pct = q.pct if (q is not None and live_ok) else float("nan")
        if q is not None and not live_ok:
            pct = q.pct          # 盘后快照也显示，但标注来源
        if replay_day is not None and len(cl) >= 2:
            pct = float(cl[-1] / cl[-2] - 1)   # 历史回放：当日涨跌按已入库收盘算

        # 显示缩放：把后复权价换回真实价。
        # 拼了新 bar 时历史止于「昨日」，基准是昨收；未拼时历史最后一天就是「今日」，基准是现价。
        if q is None or q.price <= 0:
            sc = 1.0
        elif used_live:
            sc = q.prev / float(cl[-1])
        else:
            sc = q.price / float(cl[-1])
        kd = to_kdata(dates, oo, hh, ll, cc, scale=sc)
        live_close = (q.price * k) if used_live else None
        mas = {}
        for n in (20, 60, 200):
            v = ma_push_live(ma_hist(h, n), cl, n, live_close)
            mas[f"ma{n}"] = slice_scale(v, len(kd), sc)

        sector_rows.append(dict(
            sym=sec, z=z, raw=raw, live=used_live, k=k,
            price=q.price if q else float(cl[-1]) * sc,
            pct=pct,
            kdata=kd,
            mas=mas,
        ))

    sector_rows = [r for r in sector_rows if np.isfinite(r["z"])]
    sector_rows.sort(key=lambda r: -r["z"])
    top = sector_rows[:TOPN_SECTOR]

    # 候选池：按实时排名取前 3 板块，各自上一交易日的换手率 TOP3
    mem_last = mem[mem.date == mem.date.max()]
    bars_last = bars[bars.date == bars.date.max()]
    cand: dict[str, list[str]] = {}
    for r in top:
        sec = r["sym"]
        sec_syms = set(mem_last[mem_last.sector_etf == sec].symbol)
        pool = bars_last[(bars_last.symbol.isin(sec_syms))
                         & (bars_last.mcap > MCAP_MIN)
                         & bars_last.turn20.notna() & bars_last.turn_score.notna()]
        pool = pool[pool.turn20 <= TURN_CAP]
        cand[sec] = pool.nlargest(TOPN_STOCK, "turn_score").symbol.tolist()

    stock_syms = [s for v in cand.values() for s in v]
    sq = quote.fetch_full(stock_syms, timeout=20) if stock_syms else {}

    by_sector: dict[str, list[dict]] = {}
    for r in top:
        sec = r["sym"]
        sec_cl = list(etf[etf.etf_symbol == sec].sort_values("date").close.to_numpy(float))
        eq = quotes.get(sec)
        if eq is not None and r["live"]:
            sec_cl.append(eq.price * r["k"])
        sec_slope60 = slope_pct(sec_cl, 60)

        rows = []
        for sym in cand.get(sec, []):
            h = bars[bars.symbol == sym].sort_values("date")
            if not len(h):
                continue
            cl = h.close.to_numpy(float); hi = h.high.to_numpy(float)
            lo = h.low.to_numpy(float); op = h.open.to_numpy(float)
            q = sq.get(sym)

            dates = list(h.date)
            oo, hh2, ll2, cc = op, hi, lo, cl
            cur = float(cl[-1])
            pct = float("nan")
            live = False
            kk = 1.0

            if q is not None and q.prev > 0:
                kk = float(cl[-1]) / q.prev
                if live_ok:
                    dates = dates + [pd.Timestamp(live_day)]
                    oo = np.append(op, q.open * kk)
                    hh2 = np.append(hi, q.high * kk)
                    ll2 = np.append(lo, q.low * kk)
                    cc = np.append(cl, q.price * kk)
                    cur = q.price * kk
                    live = True
                pct = q.pct
            if replay_day is not None and len(cl) >= 2:
                pct = float(cl[-1] / cl[-2] - 1)

            cl2 = cc
            # 均线一律走 ma_hist（优先表里的 maN 列），只有今日这一点重算，
            # 保证图上画的和趋势闸判断的都是 update/回测用的同一个数。
            live_close = (q.price * kk) if live else None
            ma20v = ma_push_live(ma_hist(h, 20), cl, 20, live_close)
            ma50v = ma_push_live(ma_hist(h, 50), cl, 50, live_close)
            ma60v = ma_push_live(ma_hist(h, 60), cl, 60, live_close)
            ma200v = ma_push_live(ma_hist(h, 200), cl, 200, live_close)

            ma20 = float(ma20v[-1])
            ma50 = float(ma50v[-1])
            ma60 = float(ma60v[-1])
            ma200 = float(ma200v[-1])

            s = pd.Series(ma20v)
            sl20_10 = float((s.iloc[-1] - s.iloc[-11]) / 10.0) if len(s) >= 11 else float("nan")
            s60 = pd.Series(ma60v)
            sl60_5 = float((s60.iloc[-1] - s60.iloc[-6]) / 5.0) if len(s60) >= 6 else float("nan")
            adx = adx14(hh2, ll2, cl2)
            ds = has_down_run(cl2)
            bias = cur / ma60 - 1 if ma60 > 0 else float("nan")

            fails = []
            if not (ma20 > ma60):
                fails.append("MA20 ≤ MA60")
            if not (sl20_10 > 0):
                fails.append("MA20 斜率 ≤ 0")
            if not (sl60_5 > 0):
                fails.append("MA60 斜率 ≤ 0")
            if not (cur > ma50):
                fails.append("收盘 ≤ MA50")
            if not (np.isfinite(ma200) and ma50 > ma200):
                fails.append("MA50 ≤ MA200")
            if not (adx > ADX_MIN):
                fails.append(f"ADX {adx:.1f} ≤ 10")
            if ds != 0:
                fails.append("近 20 日有 6 连跌")
            if np.isfinite(sec_slope60) and sec_slope60 > SECTOR_SLOPE60_MAX and bias > STOCK_BIAS60_MAX:
                fails.append(f"板块加速 + 乖离 {bias*100:.1f}%")

            # 显示缩放，口径同 ETF：拼了新 bar 用昨收，否则用现价
            if q is None or q.price <= 0:
                sc2 = 1.0
            elif live:
                sc2 = q.prev / float(cl[-1])
            else:
                sc2 = q.price / float(cl[-1])
            kd = to_kdata(dates, oo, hh2, ll2, cc, scale=sc2)

            rows.append(dict(
                sym=sym, close=cur * sc2, pct=pct, live=live,
                adx=adx, bias=bias,
                mcap=float(h.mcap.iloc[-1]) if "mcap" in h else float("nan"),
                turn20=float(h.turn20.iloc[-1]) if "turn20" in h else float("nan"),
                ok=len(fails) == 0, fails=fails,
                kdata=kd,
                mas={"ma20": slice_scale(ma20v, len(kd), sc2),
                     "ma60": slice_scale(ma60v, len(kd), sc2),
                     "ma200": slice_scale(ma200v, len(kd), sc2)},
            ))
        by_sector[sec] = rows

    return render(top, by_sector, bt_day, live_day, status, now,
                  all_days=all_days, replay_day=replay_day)


def render(top, by_sector, bt_day, live_day, status, now,
           all_days: list[str] | None = None, replay_day=None):
    cst = now.astimezone(CST)
    cells, charts = [], []

    for rank, r in enumerate(top, 1):
        sec = r["sym"]
        cls = "up" if (r["pct"] or 0) >= 0 else "dn"
        pct_s = f'{r["pct"]:+.2f}%' if r["pct"] == r["pct"] else "—"
        cid = f"c_{sec}"
        charts.append(json.dumps({"sym": sec, "data": r["kdata"], "mas": r["mas"]},
                                 ensure_ascii=False))
        cells.append(
            f'<div class="cell etf"><div class="ttl">'
            f'<span class="rk">#{rank}</span><b>{sec}</b>'
            f'<span class="z">z {r["z"]:+.2f}</span>'
            f'<span class="{cls}">{r["price"]:.2f} {pct_s}</span>'
            f'</div><div class="ch" id="{cid}"></div></div>')

        rows = by_sector.get(sec, [])
        for s in rows:
            cls2 = "up" if (s["pct"] or 0) >= 0 else "dn"
            pct2 = f'{s["pct"]:+.2f}%' if s["pct"] == s["pct"] else "—"
            box = "ok" if s["ok"] else "no"
            cid2 = f"c_{sec}_{s['sym']}"
            charts.append(json.dumps({"sym": s["sym"], "data": s["kdata"], "mas": s["mas"]},
                                     ensure_ascii=False))
            reason = (f'<div class="rs">{html.escape(" · ".join(s["fails"]))}</div>'
                      if s["fails"] else "")
            cells.append(
                f'<div class="cell {box}"><div class="ttl">'
                f'<b>{s["sym"]}</b>'
                f'<span class="z">ADX {s["adx"]:.0f}</span>'
                f'<span class="{cls2}">{s["close"]:.2f} {pct2}</span>'
                f'</div><div class="ch" id="{cid2}"></div>'
                f'<div class="sub">turn20 {s["turn20"]*100:.2f}% · '
                f'乖离 {s["bias"]*100:+.1f}% · {s["mcap"]/1e8:.0f}亿</div>'
                f'{reason}</div>')

        for _ in range(4 - 1 - len(rows)):
            cells.append('<div class="cell empty"></div>')

    charts_js = ",\n".join(charts)

    all_days = all_days or []
    cur = replay_day.strftime("%Y-%m-%d") if replay_day else ""
    sel = ['<option value="">实时</option>']
    sel.extend(f'<option value="{d}"{" selected" if d == cur else ""}>{d}</option>'
               for d in all_days)
    day_picker = ('<select id="daySel" onchange="if(this.value)location.href=\'?date=\'+this.value;'
                  'else location.href=\'/\'">' + "".join(sel) + '</select>')

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>实时看板</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;padding:12px;background:#0d1117;color:#c9d1d9;
font-family:-apple-system,"Microsoft YaHei",sans-serif;font-size:12px}}
.bar{{display:flex;align-items:center;gap:12px;margin-bottom:10px;flex-wrap:wrap}}
.bar h1{{font-size:15px;margin:0;font-weight:600;color:#e6edf3}}
.bar .m{{color:#6e7681;font-size:12px}}
.lg{{display:inline-flex;align-items:center;gap:4px;font-size:11px;color:#8b949e}}
.lg i{{display:inline-block;width:11px;height:2px;margin-left:6px}}
.st{{font-size:11px;padding:2px 8px;border-radius:4px;background:#21262d;color:#8b949e}}
.st.live{{background:#1f6feb22;color:#58a6ff;border:1px solid #1f6feb55}}
button{{background:#238636;color:#fff;border:0;border-radius:6px;
padding:6px 16px;font-size:13px;cursor:pointer;font-weight:600}}
button:hover{{background:#2ea043}}
select{{background:#21262d;color:#c9d1d9;border:1px solid #30363d;border-radius:6px;
padding:5px 8px;font-size:12px;max-width:170px}}
.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}}
.cell{{background:#161b22;border:1px solid #21262d;border-radius:7px;padding:6px 8px;
display:flex;flex-direction:column;min-height:212px}}
.cell.etf{{border:1.5px solid #1f6feb}}
.cell.ok{{border:1.5px solid #238636}}
.cell.no{{border:1.5px solid #6e2532}}
.cell.empty{{background:transparent;border:0}}
.ttl{{display:flex;align-items:center;gap:6px;margin-bottom:3px;flex-wrap:wrap}}
.ttl b{{font-size:13px;color:#e6edf3}}
.rk{{background:#1f6feb;color:#fff;border-radius:3px;padding:0 5px;font-size:11px;font-weight:700}}
.z{{background:#21262d;color:#8b949e;border-radius:3px;padding:0 5px;font-size:10px}}
.up{{color:#3fb950;font-weight:600}} .dn{{color:#f85149;font-weight:600}}
.ch{{height:152px;width:100%}}
.sub{{color:#6e7681;font-size:10px;margin-top:2px}}
.rs{{color:#f85149;font-size:10px;margin-top:2px;line-height:1.4}}
</style></head><body>
<div class="bar">
  <h1>实时看板</h1>
  <button onclick="location.reload()">刷新</button>
  {day_picker}
  <span class="st {'live' if live_day else ''}">{html.escape(status)}</span>
  <span class="lg"><i style="background:#f0883e"></i>MA20
    <i style="background:#a371f7"></i>MA60
    <i style="background:#8b949e"></i>MA200</span>
  <span class="m">{cst:%Y-%m-%d %H:%M:%S} 北京　·　历史数据 {bt_day}　·　后复权
  ·　滚轮缩放 / 拖动平移 / 悬停看 OHLC</span>
</div>
<div class="grid">{''.join(cells)}</div>

<script src="{ECHARTS_CDN}"></script>
<script>
var CH = [{charts_js}];
var charts = [];

function fmtVol(v) {{
  if (v >= 1e9) return (v/1e9).toFixed(2) + 'B';
  if (v >= 1e6) return (v/1e6).toFixed(2) + 'M';
  if (v >= 1e3) return (v/1e3).toFixed(1) + 'K';
  return v.toFixed(0);
}}

var MA_STYLE = [
  {{key: 'ma20',  name: 'MA20',  color: '#f0883e'}},
  {{key: 'ma60',  name: 'MA60',  color: '#a371f7'}},
  {{key: 'ma200', name: 'MA200', color: '#8b949e'}}
];

function makeChart(el, item) {{
  var rows = item.data;
  var mas = item.mas || {{}};
  var dates = rows.map(function(d) {{ return d[0]; }});
  var kd = rows.map(function(d) {{ return [d[1], d[2], d[3], d[4]]; }});

  var lines = MA_STYLE.map(function (m) {{
    return {{
      name: m.name,
      type: 'line',
      data: mas[m.key] || [],
      symbol: 'none',
      smooth: false,
      connectNulls: false,
      lineStyle: {{width: 1, color: m.color}},
      itemStyle: {{color: m.color}},
      z: 3
    }};
  }});

  var ch = echarts.init(el, null, {{renderer: 'canvas'}});
  ch.setOption({{
    animation: false,
    backgroundColor: 'transparent',
    grid: {{left: 3, right: 3, top: 8, bottom: 20}},
    tooltip: {{
      trigger: 'axis',
      axisPointer: {{ type: 'cross', crossStyle: {{color: '#484f58'}},
                      lineStyle: {{color: '#484f58', type: 'dashed'}} }},
      backgroundColor: 'rgba(22,27,34,0.96)',
      borderColor: '#30363d',
      padding: [6, 9],
      textStyle: {{color: '#c9d1d9', fontSize: 11}},
      formatter: function (ps) {{
        if (!ps || !ps.length) return '';
        var p = ps[0];
        for (var i = 0; i < ps.length; i++) {{
          if (ps[i].seriesType === 'candlestick') {{ p = ps[i]; break; }}
        }}
        var v = kd[p.dataIndex];
        if (!v) return '';
        var o = v[0], c = v[1], l = v[2], h = v[3];
        var pct = o > 0 ? (c / o - 1) * 100 : 0;
        var color = c >= o ? '#3fb950' : '#f85149';
        var amp = l > 0 ? (h / l - 1) * 100 : 0;

        var maHtml = '';
        MA_STYLE.forEach(function (m) {{
          var arr = mas[m.key] || [];
          var val = arr[p.dataIndex];
          if (val !== null && val !== undefined) {{
            maHtml += '<br/><span style="color:' + m.color + '">' + m.name
                    + '</span> ' + val.toFixed(2);
          }}
        }});

        return '<b style="color:#e6edf3">' + p.name + '</b><br/>'
             + '开&nbsp;&nbsp;' + o.toFixed(2) + '<br/>'
             + '高&nbsp;&nbsp;' + h.toFixed(2) + '<br/>'
             + '低&nbsp;&nbsp;' + l.toFixed(2) + '<br/>'
             + '收&nbsp;&nbsp;' + '<b style="color:' + color + '">' + c.toFixed(2) + '</b><br/>'
             + '涨跌&nbsp;<b style="color:' + color + '">' + (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%</b><br/>'
             + '<span style="color:#6e7681">振幅 ' + amp.toFixed(2) + '%</span>'
             + maHtml;
      }}
    }},
    xAxis: {{
      type: 'category', data: dates, show: false, boundaryGap: true,
      axisLine: {{lineStyle: {{color: '#21262d'}}}}
    }},
    yAxis: {{ scale: true, show: false }},
    dataZoom: [
      {{ type: 'inside', start: 54, end: 100 }},
      {{ type: 'slider', start: 54, end: 100, height: 9, bottom: 0,
         borderColor: '#21262d', backgroundColor: '#0d1117',
         fillerColor: 'rgba(31,111,235,0.18)',
         handleStyle: {{color: '#30363d'}},
         dataBackground: {{lineStyle: {{color: '#30363d'}}, areaStyle: {{color: '#161b22'}}}},
         textStyle: {{color: '#6e7681', fontSize: 9}} }}
    ],
    series: [{{
      name: item.sym,
      type: 'candlestick',
      data: kd,
      itemStyle: {{ color: '#3fb950', color0: '#f85149',
                   borderColor: '#3fb950', borderColor0: '#f85149' }},
      barMaxWidth: 9,
      z: 2
    }}].concat(lines)
  }});
  return ch;
}}

var els = document.querySelectorAll('.ch');
CH.forEach(function (item, i) {{
  if (els[i]) charts.push(makeChart(els[i], item));
}});
window.addEventListener('resize', function () {{
  charts.forEach(function (c) {{ c.resize(); }});
}});
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            q = parse_qs(urlparse(self.path).query)
            day = q.get("date", [None])[0]
            self._send(200, build_board(day).encode("utf-8"))
        except Exception:
            self._send(500, f"<pre>{html.escape(traceback.format_exc())}</pre>".encode("utf-8"))

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main():
    url = f"http://127.0.0.1:{PORT}"
    print(f"看板：{url}")
    print("浏览器会自动打开；Ctrl+C 退出")

    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
