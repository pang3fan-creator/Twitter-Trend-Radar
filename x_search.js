// x_search.js — 用 ego-browser 的 X 网页版搜索（替代已停服的 AISA Twitter API）。
// 用法（在项目目录）：ego-browser nodejs < x_search.js
// 产出：runs/YYYY-MM-DD-xsearch.json
//
// 默认 5 个关键词（含成人内容多的词已去掉），查询条件：lang:en filter:links
// min_faves:300 since:<24小时前的日期>，并排除成人站点词；按「热门」排序（f=top）。
// X 的搜索结果页首屏只渲染几条，这里滚动累积到 20 条；每条含正文、作者、
// 互动数、时间、以及解析后的外链 URL（t.co → 最终地址）。

const fs = await import("node:fs/promises");

const ROOT = "/Volumes/workspace/5-MyRadar/Twitter-Trend-Radar";
const KEYWORDS = [
  "we built", "just shipped", "side project", "built with", "launching today",
];
// 排除成人内容词
const EXCLUDE = [
  "onlyfans", "fansly", "clips4sale", "faphouse", "justforfans", "fanvue",
  "porn", "nsfw", "xxx",
];
const MIN_FAVES = 300;
const TARGET = 20;       // 每个词最多收 20 条（和 AISA 以前一页返回 20 条同量级）
const MAX_SCROLLS = 12;

const now = new Date();
const pad = (n) => String(n).padStart(2, "0");
const dateStr = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
// X 的 since: 是日期粒度（UTC），取 24 小时前的日期
const sinceStr = new Date(now.getTime() - 24 * 3600 * 1000).toISOString().slice(0, 10);

function makeQuery(kw) {
  let q = kw;
  if (kw.includes(" ") && !kw.includes('"') && !kw.includes(":")) q = `"${kw}"`;
  const excl = EXCLUDE.map((w) => `-${w}`).join(" ");
  return `${q} lang:en filter:links min_faves:${MIN_FAVES} since:${sinceStr} ${excl}`;
}

// 这段在页面里执行：从每个 <article> 读出这一条推文。
const scrape = () => {
  const out = [];
  for (const a of document.querySelectorAll("article")) {
    const hrefs = [...a.querySelectorAll("a")].map((x) => x.getAttribute("href") || "");
    const st = hrefs.find((h) => /^\/[^/]+\/status\/\d+$/.test(h));
    if (!st) continue;
    const m = st.match(/^\/([^/]+)\/status\/(\d+)$/);
    const divs = [...a.querySelectorAll('div[dir="auto"]')];
    const nameEl = divs.find((e) => {
      const p = e.closest("a");
      return p && (p.getAttribute("href") || "").toLowerCase() === ("/" + m[1]).toLowerCase();
    });
    const textEl = divs.find(
      (e) => typeof e.className === "string" && e.className.includes("whitespace-pre-wrap")
    );
    const labels = [...a.querySelectorAll("[aria-label]")].map((e) => e.getAttribute("aria-label") || "");
    const label = labels.find((s) => /(点赞|likes?)/i.test(s)) || "";
    const lines = a.innerText.split("\n").map((s) => s.trim()).filter(Boolean);
    const dateText =
      lines.find((s) => /^(\d+\s*(分钟|秒|小时|天)|昨天|前天)$/.test(s)) ||
      lines.find((s) => /^\d{1,2}月\d{1,2}日$/.test(s)) ||
      "";
    const tcos = [...new Set(hrefs.filter((h) => h.startsWith("https://t.co/")))];
    out.push({
      id: m[2],
      handle: m[1],
      name: (nameEl ? nameEl.innerText : divs[0] ? divs[0].innerText : "").trim(),
      text: textEl ? textEl.innerText : "",
      label,
      date_text: dateText,
      tcos,
    });
  }
  return out;
};

function parseCounts(label) {
  const num = (re) => {
    const m = label.match(re);
    return m ? Number(m[1].replace(/,/g, "")) : 0;
  };
  return {
    replies: num(/([\d,]+)\s*条?\s*(?:回复|replies?|reply)/i),
    retweets: num(/([\d,]+)\s*次?\s*(?:转帖|转推|reposts?|retweets?)/i),
    likes: num(/([\d,]+)\s*次?\s*(?:点赞|likes?)/i),
  };
}

function dateToIso(t) {
  if (!t) return "";
  let m = t.match(/^(\d{1,2})月(\d{1,2})日$/);
  if (m) {
    const d = new Date(now.getFullYear(), Number(m[1]) - 1, Number(m[2]), 12);
    if (d > now) d.setFullYear(d.getFullYear() - 1);
    return d.toISOString();
  }
  m = t.match(/^(\d+)\s*(分钟|秒|小时|天)$/);
  if (m) {
    const n = Number(m[1]);
    const unit = m[2] === "秒" ? 1000 : m[2] === "分钟" ? 60000 : m[2] === "小时" ? 3600000 : 86400000;
    return new Date(now.getTime() - n * unit).toISOString();
  }
  if (t === "昨天") return new Date(now.getTime() - 86400000).toISOString();
  if (t === "前天") return new Date(now.getTime() - 2 * 86400000).toISOString();
  return "";
}

const tcoResolved = new Map();
async function resolveTco(u) {
  if (tcoResolved.has(u)) return tcoResolved.get(u);
  let final = u;
  try {
    const r = await fetch(u, { redirect: "follow", signal: AbortSignal.timeout(15000) });
    final = r.url || u;
    try { await r.body?.cancel(); } catch (e) {}
  } catch (e) {}
  tcoResolved.set(u, final);
  return final;
}

async function mapLimit(items, limit, fn) {
  let i = 0;
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (i < items.length) {
      const k = i++;
      await fn(items[k], k);
    }
  });
  await Promise.all(workers);
}

const task = await createTaskSpace(`ego x 日常扫描 ${dateStr}`);
const page = task.page("p1");
const queries = [];

try {
  for (const kw of KEYWORDS) {
    const query = makeQuery(kw);
    const url = "https://x.com/search?q=" + encodeURIComponent(query) + "&src=typed_query&f=top";
    await page.goto(url, { timeout: 60000 });
    try {
      await page.waitForFunction(() => document.querySelectorAll("article").length > 0, undefined, { timeout: 30000 });
    } catch (e) {
      console.log(`[${kw}] 没有等到推文: ${String(e).slice(0, 120)}`);
    }

    const seen = new Map();
    let noGrow = 0;
    for (let s = 0; s < MAX_SCROLLS && seen.size < TARGET; s++) {
      const rows = await page.evaluate(scrape);
      let added = 0;
      for (const r of rows) {
        if (r.id && !seen.has(r.id)) {
          seen.set(r.id, r);
          added++;
        }
      }
      if (seen.size >= TARGET) break;
      noGrow = added === 0 ? noGrow + 1 : 0;
      if (noGrow >= 3) break;
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
      await new Promise((r) => setTimeout(r, 1800));
    }

    const list = [...seen.values()].slice(0, TARGET);
    queries.push({ keyword: kw, query, tweets: list });
    console.log(`[${kw}] 抓到 ${list.length} 条`);
  }

  // 把所有 t.co 链接解析成最终 URL（同一个链接只解析一次）
  const allTcos = [...new Set(queries.flatMap((q) => q.tweets.flatMap((t) => t.tcos)))];
  console.log(`解析 ${allTcos.length} 个 t.co 链接…`);
  await mapLimit(allTcos, 4, async (u) => { await resolveTco(u); });

  for (const q of queries) {
    q.tweets = q.tweets.map((t) => {
      const counts = parseCounts(t.label);
      return {
        id: t.id,
        url: `https://x.com/${t.handle}/status/${t.id}`,
        text: t.text,
        created_at: dateToIso(t.date_text),
        date_text: t.date_text,
        likes: counts.likes,
        retweets: counts.retweets,
        replies: counts.replies,
        views: 0,
        author_name: t.name,
        author_handle: t.handle,
        links: t.tcos.map((u) => tcoResolved.get(u) || u),
      };
    });
  }

  const out = {
    date: dateStr,
    fetched_at: new Date().toISOString(),
    source: "x.com search via ego-browser",
    keywords: KEYWORDS,
    since: sinceStr,
    sort: "top",
    min_faves: MIN_FAVES,
    queries,
  };
  await fs.mkdir(ROOT + "/runs", { recursive: true });
  const outPath = `${ROOT}/runs/${dateStr}-xsearch.json`;
  await fs.writeFile(outPath, JSON.stringify(out, null, 1));
  console.log("saved " + outPath);
  console.log(JSON.stringify(queries.map((q) => ({ keyword: q.keyword, tweets: q.tweets.length }))));
} finally {
  await task.finish({ keep: [] });
}
