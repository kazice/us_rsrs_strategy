// Cloudflare Worker：定时唤醒 + 精确时刻分发
//
// cron 只做「叫醒」（两条固定 cron：每日自检 / 每 5 分钟唤醒），
// 真正该在什么时刻触发由 KV 里的 next_trigger 决定，sync 每次跑完会重写它。
//
// 绑定的环境变量/密钥：
//   GH_DISPATCH_TOKEN  GitHub PAT（actions:write）
//   TRIGGER            KV 命名空间，存 next_trigger / fired_signal / fired_data
//   MANUAL_KEY         可选，手动测试用的口令；不配就等于关掉 fetch 入口

const CHECK_CRON = "15 12 * * *";
const REPO = "kazice/us_rsrs_strategy";
const WINDOW_MS = 2 * 60 * 1000;        // 与 KV 时刻的容差
const STALE_MS = 6 * 3600 * 1000;       // next_trigger 超过这个时长没更新就告警

addEventListener("scheduled", (event) => {
  event.waitUntil(handleCron(event));
});

addEventListener("fetch", (event) => {
  event.respondWith(handleFetch(event));
});

// 手动测试入口：不配置 MANUAL_KEY 时一律 403（早先版本引用了未定义的 TEST_KEY，
// fetch 会直接抛 ReferenceError，等于这个入口一直是坏的）
async function handleFetch(event) {
  const manualKey = typeof MANUAL_KEY !== "undefined" ? String(MANUAL_KEY) : "";
  const url = new URL(event.request.url);
  if (!manualKey || url.searchParams.get("key") !== manualKey) {
    return new Response("forbidden", { status: 403 });
  }
  const kind = url.searchParams.get("kind") || "check";
  try {
    return new Response(await dispatchKind(kind));
  } catch (e) {
    return new Response(String(e), { status: 500 });
  }
}

async function handleCron(event) {
  // 每日自检固定走这条，不看 KV
  if (event.cron === CHECK_CRON) {
    return dispatchKind("check");
  }

  const raw = await TRIGGER.get("next_trigger");
  if (!raw) {
    console.log("skip: next_trigger 不存在");
    return "skip:no_kv";
  }

  let next;
  try {
    next = JSON.parse(raw);
  } catch (e) {
    console.log("skip: next_trigger 解析失败 " + raw);
    return "skip:bad_kv";
  }

  const now = event.scheduledTime;
  for (const kind of ["signal", "data"]) {
    const iso = next[kind];
    if (!iso) continue;
    const target = Date.parse(iso);
    if (!Number.isFinite(target)) continue;
    if (Math.abs(now - target) > WINDOW_MS) continue;

    // 同一个时刻只触发一次：cron 可能因为重试在同一分钟被调用两次
    const key = "fired_" + kind;
    const prev = await TRIGGER.get(key);
    if (prev === iso) {
      console.log("skip: " + kind + " 已于 " + iso + " 触发过");
      return "skip:dup";
    }

    await dispatchKind(kind);
    await TRIGGER.put(key, iso, { expirationTtl: 86400 });
    return "dispatched:" + kind;
  }

  const stamps = ["signal", "data"]
    .map((k) => Date.parse(next[k] || ""))
    .filter((x) => Number.isFinite(x));
  if (stamps.length) {
    const age = now - Math.min.apply(null, stamps);
    if (age > STALE_MS) {
      console.log("WARN next_trigger 已过期 " +
                  (age / 3600000).toFixed(1) + " 小时，请检查 cron_sync");
    }
  }
  return "skip:window";
}

async function dispatchKind(kind) {
  const check = kind === "check";
  const file = check ? "cron_check.yml" : "paper_trade.yml";

  // paper_trade.yml 的 workflow_dispatch 只声明了 date / force / dry_run，
  // 多传一个未声明的 input 会被 GitHub 判 422，请求直接失败——所以这里不带 inputs。
  const body = { ref: "main" };

  const res = await fetch(
    "https://api.github.com/repos/" + REPO + "/actions/workflows/" + file + "/dispatches",
    {
      method: "POST",
      headers: {
        Authorization: "Bearer " + GH_DISPATCH_TOKEN,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "paper-trade-trigger",
      },
      body: JSON.stringify(body),
    }
  );
  const msg = new Date().toISOString() + " kind=" + kind + " " + file + " -> " + res.status;
  console.log(msg);
  if (res.status !== 204) {
    throw new Error(msg + " " + (await res.text()).slice(0, 200));
  }
  return msg;
}
