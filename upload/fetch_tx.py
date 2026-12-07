"""拉腾讯美股快照里的总市值/总股本/成交额（免费），落盘 upload/tx_screen.csv。

腾讯字段（`~` 分隔）
    [3] 现价  [4] 昨收  [6] 成交量
    [44] 流通市值(亿)  [45] 总市值(亿)
    [62] 总股本(股)    [63] 流通股本(股)
"""
from __future__ import annotations

import csv
import re
import time
import urllib.request
from pathlib import Path

import pandas as pd

OUT = Path("upload/tx_screen.csv")
CHUNK = 40
FIELDS = ["symbol", "code", "name", "price", "prev", "mcap_yi", "float_mcap_yi",
          "shares", "float_shares", "err"]


def tx_code(sym: str) -> str:
    return "us" + sym.upper().replace("-", ".")


def fetch(batch: list[str]) -> dict[str, list[str]]:
    q = ",".join(tx_code(s) for s in batch)
    url = "https://qt.gtimg.cn/q=" + q
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com"})
    raw = urllib.request.urlopen(req, timeout=20).read().decode("gbk", "ignore")
    out = {}
    for line in raw.splitlines():
        m = re.match(r'v_(us[A-Za-z0-9_.]+)="(.*?)";?\s*$', line.strip())
        if not m:
            continue
        out[m.group(1)] = m.group(2).split("~")
    return out


def main() -> int:
    bars = pd.read_parquet("upload/bars_daily.parquet", columns=["date", "symbol"])
    syms = sorted(bars[bars.date == bars.date.max()].symbol.unique())
    print(f"待取 {len(syms)} 只")

    rows, got = [], 0
    for i in range(0, len(syms), CHUNK):
        batch = syms[i:i + CHUNK]
        try:
            data = fetch(batch)
        except Exception as exc:                              # noqa: BLE001
            print(f"  批次 {i//CHUNK+1} 失败：{type(exc).__name__}")
            data = {}
        for s in batch:
            p = data.get(tx_code(s).replace(".", ".", 1))
            if not p:
                p = next((v for k, v in data.items()
                          if k.upper().replace(".", "-") == tx_code(s).upper().replace(".", "-")), None)
            if not p or len(p) < 64:
                rows.append({"symbol": s, "err": "未返回"})
                continue
            rows.append({
                "symbol": s, "code": p[2], "name": p[1],
                "price": p[3], "prev": p[4],
                "mcap_yi": p[45], "float_mcap_yi": p[44],
                "shares": p[62], "float_shares": p[63], "err": "",
            })
            got += 1
        print(f"  {min(i+CHUNK, len(syms))}/{len(syms)}  成功 {got}")
        time.sleep(0.5)

    with OUT.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    print(f"\n已写 {OUT}：{got}/{len(syms)} 有数据")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
