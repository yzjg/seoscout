"""
免费代理池：只给 youtube_transcript_api 抓字幕用（Serper / Jina 等带 key 的请求不走这里）。

FREE_PROXY_LIST_URL 返回一行一个代理（如 ProxyScrape：http://1.2.3.4:8080 / socks5://...）。
首次用到时下载列表，留 http 和 socks5（转成 socks5h，域名由代理解析；实测 http 免费代理基本连不上 YouTube，
能用的主要是 socks5），并发测哪些能连上 YouTube，留下前 FREE_PROXY_KEEP 个；
抓字幕时轮流取用，失败的踢掉；池子空了重新下载（每次运行最多 FREE_PROXY_RELOADS 次）。
"""

import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from .config import Config

TEST_URL = "https://www.youtube.com/generate_204"


class TimeoutSession(requests.Session):
    """给每个请求加默认超时：免费代理经常卡住不回。"""

    def __init__(self, timeout):
        super().__init__()
        self.trust_env = False  # 不叠加系统 HTTP(S)_PROXY
        self._timeout = timeout

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return super().request(*args, **kwargs)


class FreeProxyPool:
    def __init__(self):
        self._lock = threading.Lock()
        self._good = []
        self._idx = 0
        self._loads = 0
        self._dead = set()

    @staticmethod
    def enabled():
        return bool(Config.FREE_PROXY_LIST_URL)

    def _download(self):
        r = requests.get(Config.FREE_PROXY_LIST_URL, timeout=20)
        r.raise_for_status()
        out = []
        for line in r.text.splitlines():
            line = line.strip()
            if not line:
                continue
            if "://" not in line:
                line = "http://" + line
            if line.startswith("socks5://"):
                line = "socks5h://" + line[len("socks5://"):]
            if re.match(r"^(http|socks5h)://[\w.-]+:\d+$", line) and line not in self._dead:
                out.append(line)
        return out

    @staticmethod
    def _alive(proxy):
        try:
            s = TimeoutSession(Config.FREE_PROXY_TEST_TIMEOUT)
            r = s.get(TEST_URL, proxies={"http": proxy, "https": proxy})
            return r.status_code == 204
        except Exception:
            return False

    def _reload(self):
        """调用方已持锁。"""
        if self._loads >= Config.FREE_PROXY_RELOADS:
            return
        self._loads += 1
        t0 = time.monotonic()
        try:
            cands = self._download()
        except Exception as e:
            print(f"    ⚠️ 免费代理列表下载失败: {type(e).__name__}: {str(e)[:120]}")
            return
        random.shuffle(cands)
        cands = cands[:Config.FREE_PROXY_TEST_MAX]
        good = []
        ex = ThreadPoolExecutor(max_workers=50)
        futs = {ex.submit(self._alive, p): p for p in cands}
        for f in as_completed(futs):
            if f.result():
                good.append(futs[f])
                if len(good) >= Config.FREE_PROXY_KEEP:
                    break
        ex.shutdown(wait=False, cancel_futures=True)  # 够数就走，不等剩下的测试
        self._good, self._idx = good, 0
        print(f"    🧪 免费代理池（第 {self._loads} 次加载）：测了 {len(cands)} 个 http/socks5 代理，"
              f"能连上 YouTube 的留 {len(good)} 个（{time.monotonic() - t0:.1f}s）")
        if not good:  # 一个都测不通，再下载多半也一样：本次运行不再加载，直接直连，免得每个视频都白等
            self._loads = Config.FREE_PROXY_RELOADS
            print("    ⛔ 免费代理一个都连不上 YouTube，本次运行字幕接口改回直连")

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
            self._dead.add(proxy)
            if proxy in self._good:
                self._good.remove(proxy)


pool = FreeProxyPool()
