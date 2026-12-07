"""全量筛查：用 WIND 查 500+ 成分股的总市值与总股本，结果增量写入 CSV。

可重复运行：已完成的 symbol 会跳过。
"""
from __future__ import annotations

import csv
import json
import os
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from _wc import call                                    # noqa: E402

DAY = "2026-12-04"
OUT = Path("wind_screen.csv")
FIELDS = ["symbol", "windcode", "name", "mcap", "unit", "currency", "shares", "flag", "err"]


def load_done() -> dict[str, dict]:
    if not OUT.exists():
        return {}
    with OUT.open(encoding="utf-8", newline="") as f:
        return {r["symbol"]: r for r in csv.DictReader(f)}


def norm(t: str) -> str:
    return str(t).upper().replace(".", "-").strip()


def parse(res: dict) -> dict:
    for c in res.get("content", []):
        try:
            d = json.loads(c.get("text", ""))
        except Exception:
            continue
        b = (d.get("data") or {}).get("data")
        b = b[0] if isinstance(b, list) and b else b
        if not b:
            continue
        cols = {x["name"]: x.get("unit") for x in b.get("columns") or []}
        rows = b.get("rows") or []
        if not rows:
            return {"err": "empty_row"}
        row = rows[0]
        code, name, mcap, cur, shares = (list(row) + [None] * 5)[:5]
        unit = next((u for k, u in cols.items() if "总市值" in k), None)
        return {"windcode": str(code), "name": str(name), "mcap": mcap,
                "unit": unit, "currency": cur, "shares": shares}
    return {"err": "no_content"}


def main() -> int:
    bars = pd.read_parquet("upload/bars_daily.parquet", columns=["date", "symbol"])
    syms = sorted(bars[bars.date == bars.date.max()].symbol.unique())
    done = load_done()
    todo = [s for s in syms if s not in done]
    print(f"总计 {len(syms)}，已完成 {len(done)}，待查 {len(todo)}", flush=True)

    new_file = not OUT.exists()
    f = OUT.open("a", encoding="utf-8", newline="")
    w = csv.DictWriter(f, fieldnames=FIELDS)
    if new_file:
        w.writeheader()

    t0 = time.time()
    for i, s in enumerate(todo, 1):
        rec = {"symbol": s, "windcode": "", "name": "", "mcap": "", "unit": "",
               "currency": "", "shares": "", "flag": "", "err": ""}
        try:
            # 代码里带连字符的（BRK-B）按 WIND 习惯写成 BRK-B 会误映射，先试原名
            rec.update(parse(call("stock_data", "get_stock_fundamentals",
                                  {"question": f"查询{s}(美股) {DAY}的总市值和总股本"})))
            base = norm(s)
            got = norm(str(rec["windcode"]).split(".")[0])
            if rec.get("err"):
                rec["flag"] = "ERR"
            elif rec.get("currency") != "USD":
                rec["flag"] = "非美股"
            elif got != base:
                rec["flag"] = f"代码不符({rec['windcode']})"
            elif rec.get("mcap") is None:
                rec["flag"] = "无市值"
            else:
                rec["flag"] = "ok"
        except Exception as exc:                        # noqa: BLE001
            rec["err"] = f"{type(exc).__name__}: {exc}"
            rec["flag"] = "EXC"
        rec = {k: ("" if v is None else v) for k, v in rec.items()}
        w.writerow(rec)
        f.flush()
        if i % 20 == 0:
            el = time.time() - t0
            print(f"  {i}/{len(todo)}  {el:.0f}s  预计还需 {el / i * (len(todo) - i):.0f}s",
                  flush=True)
    f.close()
    print("完成", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
