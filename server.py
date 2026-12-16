#!/usr/bin/env python3
"""
Twitter Trend Radar — 本地代理 + 静态服务器
-------------------------------------------------
作用：
  1. 拿着你的 AISA_API_KEY 去调 Twitter advanced_search（前端不接触 key，绕过 CORS）
  2. 对每条推文里的链接查域名注册时间（年龄）和近三月流量，判断"新站/起量"
  3. 顺手把同目录下的 index.html 作为首页提供

配置（三选一，按优先级）：
  1) 环境变量：export AISA_API_KEY=...  AITDK_API_KEY=...（可选）
  2) 同目录下的 .env 文件（复制 .env.example 改名为 .env 再填）
  3) macOS 登录钥匙串里的同名条目
域名年龄走免费 RDAP，不需要 query.domains。
然后运行：
  python3 server.py        # 默认 http://127.0.0.1:8787
"""

import os
import re
import json
import socket
import subprocess
import threading
import datetime
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(HERE, ".cache.json")


def _load_dotenv():
    """读取同目录下的 .env 文件（KEY=VALUE 每行一个），不覆盖已有环境变量。
    无任何第三方依赖。"""
    path = os.path.join(HERE, ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception:
        pass


_load_dotenv()


def _keychain(name):
    """从 macOS 登录钥匙串取 key（account = $USER）；取不到返回空串。"""
    try:
        r = subprocess.run(
            ["security", "find-generic-password",
             "-a", os.environ.get("USER", ""), "-s", name, "-w"],
            capture_output=True, text=True, timeout=10)
    except Exception:
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


# key 优先 env / .env，没有再试 macOS 钥匙串（2026-12 起 key 只放钥匙串）
for _env_name in ("AISA_API_KEY", "AITDK_API_KEY"):
    if not os.environ.get(_env_name):
        _secret = _keychain(_env_name)
        if _secret:
            os.environ[_env_name] = _secret

# ---- 配置：全部从环境变量 / .env / 钥匙串读取，代码里不存任何 key ----
# Twitter 搜索（AISA Twitter Autopilot）：https://aisa.one/skills/twitter-autopilot
API_KEY = os.environ.get("AISA_API_KEY", "").strip()
AISA_BASE = os.environ.get("AISA_BASE", "https://api.aisa.one/apis/v1").strip()

# 域名流量（aitdk / TabAPI，可选）
AITDK_KEY = os.environ.get("AITDK_API_KEY", "").strip()
AITDK_BASE = os.environ.get("AITDK_BASE", "https://api.aitdk.com/api/v1").strip()

PORT = int(os.environ.get("PORT", "8787"))

# 域名注册日期用 RDAP 免费查（IANA bootstrap），不用 query.domains。
RDAP_BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"

# 只给「新站 + 年龄未知 + 平台子域名」查流量；老域名不花钱查。
NEW_DOMAIN_DAYS = 30

# 流量缓存 7 天内有效；查不到的 RDAP 结果 7 天后重查（RDAP 免费）。
TRAFFIC_TTL = 7 * 86400
AGE_UNKNOWN_TTL = 7 * 86400
USD_PER_CREDIT = 0.001              # TabAPI: $1 = 1000 credits
TRAFFIC_USD_FALLBACK = 0.003        # 没有 Credits-Charged 头时按 3 个月估

# 落盘缓存（避免每天重启进程后重复花钱）
#   age:     domain -> {"created": "YYYY-MM-DD" | null, "at": unix_ts}
#   traffic: domain -> {"at": unix_ts, "result": {...}}
_age_cache = {}
_traffic_cache = {}
_cache_lock = threading.Lock()


def _load_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return
    if isinstance(raw.get("age"), dict):
        _age_cache.update(raw["age"])
    if isinstance(raw.get("traffic"), dict):
        _traffic_cache.update(raw["traffic"])


def _save_cache():
    try:
        with _cache_lock:
            body = json.dumps({"age": _age_cache, "traffic": _traffic_cache},
                              ensure_ascii=True)
            tmp = CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(tmp, CACHE_FILE)
    except Exception:
        pass


_load_cache()


import ssl
import time

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 调优过的 TLS context：显式允许 TLS1.2+，用系统根证书。
# 某些 CDN 对 Python 默认握手不友好(会在握手中途 EOF)，这样更稳。
def _make_ssl_ctx():
    ctx = ssl.create_default_context()
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    except Exception:
        pass
    # 放宽 cipher 选择，避免与某些服务器协商失败
    try:
        ctx.set_ciphers("DEFAULT@SECLEVEL=1")
    except Exception:
        pass
    return ctx

_SSL_CTX = _make_ssl_ctx()


def http_get_json(url, bearer=None, timeout=30, retries=4):
    """带重试的 GET JSON。
    针对 SSL EOF / 连接重置 / 超时等瞬时网络错误自动重试(指数退避)。
    成功返回 (data, None, headers)；彻底失败返回 (None, 错误字符串, {})。
    HTTPError(如 401/404/403)不重试，直接抛给调用方处理。
    """
    headers = {"Accept": "application/json", "User-Agent": _UA,
               "Connection": "close"}  # 不复用连接，规避 keep-alive 被掐
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout,
                                        context=_SSL_CTX) as r:
                data = json.loads(r.read().decode("utf-8"))
                return data, None, dict(r.headers.items())
        except urllib.error.HTTPError:
            raise  # 业务错误(401/404/403…)交给上层，不在这里重试
        except (ssl.SSLError, urllib.error.URLError, ConnectionError,
                TimeoutError, OSError) as e:
            last = e
            if attempt < retries - 1:
                time.sleep(0.8 * (attempt + 1))  # 0.8 / 1.6 / 2.4s 退避
                continue
        except Exception as e:
            last = e
            break
    return None, f"{type(last).__name__}: {last}", {}


def aisa_get(path, params):
    """调用 AISA 接口，带 Bearer 授权头 + 自动重试。
    返回 (data, cost_usd)；cost 取响应头 X-AISA-Customer-Cost-Micros-USD。"""
    url = AISA_BASE + path + "?" + urllib.parse.urlencode(params)
    data, err, headers = http_get_json(url, bearer=API_KEY, timeout=30, retries=3)
    if err:
        raise RuntimeError(err)
    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    raw = h.get("x-aisa-customer-cost-micros-usd")
    try:
        cost = int(raw) / 1_000_000 if raw is not None else None
    except (TypeError, ValueError):
        cost = None
    return data, cost


# 灰名单：主流大站 / 平台官网 / 工具站。这些出现在推文里是常态（大家都引用），
# 绝不可能是要找的"新词新站"，命中即跳过，不查 whois / 不查流量、不作为候选。
GREYLIST = {
    # 社交 / 内容平台
    "google.com", "youtube.com", "twitter.com", "x.com", "facebook.com",
    "instagram.com", "tiktok.com", "linkedin.com", "reddit.com", "pinterest.com",
    "threads.net", "twitch.tv", "discord.com", "discord.gg", "telegram.org",
    "t.me", "whatsapp.com", "snapchat.com", "tumblr.com", "quora.com",
    "medium.com", "weibo.com", "bilibili.com", "zhihu.com", "douyin.com",
    # 科技巨头 / 云
    "apple.com", "microsoft.com", "amazon.com", "aws.amazon.com",
    "azure.com", "cloud.google.com", "oracle.com", "ibm.com", "intel.com",
    "nvidia.com", "adobe.com", "salesforce.com", "samsung.com",
    # 开发者 / 代码
    "github.com", "gitlab.com", "bitbucket.org", "stackoverflow.com",
    "stackexchange.com", "npmjs.com", "pypi.org", "docker.com",
    "kaggle.com", "codepen.io", "jsfiddle.net", "replit.com",
    # AI 大厂产品
    "openai.com", "chatgpt.com", "anthropic.com", "claude.ai",
    "gemini.google.com", "bard.google.com", "perplexity.ai",
    "midjourney.com", "deepseek.com", "chat.deepseek.com",
    "huggingface.co", "x.ai", "grok.com", "mistral.ai", "copilot.microsoft.com",
    # 百科 / 文档 / 新闻
    "wikipedia.org", "wikimedia.org", "notion.so", "notion.com",
    "nytimes.com", "bbc.com", "bbc.co.uk", "cnn.com", "theguardian.com",
    "techcrunch.com", "theverge.com", "wired.com", "forbes.com",
    "bloomberg.com", "wsj.com", "reuters.com", "arstechnica.com",
    "producthunt.com", "hackernews.com", "news.ycombinator.com",
    # 电商 / 支付 / SaaS 巨头
    "stripe.com", "paypal.com", "shopify.com", "ebay.com", "etsy.com",
    "alibaba.com", "aliexpress.com", "walmart.com", "booking.com",
    "airbnb.com", "uber.com", "netflix.com", "spotify.com",
    "zoom.us", "slack.com", "dropbox.com", "figma.com", "canva.com",
    "google.co", "goo.gl", "bit.ly", "t.co", "lnkd.in", "buff.ly",
    "youtu.be", "fb.me", "wa.me", "ow.ly", "rebrand.ly", "tinyurl.com",
    "amzn.to", "dlvr.it", "ift.tt", "cutt.ly",
}


def is_greylisted(host):
    """host 或其主域名命中灰名单则返回 True。"""
    host = host.lower().strip().lstrip(".")
    if host in GREYLIST:
        return True
    rd = root_domain(host)
    if rd in GREYLIST:
        return True
    # 子域名也算（如 maps.google.com -> google.com）
    for g in GREYLIST:
        if host == g or host.endswith("." + g):
            return True
    return False


# 常见部署/托管平台后缀：项目跑在这些平台的子域名上，
# 主域名注册多年，whois 年龄完全无意义 —— 要单独识别。
PLATFORM_SUFFIXES = [
    # 前端/全栈部署
    "vercel.app", "netlify.app", "netlify.com", "pages.dev", "workers.dev",
    "web.app", "firebaseapp.com", "github.io", "gitlab.io", "render.com",
    "onrender.com", "railway.app", "up.railway.app", "fly.dev", "deno.dev",
    "surge.sh", "glitch.me", "repl.co", "replit.app", "replit.dev",
    # AI / no-code 建站
    "lovable.app", "lovable.dev", "streamlit.app", "gradio.app",
    "hf.space", "huggingface.co", "bolt.new", "v0.dev", "v0.app",
    "framer.app", "framer.website", "webflow.io", "bubbleapps.io",
    "softr.app", "carrd.co", "notion.site", "super.site",
    # 应用/文档/表单平台
    "wixsite.com", "weebly.com", "godaddysites.com", "squarespace.com",
    "myshopify.com", "gumroad.com", "substack.com", "beehiiv.com",
    "typedream.app", "durable.co", "canva.site",
    # 云函数/容器
    "azurewebsites.net", "herokuapp.com", "appspot.com", "ondigitalocean.app",
    "cloudfunctions.net", "run.app", "amplifyapp.com",
]


def platform_of(host):
    """如果 host 是某部署平台的子域名，返回 (平台后缀, 项目子域名)；否则返回 (None, None)。
    例：myapp.vercel.app -> ('vercel.app', 'myapp.vercel.app')
        a.b.lovable.app  -> ('lovable.app', 'a.b.lovable.app')
    注意：裸平台域名本身（如 vercel.app）不算项目站，返回 None。
    """
    host = host.lower().strip().lstrip(".")
    for suf in PLATFORM_SUFFIXES:
        if host == suf:
            return (None, None)  # 平台官网本身，不是某个项目
        if host.endswith("." + suf):
            return (suf, host)
    return (None, None)


def root_domain(host):
    """粗略取主域名：example.co.uk -> example.co.uk, a.b.example.com -> example.com"""
    host = host.lower().strip().lstrip(".")
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    # 常见二级后缀
    two = {"co", "com", "org", "net", "gov", "edu", "ac"}
    if parts[-2] in two and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _parse_reg_date(raw):
    """解析注册日期，兼容 ISO / dd/mm/yyyy。"""
    if not raw:
        return None
    raw = str(raw).strip()
    # ISO: 2025-01-15T19:48:06.886Z
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    # dd/mm/yyyy 00:59:57
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", raw)
    if m:
        try:
            return datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    return None


_rdap_bases = None
_rdap_lock = threading.Lock()


def _load_rdap_bases():
    """IANA RDAP bootstrap：TLD -> RDAP 基地址列表（懒加载，进程内缓存）。"""
    global _rdap_bases
    if _rdap_bases is not None:
        return _rdap_bases
    with _rdap_lock:
        if _rdap_bases is not None:
            return _rdap_bases
        bases = {}
        try:
            data, _err, _hd = http_get_json(RDAP_BOOTSTRAP_URL, timeout=20, retries=2)
            for tlds, urls in (data or {}).get("services") or []:
                for tld in tlds:
                    bases[str(tld).lower()] = [str(u).rstrip("/") for u in urls]
        except Exception:
            pass
        _rdap_bases = bases
        return bases


def _age_pair(created_iso):
    """created ISO -> (created_iso, age_days)。"""
    try:
        d = datetime.date.fromisoformat(created_iso)
    except (TypeError, ValueError):
        return None, None
    return d.isoformat(), (datetime.date.today() - d).days


def _remember_age(domain, created_iso):
    with _cache_lock:
        _age_cache[domain] = {"created": created_iso, "at": int(time.time())}
    _save_cache()


def rdap_created(domain):
    """免费查域名注册日期：RDAP（IANA bootstrap），不走 query.domains。
    返回 (created_iso, age_days) 或 (None, None)。
    注册日期落盘缓存永久有效；查不到的 7 天后重查（RDAP 免费）。
    """
    domain = root_domain(domain)
    now = int(time.time())
    with _cache_lock:
        ent = _age_cache.get(domain)
    if ent:
        if ent.get("created"):
            return _age_pair(ent["created"])
        if now - int(ent.get("at") or 0) < AGE_UNKNOWN_TTL:
            return None, None

    tld = domain.rsplit(".", 1)[-1].lower() if "." in domain else ""
    bases = _load_rdap_bases().get(tld) or []
    if not bases:
        _remember_age(domain, None)
        return None, None

    url = bases[0] + "/domain/" + urllib.parse.quote(domain)
    data = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={
                "Accept": "application/rdap+json", "User-Agent": _UA})
            with urllib.request.urlopen(req, timeout=12, context=_SSL_CTX) as r:
                data = json.loads(r.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            break   # 404 = 未注册 / 无 RDAP 数据；其他错误也按查不到
        except Exception:
            if attempt < 2:
                time.sleep(0.6 * (attempt + 1))
                continue
            break

    created = None
    for ev in (data or {}).get("events") or []:
        action = str(ev.get("eventAction") or "").lower()
        if action in ("registration", "registered"):
            created = _parse_reg_date(ev.get("eventDate"))
            break

    created_iso = created.isoformat() if created else None
    _remember_age(domain, created_iso)
    if not created_iso:
        return None, None
    return created_iso, (datetime.date.today() - created).days


def _norm_traffic(raw, domain):
    """把 aitdk 老响应（camelCase）和 TabAPI 响应（snake_case）归一成
    {"status","domain","series",...} 的形状。"""
    ov = raw.get("overview") or {}
    rank = ov.get("globalRank", ov.get("global_rank"))
    mv = raw.get("monthlyVisits")
    if mv is None:
        mv = raw.get("monthly_visits")
    series = []
    if isinstance(mv, dict):
        for d, v in sorted(mv.items())[-3:]:
            series.append({"date": str(d), "visits": int(v or 0)})
    elif isinstance(mv, list):
        for x in mv[-3:]:
            if isinstance(x, dict):
                series.append({"date": str(x.get("month") or x.get("date") or ""),
                               "visits": int(x.get("visits") or 0)})
    has_data = any(x["visits"] > 0 for x in series)
    if not series or not has_data:
        return {"status": "none", "domain": domain, "global_rank": rank}
    return {
        "status": "ok",
        "domain": domain,
        "global_rank": rank,
        "latest_visits": series[-1]["visits"],
        "series": series,
        "bounce": _safe_float(ov.get("bounceRate", ov.get("bounce_rate"))),
        "ppv": _safe_float(ov.get("pagePerVisit", ov.get("pages_per_visit"))),
    }


def _remember_traffic(domain, result):
    with _cache_lock:
        _traffic_cache[domain] = {"at": time.time(), "result": result}
    _save_cache()


def traffic_lookup(domain):
    """查 aitdk / TabAPI 拿域名最近月度流量。返回 (result, cost_usd)。
      - dict(含 series)        正常有数据
      - {"status":"none"}       API 明确返回 404 / 无月度数据（真的没收录）
      - {"status":"failed"}     请求异常/超时（这次没查成，前端提示可重试，且不缓存）
    cost_usd 优先取响应的 Credits-Charged 头；没有该头时按 3 个月估。
    """
    # 平台子域名保持完整（myapp.vercel.app），其余取主域名
    plat, _ = platform_of(domain)
    domain = domain.lower().strip() if plat else root_domain(domain)
    with _cache_lock:
        ent = _traffic_cache.get(domain)
    if ent and time.time() - float(ent.get("at") or 0) < TRAFFIC_TTL:
        return ent["result"], 0.0
    if not AITDK_KEY:
        return ({"status": "failed", "domain": domain, "reason": "未设置 AITDK_KEY"},
                0.0)

    url = AITDK_BASE + "/traffic?" + urllib.parse.urlencode({"domain": domain})
    try:
        raw, err, headers = http_get_json(url, bearer=AITDK_KEY, timeout=20, retries=4)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            result = {"status": "none", "domain": domain}
            _remember_traffic(domain, result)   # 404 是确定结论，可缓存
            return result, 0.0
        try:
            body = e.read().decode("utf-8", "ignore")[:160]
        except Exception:
            body = ""
        return ({"status": "failed", "domain": domain,
                 "reason": f"HTTP {e.code}: {body}"}, 0.0)

    if err:
        # 网络/SSL 等瞬时错误，重试后仍失败：不缓存，前端可下轮重试
        return {"status": "failed", "domain": domain, "reason": err}, 0.0

    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    cost = None
    charged = h.get("credits-charged")
    if charged is not None:
        try:
            cost = float(charged) * USD_PER_CREDIT
        except (TypeError, ValueError):
            cost = None

    result = _norm_traffic(raw, domain)
    if cost is None:
        cost = TRAFFIC_USD_FALLBACK if result.get("status") == "ok" else 0.0
    _remember_traffic(domain, result)
    return result, cost


def _safe_float(x):
    try:
        return round(float(x), 2)
    except (TypeError, ValueError):
        return None


def extract_links(tweet):
    """从一条推文对象里提取外链（排除 t.co 自引和 twitter 自身链接）。"""
    urls = []
    entities = tweet.get("entities") or {}
    for u in entities.get("urls", []) or []:
        expanded = u.get("expanded_url") or u.get("url")
        if expanded:
            urls.append(expanded)
    # 兜底：从正文里抓 http 链接
    text = tweet.get("text") or tweet.get("full_text") or ""
    for m in re.findall(r"https?://[^\s]+", text):
        urls.append(m)
    clean = []
    seen_dom = set()
    for u in urls:
        host = urllib.parse.urlparse(u).netloc.lower().split(":")[0]
        if not host:
            continue
        if "twitter.com" in host or "x.com" in host or host == "t.co":
            continue
        # 按"将要展示的域名"去重：平台子域名用完整子域名，否则用主域名。
        # 这样同一条推文里 quote.trade 和 quote.trade/foo 只算一次。
        plat, sub = platform_of(host)
        key = sub if plat else root_domain(host)
        if key in seen_dom:
            continue
        seen_dom.add(key)
        clean.append(u)
    return clean


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # 安静点

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        # 首页
        if parsed.path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except FileNotFoundError:
                self._send_json({"error": "index.html not found"}, 404)
            return

        # 健康检查 / key 状态
        if parsed.path == "/api/status":
            self._send_json({
                "has_key": bool(API_KEY),                 # Twitter 搜索（必需）
                "has_traffic_key": bool(AITDK_KEY),        # 流量（可选）
            })
            return

        # 第一步：只做 X 搜索，立即返回推文骨架（含链接的域名/平台标记，
        # 但不查年龄 / 流量）。年龄和流量由前端逐域名调 /api/enrich 异步补。
        if parsed.path == "/api/search":
            if not API_KEY:
                self._send_json({"error": "no_api_key",
                                 "message": "未设置 AISA_API_KEY"}, 400)
                return
            query = qs.get("query", ["AI agent"])[0]
            min_faves = qs.get("min_faves", ["500"])[0]
            need_links = qs.get("links", ["1"])[0] == "1"
            # 时间窗（天）：只看最近 N 天的推文，默认 90 天（最近3个月）。0=不限
            try:
                days = int(qs.get("days", ["90"])[0])
            except ValueError:
                days = 90

            # 多词短语加引号做精确匹配（"just launched" 比 just AND launched 更准）。
            # 已含引号或包含操作符(filter:/from: 等)的不动。
            qbase = query.strip()
            if (" " in qbase and '"' not in qbase and ":" not in qbase
                    and not qbase.startswith("(")):
                qbase = f'"{qbase}"'
            q = qbase
            if need_links:
                q += " filter:links"
            try:
                mf = int(min_faves)
                if mf > 0:
                    q += f" min_faves:{mf}"
            except ValueError:
                pass
            # 时间下限：since:YYYY-MM-DD，只保留最近 N 天发布的推文
            if days > 0:
                since = (datetime.date.today()
                         - datetime.timedelta(days=days)).isoformat()
                q += f" since:{since}"

            try:
                data, search_cost = aisa_get("/twitter/tweet/advanced_search",
                                             {"query": q, "queryType": "Latest"})
            except urllib.error.HTTPError as e:
                self._send_json({"error": "aisa_http_error", "code": e.code,
                                 "body": e.read().decode("utf-8", "ignore")}, 502)
                return
            except Exception as e:
                msg = str(e)
                # SSL/连接类错误标记为可重试，前端给出友好提示
                retryable = any(k in msg for k in
                                ("SSL", "EOF", "URLError", "timed out",
                                 "Connection", "reset", "TimeoutError"))
                self._send_json({"error": "aisa_error", "message": msg,
                                 "retryable": retryable}, 502)
                return

            tweets = data.get("tweets") or data.get("data") or []
            results = []
            for t in tweets[:25]:
                links = extract_links(t)
                if need_links and not links:
                    continue
                # 灰名单过滤：剔除主流大站/平台官网链接
                cand_links = []
                for link in links:
                    host = urllib.parse.urlparse(link).netloc.split(":")[0]
                    if is_greylisted(host):
                        continue
                    cand_links.append((link, host))
                # 一条推文如果去掉大站后没有候选链接了，整条跳过
                if not cand_links:
                    continue
                author = t.get("author") or {}
                item = {
                    "id": t.get("id") or t.get("id_str"),
                    "text": t.get("text") or t.get("full_text") or "",
                    "created_at": t.get("createdAt") or t.get("created_at"),
                    "likes": t.get("likeCount") or t.get("favorite_count") or 0,
                    "retweets": t.get("retweetCount") or t.get("retweet_count") or 0,
                    "replies": t.get("replyCount") or t.get("reply_count") or 0,
                    "views": t.get("viewCount") or t.get("view_count") or 0,
                    "author_name": author.get("name") or t.get("user", {}).get("name", ""),
                    "author_handle": author.get("userName") or author.get("screen_name")
                                     or t.get("user", {}).get("screen_name", ""),
                    "url": t.get("url") or (f"https://x.com/i/status/{t.get('id')}"),
                    "links": [],
                }
                for link, host in cand_links[:3]:
                    platform, sub = platform_of(host)
                    # 只标识域名/平台，whois 和流量留空，待前端 enrich
                    item["links"].append({
                        "url": link,
                        "host": host,                       # enrich 时用这个查
                        "domain": sub if platform else root_domain(host),
                        "platform": platform,
                        "pending": True,                    # 待补充标记
                    })
                results.append(item)

            self._send_json({"query": q, "count": len(results), "results": results,
                             "cost_usd": search_cost})
            return

        # 第二步：单域名补充年龄 + 流量。前端为每个域名并发调用。
        # 先用免费的 RDAP 查年龄；只有新域名（≤NEW_DOMAIN_DAYS 天）、年龄未知、
        # 平台子域名才查流量 —— 老域名不花钱查流量。
        if parsed.path == "/api/enrich":
            host = qs.get("host", [""])[0].strip()
            if not host:
                self._send_json({"error": "no_host"}, 400)
                return
            # 灰名单兜底：万一大站漏到这里，直接判不合格、不查任何接口
            if is_greylisted(host):
                self._send_json({"host": host, "domain": root_domain(host),
                                 "platform": None, "created": None,
                                 "age_days": None, "age_unreliable": False,
                                 "qualified": False, "greylisted": True,
                                 "traffic": None})
                return
            do_whois = qs.get("whois", ["1"])[0] == "1"
            do_traffic = qs.get("traffic", ["1"])[0] == "1"
            try:
                cap = int(qs.get("max_age_days", ["0"])[0])
            except ValueError:
                cap = 0
            platform, sub = platform_of(host)

            out = {"host": host, "platform": platform,
                   "domain": sub if platform else root_domain(host),
                   "cost_usd": 0.0}

            if platform:
                # 平台子域名：年龄不可信，跳过 RDAP；这类直接查流量（看流量判断新旧）
                out["created"] = None
                out["age_days"] = None
                out["age_unreliable"] = True
                out["qualified"] = True
                lookup_traffic = do_traffic
            else:
                created, age = (None, None)
                if do_whois:
                    created, age = rdap_created(host)
                out["created"] = created
                out["age_days"] = age
                out["age_unreliable"] = (age is None)
                # 合格判定仅作参考；前端负责按当前档位过滤（可随时改档位即时生效）。
                if cap > 0 and age is not None and age > cap:
                    out["qualified"] = False
                else:
                    out["qualified"] = True
                lookup_traffic = do_traffic and (age is None or age <= NEW_DOMAIN_DAYS)

            if lookup_traffic:
                result, cost = traffic_lookup(sub if platform else host)
                out["traffic"] = result
                out["cost_usd"] = cost
            elif do_traffic:
                out["traffic"] = {"status": "skipped"}
            else:
                out["traffic"] = None

            self._send_json(out)
            return

        self._send_json({"error": "not_found"}, 404)


def find_free_port(preferred):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", preferred))
        s.close()
        return preferred
    except OSError:
        s.close()
        s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s2.bind(("127.0.0.1", 0))
        p = s2.getsockname()[1]
        s2.close()
        return p


if __name__ == "__main__":
    port = find_free_port(PORT)
    print("=" * 56)
    print(" Twitter Trend Radar")
    print("=" * 56)
    missing = []
    if not API_KEY:
        missing.append("AISA_API_KEY（Twitter 搜索，必需）")
    if not AITDK_KEY:
        print("ℹ️  未设置 AITDK_API_KEY：新域名的流量数据将不可用（可选）")
    print("ℹ️  域名年龄走免费 RDAP，无需 key")
    if missing:
        print("\n⚠️  缺少必需配置：")
        for m in missing:
            print("    - " + m)
        print("\n  请在同目录创建 .env（参考 .env.example）或设置环境变量后重试。\n")
    print(f"✅ 已启动： http://127.0.0.1:{port}")
    print("   按 Ctrl+C 停止。\n")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
