#!/usr/bin/env python3
"""每日一次的无头扫描（定时任务用）。

搜索走 x_search.js（ego-browser 的 X 网页版搜索，AISA Twitter API 已停服）：
  - 默认 10 个关键词，每个取热门约 20 条（点赞≥300、仅带链接、近 24 小时）
  - 跨天去重：以前报告里输出过的推文 id 和域名直接跳过
  - 读 runs/YYYY-MM-DD-xsearch.json；先免费 RDAP 查年龄；
    只有新站（≤30 天）/ 年龄未知 / 平台子域名才查流量
  - 结果写到 runs/YYYY-MM-DD.json

用法（先跑 x_search.js）：
  ego-browser nodejs < x_search.js
  python3 daily_scan.py
"""
import concurrent.futures
import datetime
import json
import os
import sys
import threading
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import server  # noqa: E402  (导入时读 key 与落盘缓存)

KEYWORDS = [
    "just launched", "just shipped", "introducing",
    "we built", "now live", "launching today",
    "new side project", "just released", "we made", "built with",
]
MIN_FAVES = 300
MAX_AGE_DAYS = 0
RUNS_DIR = os.path.join(HERE, "runs")
ENRICH_WORKERS = 4


def _get_json(opener, url, timeout=180):
    with opener.open(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _enrich(opener, base, host):
    q = urllib.parse.urlencode({
        "host": host, "whois": "1", "traffic": "1",
        "max_age_days": str(MAX_AGE_DAYS),
    })
    try:
        return _get_json(opener, f"{base}/api/enrich?{q}")
    except Exception as e:
        return {"__error": f"{type(e).__name__}: {e}"}


def _is_fresh(d):
    """和前端 isLinkFresh 的年龄判定保持一致（平台子域名另看流量是否起量）。"""
    age = d.get("age_days")
    if age is not None and age <= 30:
        return True
    t = d.get("traffic") or {}
    if d.get("platform") and t.get("status") == "ok":
        s = t.get("series") or []
        if s and s[-1].get("visits", 0) > (s[0].get("visits") or 0):
            return True
    return False


def _fmt_money(x):
    return f"${x:.4f}" if x is not None else "$?"


def _build_links(urls, skip_domains=None, skipped=None):
    """X 搜来的展开 URL → 和以前 /api/search 一样的 links 对象（灰名单、最多 3 个）。"""
    out, seen = [], set()
    for u in urls:
        host = (urllib.parse.urlparse(u).netloc or "").lower().split(":")[0]
        if not host or host == "t.co":
            continue
        if "twitter.com" in host or "x.com" in host:
            continue
        if server.is_greylisted(host):
            continue
        plat, sub = server.platform_of(host)
        key = sub if plat else server.root_domain(host)
        if key in seen:
            continue
        seen.add(key)
        if skip_domains and (host.lower() in skip_domains or key.lower() in skip_domains):
            if skipped is not None:
                skipped.add(key)
            continue
        out.append({"url": u, "host": host,
                    "domain": sub if plat else server.root_domain(host),
                    "platform": plat, "pending": True})
        if len(out) >= 3:
            break
    return out


def _load_seen(date_str):
    """以前报告里输出过的推文 id 和域名（跨天去重）。"""
    seen_tweets, seen_domains = set(), set()
    if not os.path.isdir(RUNS_DIR):
        return seen_tweets, seen_domains
    for name in os.listdir(RUNS_DIR):
        if len(name) != 15 or not name.endswith(".json"):
            continue
        d = name[:10]
        if not (d < date_str and d[4] == "-" and d[7] == "-"):
            continue
        try:
            with open(os.path.join(RUNS_DIR, name), "r", encoding="utf-8") as f:
                j = json.load(f)
        except Exception:
            continue
        for t in j.get("tweets") or []:
            if t.get("id") is not None:
                seen_tweets.add(str(t["id"]))
            for l in t.get("links") or []:
                for k in ("host", "domain"):
                    if l.get(k):
                        seen_domains.add(str(l[k]).lower())
        for dom in j.get("domains") or []:
            for k in ("host", "domain"):
                if dom.get(k):
                    seen_domains.add(str(dom[k]).lower())
    return seen_tweets, seen_domains


def main():
    started = datetime.datetime.now().astimezone()
    date_str = started.date().isoformat()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    try:
        xpath = os.path.join(RUNS_DIR, f"{date_str}-xsearch.json")
        if not os.path.exists(xpath):
            print(f"缺 X 搜索数据：{xpath}")
            print("先跑：ego-browser nodejs < x_search.js")
            return 1
        with open(xpath, "r", encoding="utf-8") as f:
            xs = json.load(f)

        seen_tweets, seen_domains = _load_seen(date_str)
        skipped_tweets = 0
        skipped_domains = set()
        searches = []
        tweets = []
        hosts = []
        seen_hosts = set()

        for q in xs.get("queries") or []:
            kw = q.get("keyword") or q.get("query") or ""
            results = []
            for t in q.get("tweets") or []:
                if str(t.get("id")) in seen_tweets:
                    skipped_tweets += 1
                    continue
                links = _build_links(t.get("links") or [], seen_domains, skipped_domains)
                if not links:
                    continue
                results.append({
                    "id": t.get("id"),
                    "text": t.get("text") or "",
                    "created_at": t.get("created_at") or "",
                    "likes": t.get("likes") or 0,
                    "retweets": t.get("retweets") or 0,
                    "replies": t.get("replies") or 0,
                    "views": t.get("views") or 0,
                    "author_name": t.get("author_name") or "",
                    "author_handle": t.get("author_handle") or "",
                    "url": t.get("url") or f"https://x.com/i/status/{t.get('id')}",
                    "links": links,
                })
            searches.append({"query": kw, "count": len(results), "cost_usd": 0.0})
            for t in results:
                t["query"] = kw
                tweets.append(t)
                for l in t.get("links") or []:
                    h = l.get("host") or l.get("domain")
                    if h and h not in seen_hosts:
                        seen_hosts.add(h)
                        hosts.append(h)

        enriched = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=ENRICH_WORKERS) as ex:
            futs = {ex.submit(_enrich, opener, base, h): h for h in hosts}
            for fut in concurrent.futures.as_completed(futs):
                h = futs[fut]
                try:
                    enriched[h] = fut.result()
                except Exception as e:
                    enriched[h] = {"__error": f"{type(e).__name__}: {e}"}

        # 把 enrich 结果并回每条推文的链接里
        for t in tweets:
            for l in t.get("links") or []:
                e = enriched.get(l.get("host") or l.get("domain")) or {}
                if not e.get("__error"):
                    l.pop("pending", None)
                    for k in ("created", "age_days", "age_unreliable",
                              "qualified", "traffic", "platform"):
                        if k in e:
                            l[k] = e[k]

        search_cost = sum(float(s.get("cost_usd") or 0) for s in searches)
        traffic_cost = sum(float(e.get("cost_usd") or 0) for e in enriched.values())
        total_cost = search_cost + traffic_cost

        domain_list = []
        for h in hosts:
            e = enriched.get(h) or {}
            domain_list.append({
                "host": h,
                "domain": e.get("domain"),
                "platform": e.get("platform"),
                "created": e.get("created"),
                "age_days": e.get("age_days"),
                "age_unreliable": e.get("age_unreliable"),
                "fresh": _is_fresh(e),
                "traffic": e.get("traffic"),
                "cost_usd": e.get("cost_usd") or 0.0,
                "error": e.get("__error") or e.get("reason"),
            })
        domain_list.sort(key=lambda d: (d["age_days"] is None, d["age_days"] or 0))

        run = {
            "date": date_str,
            "started_at": started.isoformat(timespec="seconds"),
            "keywords": xs.get("keywords") or KEYWORDS,
            "params": {"min_faves": MIN_FAVES, "links": True,
                       "since": xs.get("since"),
                       "sort": xs.get("sort") or "top"},
            "search_source": "x.com via ego-browser",
            "xsearch_file": xpath,
            "dedup": {"skipped_tweets": skipped_tweets,
                      "skipped_domains": sorted(skipped_domains)},
            "cost_usd": {"search": round(search_cost, 6),
                         "traffic": round(traffic_cost, 6),
                         "total": round(total_cost, 6)},
            "counts": {"tweets": len(tweets), "domains": len(hosts),
                       "new_domains": sum(1 for d in domain_list if d["fresh"])},
            "searches": searches,
            "domains": domain_list,
            "tweets": tweets,
        }
        os.makedirs(RUNS_DIR, exist_ok=True)
        path = os.path.join(RUNS_DIR, f"{run['date']}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(run, f, ensure_ascii=False, indent=1)
    finally:
        httpd.shutdown()
        httpd.server_close()

    # ---- stdout 摘要（定时任务靠它汇报）----
    print(f"Twitter Trend Radar · {run['date']}")
    print(f"关键词 {len(run['keywords'])} 个 · 推文 {len(tweets)} 条 · 域名 {len(hosts)} 个")
    print(f"去重跳过：旧推文 {run['dedup']['skipped_tweets']} 条，"
          f"旧域名 {len(run['dedup']['skipped_domains'])} 个")
    print(f"本轮花费 {_fmt_money(total_cost)}"
          f"（搜索 {_fmt_money(search_cost)} + 流量 {_fmt_money(traffic_cost)}）")
    errs = [s for s in searches if s.get("error")]
    if errs:
        print("搜索失败：" + " | ".join(f"{s['query']}: {s['error']}" for s in errs))
    fresh = [d for d in domain_list if d["fresh"]]
    print(f"新站 {len(fresh)} 个：")
    for d in fresh:
        t = d.get("traffic") or {}
        extra = ""
        if t.get("status") == "ok":
            extra = f" · 月访问 {t.get('latest_visits', 0):,}"
        elif t.get("status") == "skipped":
            extra = " · 未查流量"
        elif t.get("status") == "failed":
            extra = f" · 流量失败({t.get('reason', '')[:60]})"
        age = f"{d['age_days']}天" if d.get("age_days") is not None else "年龄未知"
        print(f"  - {d.get('domain') or d['host']} · {age}{extra}")
    print(f"报告：{path}")


if __name__ == "__main__":
    main()
