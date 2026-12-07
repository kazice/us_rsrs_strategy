"""调用 wind CLI 并解析返回，用于探索字段。"""
import json
import os
import subprocess
import sys
import tempfile

SKILL = os.path.expanduser(r"~\.agents\skills\wind-mcp-skill")


def call(server: str, tool: str, params: dict) -> dict:
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(params, f, ensure_ascii=False)
    try:
        r = subprocess.run(["node", "scripts/cli.mjs", "call", server, tool, f"@{path}"],
                           cwd=SKILL, capture_output=True, text=True, encoding="utf-8")
    finally:
        os.unlink(path)
    out = r.stdout.strip()
    try:
        return json.loads(out[out.index("{"):])
    except Exception:
        return {"_raw": out, "_err": r.stderr[-500:]}


if __name__ == "__main__":
    q = sys.argv[1]
    res = call("stock_data", "get_stock_fundamentals", {"question": q})
    print("isError:", res.get("isError"))
    for c in res.get("content", []):
        t = c.get("text", "")
        try:
            d = json.loads(t)
        except Exception:
            print(t[:800])
            continue
        block = (d.get("data") or {}).get("data") or d.get("data") or {}
        if isinstance(block, list) and block:
            block = block[0]
        cols = [x.get("name") for x in (block.get("columns") or [])]
        print(" | ".join(cols))
        for row in (block.get("rows") or []):
            print(" | ".join("" if v is None else str(v) for v in row))
