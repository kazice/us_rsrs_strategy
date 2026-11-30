const CHECK_CRON = "15 12 * * *";
const REPO = "kazice/us_rsrs_strategy";
const WINDOW_MS = 2 * 60 * 1000;
const STALE_MS = 6 * 3600 * 1000;

addEventListener("scheduled", (event) => {
  event.waitUntil(handleCron(event));
});

addEventListener("fetch", (event) => {
  event.respondWith(handleFetch(event));
});

async function handleFetch(event) {
  const url = new URL(event.request.url);
  if (url.searchParams.get("key") !== TEST_KEY) {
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
      console.log("WARN next_trigger 已过期 " + (age / 3600000).toFixed(1) + " 小时，请检查 cron_sync");
    }
  }
  return "skip:window";
}

async function dispatchKind(kind) {
  const check = kind === "check";
  const file = check ? "cron_check.yml" : "paper_trade.yml";
  const body = check ? { ref: "main" } : { ref: "main", inputs: { kind: "auto" } };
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
