"""
免费代理池：只给 youtube_transcript_api 抓字幕 / 查字幕用（Serper / Jina 等带 key 的请求不走这里）。

代理来源（并发下载、合并、按 ip:port 去重）：
  - FREE_PROXY_LIST_URL（.env 里配的，ProxyScrape 等一行一个代理的列表）
  - 内置 SOURCES：Geonode API、free-proxy-list.net / sslproxies.org / socks-proxy.net 表格、
    GitHub 上每天更新的聚合列表（TheSpeedX、monosans、proxifly）
  - FREE_PROXY_EXTRA_SOURCES：逗号分隔的额外 URL（纯文本一行一个）
  spys.one / spys.me 有 Cloudflare 人机验证，脚本拿不到，没接。

测活两步，边测边收：
  1. 粗筛：连 YouTube generate_204（FREE_PROXY_TEST_TIMEOUT 秒），连不上的直接丢
  2. 真测：用这个代理真的取一次字幕（TEST_VIDEO），连续两次都拿到才留下（每个请求 FREE_PROXY_TIMEOUT 秒，
     每次取字幕总耗时不超过 3 倍）；socks5 排在前面先测
  留够 FREE_PROXY_KEEP 个或用完 FREE_PROXY_LOAD_BUDGET 秒就停。
用的时候轮流取；失败一次就踢掉（bad），池子空了重新加载（每次运行最多 FREE_PROXY_RELOADS 次）。
"""

import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED

import requests

from .config import Config

TEST_URL = "https://www.youtube.com/generate_204"
TEST_VIDEO = "jNQXAC9IVRw"  # "Me at the zoo"：有人工英文字幕、字幕很短，测活快

# (名字, URL, 格式)；格式：text=一行一个代理，geonode=JSON，fpl=free-proxy-list.net 系的 HTML 表格
SOURCES = [
    ("geonode", "https://proxylist.geonode.com/api/proxy-list?limit=500&page=1&sort_by=lastChecked"
                "&sort_type=desc&protocols=socks5%2Csocks4%2Chttp%2Chttps", "geonode"),
    ("geonode-p2", "https://proxylist.geonode.com/api/proxy-list?limit=500&page=2&sort_by=lastChecked"
                   "&sort_type=desc&protocols=socks5%2Csocks4%2Chttp%2Chttps", "geonode"),
    ("free-proxy-list.net", "https://free-proxy-list.net/", "fpl"),
    ("sslproxies.org", "https://www.sslproxies.org/", "fpl"),
    ("socks-proxy.net", "https://www.socks-proxy.net/", "fpl"),
    ("speedx-socks5", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt", "text:socks5"),
    ("speedx-http", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt", "text:http"),
    ("monosans-socks5", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt", "text:socks5"),
    ("monosans-http", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt", "text:http"),
    ("proxifly-socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks5/data.txt", "text"),
    ("proxifly-http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt", "text"),
]

_PROXY_RE = re.compile(r"^(http|socks4a|socks5h)://(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})$")


class TimeoutSession(requests.Session):
    """给每个请求加默认超时：免费代理经常卡住不回。"""

    def __init__(self, timeout):
        super().__init__()
        self.trust_env = False  # 不叠加系统 HTTP(S)_PROXY
        self._timeout = timeout

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return super().request(*args, **kwargs)


def normalize(line, default_scheme="http"):
    """'1.2.3.4:80' / 'socks5://1.2.3.4:1080' → 'socks5h://1.2.3.4:1080'；不认识的返回 None。"""
    line = line.strip()
    if not line:
        return None
    if "://" not in line:
        line = f"{default_scheme}://{line}"
    scheme, rest = line.split("://", 1)
    scheme = {"https": "http", "socks5": "socks5h", "socks4": "socks4a"}.get(scheme.lower(), scheme.lower())
    p = f"{scheme}://{rest}"
    return p if _PROXY_RE.match(p) else None


def key(proxy):
    return proxy.split("://", 1)[-1]


def parse(text, fmt):
    out = []
    if fmt == "geonode":
        for d in json.loads(text).get("data", []):
            for proto in d.get("protocols") or []:
                out.append(normalize(f"{proto}://{d.get('ip')}:{d.get('port')}"))
    elif fmt == "fpl":
        # free-proxy-list.net 系：<td class='fpl-ip'>1.2.3.4<span class='fpl-port'>:80</span></td><td>HTTP|SOCKS4|...
        for row in re.findall(r"<tr>(.*?)</tr>", text, re.S):
            m = re.search(r"fpl-ip'>([\d.]+)<span[^>]*>:(\d+)<", row)
            if not m:
                continue
            cells = [re.sub(r"<[^>]+>", "", c).strip().upper() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            proto = next((c for c in cells if c in ("HTTP", "SOCKS4", "SOCKS5")), "HTTP")
            out.append(normalize(f"{proto.lower()}://{m.group(1)}:{m.group(2)}"))
    else:
        scheme = fmt.split(":", 1)[1] if ":" in fmt else "http"
        out = [normalize(line, scheme) for line in text.splitlines()]
    return [p for p in out if p]


class FreeProxyPool:
    def __init__(self):
        self._lock = threading.Lock()
        self._good = []
        self._idx = 0
        self._loads = 0
        self._dead = set()  # ip:port

    @staticmethod
    def enabled():
        return bool(Config.FREE_PROXY_LIST_URL) or Config.FREE_PROXY_ENABLED

    @staticmethod
    def sources():
        src = list(SOURCES)
        if Config.FREE_PROXY_LIST_URL:
            src.insert(0, ("FREE_PROXY_LIST_URL", Config.FREE_PROXY_LIST_URL, "text"))
        for i, u in enumerate(x.strip() for x in Config.FREE_PROXY_EXTRA_SOURCES.split(",")):
            if u:
                src.append((f"extra-{i+1}", u, "text"))
        return src

    @staticmethod
    def _fetch_source(src):
        """下载一个来源（走系统代理）；并发下载偶尔会 SSLError / 超时，最多试 3 次。"""
        name, url, fmt = src
        for i in range(3):
            try:
                r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
                r.raise_for_status()
                return parse(r.text, fmt)
            except Exception:
                if i == 2:
                    raise
                time.sleep(2 * (i + 1))

    def _download(self):
        """并发下载所有来源，按 ip:port 去重；不同来源交错排开，免得前面全是同一个列表。"""
        per_src, stats = [], []
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(self._fetch_source, s): s[0] for s in self.sources()}
            for f in as_completed(futs):
                name = futs[f]
                try:
                    lst = f.result()
                    random.shuffle(lst)
                    per_src.append(lst)
                    stats.append(f"{name}={len(lst)}")
                except Exception as e:
                    stats.append(f"{name}=失败({type(e).__name__})")
        seen, out = set(self._dead), []
        for i in range(max((len(x) for x in per_src), default=0)):
            for lst in per_src:
                if i < len(lst) and key(lst[i]) not in seen:
                    seen.add(key(lst[i]))
                    out.append(lst[i])
        # 实测能连上 YouTube 的九成是 socks5，http 基本不行：socks5 先测，时间上限内多测有用的
        rank = {"socks5h": 0, "socks4a": 1, "http": 2}
        out.sort(key=lambda p: rank.get(p.split("://")[0], 3))
        print(f"    📥 免费代理来源：{'，'.join(sorted(stats))}；去重后 {len(out)} 个")
        return out

    @staticmethod
    def _reachable(proxy):
        try:
            r = TimeoutSession(Config.FREE_PROXY_TEST_TIMEOUT).get(TEST_URL, proxies={"http": proxy, "https": proxy})
            return r.status_code == 204
        except Exception:
            return False

    @staticmethod
    def fetch_via(proxy, video_id, timeout=None):
        """用这个代理取一次字幕，返回文本（异常照常抛出）。"""
        from youtube_transcript_api import YouTubeTranscriptApi
        s = TimeoutSession(timeout or Config.FREE_PROXY_TIMEOUT)
        s.proxies.update({"http": proxy, "https": proxy})
        return " ".join(x.text for x in YouTubeTranscriptApi(http_client=s).fetch(video_id))

    @classmethod
    def _transcript_ok(cls, proxy):
        """真的取两次字幕，两次都拿到、且每次总耗时不超过 3 倍单请求超时才算可用
        （一次取字幕要发好几个请求，超时只管单个请求；能取到但要几十秒的代理一样不要）。"""
        limit = Config.FREE_PROXY_TIMEOUT * 3
        for _ in range(2):
            t0 = time.monotonic()
            try:
                if not cls.fetch_via(proxy, TEST_VIDEO):
                    return False
            except Exception:
                return False
            if time.monotonic() - t0 > limit:
                return False
        return True

    def _reload(self):
        """调用方已持锁。粗筛和真测流水线并行：粗筛通过的马上送去真测。"""
        if self._loads >= Config.FREE_PROXY_RELOADS:
            return
        self._loads += 1
        t0 = time.monotonic()
        try:
            cands = self._download()[:Config.FREE_PROXY_TEST_MAX]
        except Exception as e:
            print(f"    ⚠️ 免费代理列表下载失败: {type(e).__name__}: {str(e)[:120]}")
            cands = []
        deadline = t0 + Config.FREE_PROXY_LOAD_BUDGET
        good, n_reach = [], 0
        ex1 = ThreadPoolExecutor(max_workers=200)
        ex2 = ThreadPoolExecutor(max_workers=40)
        f1 = {ex1.submit(self._reachable, p): p for p in cands}
        f2 = {}
        pending = set(f1)
        while pending and len(good) < Config.FREE_PROXY_KEEP and time.monotonic() < deadline:
            done, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for f in done:
                if f in f1:
                    if f.result():
                        n_reach += 1
                        nf = ex2.submit(self._transcript_ok, f1[f])
                        f2[nf] = f1[f]
                        pending.add(nf)
                elif f.result():
                    good.append(f2[f])
                else:
                    self._dead.add(key(f2[f]))
        ex1.shutdown(wait=False, cancel_futures=True)  # 够数或超时就走，不等剩下的
        ex2.shutdown(wait=False, cancel_futures=True)
        good = good[:Config.FREE_PROXY_KEEP]
        self._good, self._idx = good, 0
        stop = "够数" if len(good) >= Config.FREE_PROXY_KEEP else (
            "到时间上限" if time.monotonic() >= deadline else "全部测完")
        print(f"    🧪 免费代理池（第 {self._loads} 次加载）：候选 {len(cands)} 个，连得上 YouTube {n_reach} 个，"
              f"连续两次取到字幕的留 {len(good)} 个（{stop}，{time.monotonic() - t0:.1f}s）")
        if not good:  # 一个都不行，再下载多半也一样：本次运行不再加载，直接直连，免得每个视频都白等
            self._loads = Config.FREE_PROXY_RELOADS
            print("    ⛔ 免费代理没有一个能取到字幕，本次运行字幕接口改回直连")

    def get(self):
        with self._lock:
            if not self._good:
                self._reload()
            if not self._good:
                return None
            p = self._good[self._idx % len(self._good)]
            self._idx += 1
            return p

    def bad(self, proxy):
        with self._lock:
            self._dead.add(key(proxy))
            if proxy in self._good:
                self._good.remove(proxy)


pool = FreeProxyPool()
