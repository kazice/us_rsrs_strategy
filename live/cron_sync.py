"""闭环定时：每次运行后把 Cloudflare Worker 的 Cron 改成「下一次该触发的时刻」，并每天自检。

为什么
------
cron 表达式是静态的，而收盘时间随夏令时/早收日/休市变化。所以不再写死时刻，而是：
  1. 每次 paper_trade 跑完，``sync`` 用 calendar 算出下一次「信号触发」和「收盘后数据更新」的
     UTC 时刻，写成一次性日期 cron（如 ``30 20 20 11 *``）推给 Cloudflare；
  2. Cloudflare 到点调 workflow_dispatch，workflow 跑完又 ``sync`` 一次，形成闭环；
  3. 闭环最怕断链，所以 Cloudflare 上永久保留一条每日自检 cron（CHECK_CRON），
     触发 cron_check.yml 跑 ``check``：核对 Cron 是否正确、过去 26 小时该触发的是否真触发了，
     不对就自动重设并推送 pushplus。

KV 里除 next_trigger 外还存一份「定时配置指纹」。改时刻/改 cron 会让指纹变化，
自检据此判定「配置刚改过」，那一轮只按新配置重写、不判历史漏触发——否则会拿新配置
去核对按旧配置排出来的时刻，报出并不存在的缺失。

环境变量：CF_API_TOKEN、CF_ACCOUNT_ID（Workers Scripts: Edit）；check 另需 GH_TOKEN、
GITHUB_REPOSITORY；告警用 PUSHPLUS_TOKEN。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

import importlib.util
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _load_local(mod_name: str, path: Path):
    """按文件加载同目录模块（不能前插 sys.path，会遮蔽标准库）。"""
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


calendar = _load_local("market_calendar", _HERE / "market_calendar.py")
notify = _load_local("live_notify", _HERE / "notify.py")

WORKER = "paper-trade-trigger"
WORKFLOW = "paper_trade.yml"
CHECK_CRON = "15 12 * * *"          # 每日自检（UTC），Worker 里按此值路由到 cron_check.yml

# 唤醒器：Cloudflare 只支持周期性 cron（无「年」字段，写具体日期等于每年一次），
# 且免费版全局只有 5 个 cron 名额。因此 cron 只负责「叫醒」，
# 精确的 signal/data 时刻改由 KV 里的 next_trigger 承载，Worker 用 scheduledTime 比对。
#
# 星期字段一律不写：Cloudflare 的星期是 1=周日，写 1-5 会变成「周日到周四」；
# 写 mon-fri 又要赌它认不认名字，还不确定回读时会不会被规范化成别的形式
# （一旦规范化，apply_crons 的字符串比对永远不相等，自检天天报「已重设」）。
# 干脆放开到每天：15:00~23:55Z 每 5 分钟叫一次，周末的唤醒 Worker 自己会 skip，
# 代价是两天多几十次空转，换来的是「不会因为写错星期而整体偏移一天」。
WAKE_CRON = "*/5 0-2,15-23 * * *"
FIXED_CRONS = [CHECK_CRON, WAKE_CRON]
KV_KEY = "next_trigger"
# 数据更新的落点：**收盘日次日 02:00Z（北京 10:00）**。
#
# 为什么不沿用「收盘后 30 分钟」：新浪的美股日线不是收盘就出。
# 实测 11-30 收盘（21:00Z）后 41 分钟拉到的还是 11-27，到次日 14:44 才有 11-30。
#
# 为什么不放在 00:00Z（北京 08:00）：12-02 那次实测，08:00（收盘后 3 小时）只拿到
# 453/503 只个股、4/12 个 ETF（缺 SPY、XLK 等 8 个），牛熊基准和板块排序都算不出来。
# 同一套代码在收盘后 6.7 小时（北京 11:44）重跑，拿到 503/503 和 12/12。
# 所以把时刻推到 02:00Z（北京 10:00，常规日距收盘 5 小时、早收日 8 小时）。
DATA_AT_UTC_HOUR = 2
MIGRATED_AT = dt.datetime(2026, 11, 18, 5, 0, tzinfo=dt.timezone.utc)  # 新机制上线，此前不查
# dispatch token 过期修复点：此前 Worker 的 GitHub PAT 失效，导致 12-16 20:30Z signal
# 与 12-17 02:00Z data 没有 dispatch。token 已在 12-17 15:20Z 更新并验证，
# 这些历史缺口无法事后补回，自检不再追溯；此后的触发仍严格检查。
RECOVERY_AT = dt.datetime(2026, 12, 17, 15, 25, tzinfo=dt.timezone.utc)
UTC = dt.timezone.utc
CF = "https://api.cloudflare.com/client/v4"


# --------------------------------------------------------------------------- #
# 触发时刻
# --------------------------------------------------------------------------- #
def cron_at(t: dt.datetime) -> str:
    t = t.astimezone(UTC)
    return f"{t.minute} {t.hour} {t.day} {t.month} *"


def day_triggers(d: dt.date) -> list[tuple[str, dt.datetime]]:
    """某个 ET 日期的触发点：**每个交易日**都在收盘前 30 分钟叫醒一次 signal，data 收盘后跑。

    为什么 signal 不再只挂在推送日：回测的 ``--bull-refill`` 会在「调仓日空仓」后逐日重挑，
    实盘只能在每个交易日都算一次才知道今天有没有补选信号。非推送日由 ``live_signal``
    自己判断（无持仓、无补选窗口就直接 exit 0），多出来的运行只是空跑。
    """
    if not calendar.is_trading_day(d):
        return []
    occ = calendar.occasion_for(d)
    out: list[tuple[str, dt.datetime]] = []
    if occ.trigger_utc is not None:
        out.append(("signal", occ.trigger_utc))
    if occ.close_et is not None:
        # data 放在「收盘日次日 00:00Z」（北京 08:00），等新浪把当日日线刷出来
        close = dt.datetime.combine(d, occ.close_et, tzinfo=calendar.ET).astimezone(UTC)
        nxt = close + dt.timedelta(days=1)
        data_at = nxt.replace(hour=DATA_AT_UTC_HOUR, minute=0, second=0, microsecond=0)
        out.append(("data", data_at))
    return out


def next_triggers(now: dt.datetime) -> dict[str, dt.datetime]:
    """now 之后（至少 1 分钟）最近的一次 signal 和一次 data 触发时刻。"""
    floor = now + dt.timedelta(minutes=1)
    found: dict[str, dt.datetime] = {}
    d = now.astimezone(calendar.ET).date() - dt.timedelta(days=1)
    for _ in range(21):
        for kind, t in day_triggers(d):
            if t >= floor and kind not in found:
                found[kind] = t
        if len(found) == 2:
            return found
        d += dt.timedelta(days=1)
    raise RuntimeError(f"21 天内找不到下一次触发时刻：{found}")


def past_triggers(start: dt.datetime, end: dt.datetime) -> list[tuple[str, dt.datetime]]:
    out = []
    d = start.astimezone(calendar.ET).date() - dt.timedelta(days=1)
    last = end.astimezone(calendar.ET).date()
    while d <= last:
        out += [(k, t) for k, t in day_triggers(d) if start < t <= end]
        d += dt.timedelta(days=1)
    return sorted(out, key=lambda x: x[1])


def desired_crons(now: dt.datetime) -> list[str]:
    """cron 只做唤醒，固定两条；精确时刻走 KV。"""
    return list(FIXED_CRONS)


def _kv_put(payload: dict) -> None:
    """把下一次 signal/data 的精确 UTC 时刻写进 Worker 的 KV。"""
    ns = _env("CF_KV_NAMESPACE")
    if not ns:
        raise RuntimeError("缺少环境变量 CF_KV_NAMESPACE（KV 命名空间 ID）")
    url = (f"{CF}/accounts/{_env('CF_ACCOUNT_ID')}/storage/kv/namespaces/{ns}"
           f"/values/{KV_KEY}")
    req = urllib.request.Request(
        url, method="PUT", data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Authorization": f"Bearer {_env('CF_API_TOKEN')}",
                 "Content-Type": "text/plain", "User-Agent": "paper-trade-cron-sync"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"KV 写入失败 -> {exc.code} {exc.read()[:300]!r}") from exc
    if not data.get("success"):
        raise RuntimeError(f"KV 写入失败：{data.get('errors')}")


def _kv_get() -> dict | None:
    """读回 KV 里的 next_trigger，用于自检。"""
    ns = _env("CF_KV_NAMESPACE")
    if not ns:
        return None
    url = (f"{CF}/accounts/{_env('CF_ACCOUNT_ID')}/storage/kv/namespaces/{ns}"
           f"/values/{KV_KEY}")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {_env('CF_API_TOKEN')}", "User-Agent": "paper-trade-cron-sync"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


# --------------------------------------------------------------------------- #
# Cloudflare
# --------------------------------------------------------------------------- #
def _env(name: str) -> str:
    """读环境变量并清掉粘贴时常见的污染：首尾空白、成对引号、``Bearer `` 前缀。"""
    v = os.environ.get(name, "").strip().strip('"').strip("'").strip()
    if v.lower().startswith("bearer "):
        v = v[7:].strip()
    return v


def _shape(v: str) -> str:
    """只描述形态，不泄露值：长度 + 是否像 32 位十六进制（token ID / account ID 的形状）。"""
    if not v:
        return "空"
    hex32 = len(v) == 32 and all(c in "0123456789abcdefABCDEF" for c in v)
    return f"长度 {len(v)}" + ("，形如 32 位十六进制 ID（很可能填成了 ID 而不是 token 值）" if hex32 else "")


def _diag() -> str:
    """Cloudflare 认证失败时，输出不含敏感值的诊断信息。"""
    raw_t = os.environ.get("CF_API_TOKEN", "")
    raw_a = os.environ.get("CF_ACCOUNT_ID", "")
    t, a = _env("CF_API_TOKEN"), _env("CF_ACCOUNT_ID")
    lines = [
        f"CF_API_TOKEN：{_shape(t)}",
        f"  - 原始值与清洗后不同：{'是（含有空白/引号/Bearer 前缀）' if raw_t != t else '否'}",
        f"CF_ACCOUNT_ID：{_shape(a)}",
        f"  - 原始值与清洗后不同：{'是' if raw_a != a else '否'}",
    ]
    try:
        req = urllib.request.Request(f"{CF}/accounts/{a}/tokens/verify",
                                     headers={"Authorization": f"Bearer {t}", "User-Agent": "cron-sync-diag"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            d = json.loads(resp.read().decode())
        lines.append(f"token 校验：{(d.get('result') or {}).get('status', d.get('success'))}")
    except urllib.error.HTTPError as exc:
        lines.append(f"token 校验：HTTP {exc.code} {exc.read()[:160]!r}")
    except Exception as exc:                                    # noqa: BLE001
        lines.append(f"token 校验：{type(exc).__name__}: {exc}")
    return "\n".join(lines)


def _cf(method: str, body: object | None = None) -> dict:
    url = f"{CF}/accounts/{_env('CF_ACCOUNT_ID')}/workers/scripts/{WORKER}/schedules"
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {_env('CF_API_TOKEN')}",
                 "Content-Type": "application/json", "User-Agent": "paper-trade-cron-sync"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Cloudflare {method} -> {exc.code} {exc.read()[:300]!r}") from exc
    if not data.get("success"):
        raise RuntimeError(f"Cloudflare {method} 失败：{data.get('errors')}")
    return data


def current_crons() -> list[str]:
    return [s["cron"] for s in _cf("GET")["result"]["schedules"]]


def apply_crons(want: list[str]) -> bool:
    """与现状不同才改；返回是否做了修改。"""
    if sorted(current_crons()) == sorted(want):
        return False
    _cf("PUT", [{"cron": c} for c in want])
    if sorted(current_crons()) != sorted(want):
        raise RuntimeError(f"Cloudflare Cron 写入后回读不一致：期望 {want}")
    return True


# --------------------------------------------------------------------------- #
# 命令
# --------------------------------------------------------------------------- #
def cmd_sync(now: dt.datetime) -> int:
    changed = apply_crons(FIXED_CRONS)
    print(("已校正" if changed else "无需更新") + f" 唤醒 cron：{FIXED_CRONS}")

    payload = _kv_payload(now)
    _kv_put(payload)
    print(f"已写入 next_trigger：{payload}")
    return 0


def _dispatch_runs(since: dt.datetime) -> list[dt.datetime]:
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"]
    q = urllib.parse.quote(f">={since.date().isoformat()}")
    url = (f"https://api.github.com/repos/{repo}/actions/workflows/{WORKFLOW}/runs"
           f"?event=workflow_dispatch&per_page=100&created={q}")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "User-Agent": "paper-trade-cron-check"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        runs = json.loads(resp.read().decode())["workflow_runs"]
    return [dt.datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) for r in runs]


def _kv_problem(kv: dict | None, now: dt.datetime) -> str | None:
    """KV 里的 next_trigger 有问题就返回原因，没问题返回 None。"""
    if not kv:
        return f"KV {KV_KEY} 为空"
    for kind in ("signal", "data"):
        raw = kv.get(kind)
        if not raw:
            return f"KV {KV_KEY}.{kind} 缺失"
        t = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if (now - t).total_seconds() / 3600 > 26:
            return f"KV {KV_KEY}.{kind} 已过期（{raw}）"
    return None


def _kv_payload(now: dt.datetime) -> dict:
    nxt = next_triggers(now)
    return {
        "signal": nxt["signal"].strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data": nxt["data"].strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sched": _sched_fingerprint(),
    }


SCHED_VER = 1          # 改了「时刻怎么算」的语义就 +1，让指纹必定变化


def _sched_fingerprint() -> str:
    """当前定时配置的指纹：两条 cron + data 时刻。

    自检要用它判断「配置是不是刚改过」。改过的那一轮不能拿**新**配置去回看**旧**时段——
    旧时段是按旧配置排的，硬核对只会报出一堆本来就不存在的漏触发
    （2026-12-02 的「02:00Z 附近没有运行」就是这么来的：data 在 04:06Z 才从 00:00Z
    改到 02:00Z，而 00:00Z 那次在 00:00:41Z 已经跑过了）。
    """
    raw = json.dumps({"ver": SCHED_VER, "crons": sorted(FIXED_CRONS),
                      "data_hour": DATA_AT_UTC_HOUR}, sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:8]


def cmd_check(now: dt.datetime) -> int:
    problems: list[str] = []      # 真故障：置红并告警
    healed: list[str] = []        # 已经自己修好的：只提示，不置红

    try:
        if apply_crons(FIXED_CRONS):
            healed.append(f"唤醒 cron 与预期不一致，已重设为 {FIXED_CRONS}")
    except Exception as exc:                                    # noqa: BLE001
        print("::group::Cloudflare 认证诊断")
        print(_diag())
        print("::endgroup::")
        problems.append(f"无法核对/重设 Cloudflare Cron：{exc}")

    # KV 里的 next_trigger 必须存在且未过期，否则 Worker 会一直 skip；
    # 顺便比对配置指纹：不一致说明定时配置刚改过，要按新配置重写并跳过本轮历史核对。
    schedule_changed = False
    try:
        kv = _kv_get()
        why = _kv_problem(kv, now)
        fp, fp_old = _sched_fingerprint(), (kv or {}).get("sched")
        if why or fp_old != fp:
            payload = _kv_payload(now)
            _kv_put(payload)
            if why:
                healed.append(f"{why}，已补写为 signal={payload['signal']} data={payload['data']}")
            if fp_old != fp:
                schedule_changed = True
                healed.append(f"定时配置已变更（{fp_old or '无指纹'} → {fp}），"
                              f"已按新配置重写下次触发 signal={payload['signal']} "
                              f"data={payload['data']}；本轮不判历史漏触发")
    except Exception as exc:                                    # noqa: BLE001
        problems.append(f"读取/补写 KV {KV_KEY} 失败：{exc}")

    start = max(now - dt.timedelta(hours=26), MIGRATED_AT, RECOVERY_AT)
    end = now - dt.timedelta(minutes=15)
    if RECOVERY_AT > now - dt.timedelta(hours=26):
        print(f"info  跳过 dispatch token 恢复前的缺口：只核对 {RECOVERY_AT:%Y-%m-%d %H:%MZ} 之后的触发")
    try:
        expected = past_triggers(start, end)
        created = _dispatch_runs(start)
        for kind, t in expected:
            hit = any(t - dt.timedelta(seconds=60) <= c <= t + dt.timedelta(minutes=15)
                      for c in created)
            if schedule_changed:
                # 这些时刻是按**新**配置算的，当时跑的是旧配置，不能判失败
                print(f"info  {kind} {t:%Y-%m-%d %H:%MZ}"
                      f"（按新配置算，{'有运行' if hit else '无运行'}，本轮不判）")
                continue
            print(f"{'ok  ' if hit else 'MISS'} {kind} {t:%Y-%m-%d %H:%MZ}")
            if not hit:
                problems.append(f"{kind} 触发缺失：{t:%Y-%m-%d %H:%MZ} 附近没有 workflow_dispatch 运行")
    except Exception as exc:                                    # noqa: BLE001
        problems.append(f"无法核对过去的触发记录：{exc}")

    for h in healed:
        print(f"::warning::{h}")
    if not problems:
        print("自检通过" + ("（期间自动修好了几处，见上）" if healed else ""))
        if healed:
            notify.send("[模拟盘·自检] 定时链路已自动修复",
                        "\n\n".join(f"- {h}" for h in healed))
        return 0
    body = "\n\n".join(f"- {p}" for p in problems)
    if healed:
        body += "\n\n已自动修复：\n" + "\n".join(f"- {h}" for h in healed)
    print("::error::定时触发自检发现问题\n" + body)
    notify.send("[模拟盘·异常] 定时触发自检失败", body)
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="同步 Cloudflare Cron / 每日自检")
    ap.add_argument("cmd", choices=["sync", "check"])
    ap.add_argument("--now", default="", help="复现用 UTC 时刻，如 2026-11-20 20:35")
    args = ap.parse_args()
    now = (dt.datetime.fromisoformat(args.now).replace(tzinfo=UTC)
           if args.now else dt.datetime.now(UTC))
    try:
        return cmd_sync(now) if args.cmd == "sync" else cmd_check(now)
    except Exception as exc:                                    # noqa: BLE001
        msg = f"{args.cmd} 失败：{type(exc).__name__}: {exc}"
        print(f"::error::{msg}", file=sys.stderr)
        if args.cmd == "sync":
            notify.send("[模拟盘·异常] 下一次触发时刻未能更新",
                        f"{msg}\n\n闭环可能断链，下次自检（每日 12:15Z）会再尝试修复。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
