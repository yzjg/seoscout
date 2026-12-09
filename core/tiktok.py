"""
TikTok 搜索和字幕提取（访客接口：不登录、不带 Cookie、不用签名参数）

网页版搜索接口（/api/search/*/full）必须登录，所以搜索用 TikTok 给搜索词做的 SEO 落地页
tiktok.com/discover/<slug> 背后的公开接口（和 trends-miner/platforms/tiktok.py 同一套）：
  1. /api/seo/kap/video_list/?keyword=<slug>   该页视频（文案、作者、时长、播放量、字幕列表）；
     页面不存在时返回 status_code 4 / 10003、视频为空；
  2. /api/search/general/preview/?keyword=...   搜索联想词（搜索框弹出的那些词）。
关键词的页优先 → 没有就试联想词的页 → 最后用主题名（游戏名）的页，从中挑：时长合适、带英文字幕、
文案 / 话题标签里含主题名的视频，按与关键词的词重合度、播放量排序。

TIKTOK_BROWSER_SEARCH 开着时，最前面先加一层：在已登录 TikTok 的常驻 Chrome（TIKTOK_BROWSER_CDP_PORTS，每个端口一个账号，按关键词轮换）里
用 tiktok-search-browser/query.py 直接搜关键词（新游戏 / 冷门游戏没有 Discover 页，但搜索能搜到），
同样的筛选；凑够 TIKTOK_MAX_RESULTS 就不再走 Discover，不够或出错再走上面原来的 Discover 流程。
某个账号撞每日搜索上限 / 未登录 / 人机验证 / 连续失败 TIKTOK_BROWSER_MAX_CONSEC_FAILS 次就本轮停用该账号，
所有账号都停用后才本轮停用浏览器搜索。

提取：Discover 接口给的字幕 URL 两天左右就过期，所以提取时重新打开视频页，
从 __UNIVERSAL_DATA_FOR_REHYDRATION__ 里拿最新的 subtitleInfos，下载英文 WebVTT 转成纯文本。
"""

import asyncio
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from .config import Config
from .models import TikTokItem
from .utils import load_cache, save_cache
from . import source_stats
from .source_stats import Timer

SITE = "https://www.tiktok.com"
PARAMS = {"aid": "1988", "app_language": "en", "app_name": "tiktok_web", "region": "US", "language": "en",
          "appId": "1233"}
HEADERS = {"Accept-Language": "en-US,en;q=0.9", "Referer": SITE + "/",
           "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
_REHYDRATION = re.compile(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.S)
_STOP = {"the", "a", "an", "of", "and", "or", "to", "in", "on", "for", "how", "what", "is", "game", "games"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[\W_]+", " ", (s or "").lower()).split())


def _eng_sub(subs: List[Dict]) -> Optional[Dict]:
    """英文字幕优先选非 ASR（作者上传 / 翻译）的，没有再用自动识别的"""
    eng = [s for s in subs or [] if (s.get("LanguageCodeName") or "").lower().startswith("en") and s.get("Url")]
    eng.sort(key=lambda s: s.get("Source") == "ASR")
    return eng[0] if eng else None


def vtt_to_text(vtt: str) -> str:
    """WebVTT → 纯文本：去掉表头、时间轴、序号和标签，相邻重复行只留一行"""
    lines = []
    for line in vtt.splitlines():
        line = line.strip()
        if not line or line.startswith(("WEBVTT", "NOTE", "STYLE", "Kind:", "Language:")) or "-->" in line \
                or line.isdigit():
            continue
        line = re.sub(r"<[^>]+>", "", line).strip()
        if line and (not lines or lines[-1] != line):
            lines.append(line)
    return " ".join(lines)


class TikTok:
    """TikTok 搜索和字幕提取（支持并行）"""

    # 浏览器搜索的本轮状态（所有搜索线程共用）
    _browser_lock = threading.Lock()
    _browser_sem = None
    _browser_off = ""          # 所有账号都停用后的原因
    _port_fails = {}           # 端口 -> 连续失败次数
    _port_off = {}             # 端口 -> 本轮停用原因
    _port_next = 0             # 轮换游标

    def __init__(self):
        self.config = Config

    # ---------- HTTP ----------
    def _get(self, session: requests.Session, url: str, **params) -> requests.Response:
        """GET，网络错误 / 429 / 5xx 退避重试 3 次"""
        last = None
        for attempt in range(3):
            time.sleep(self.config.TIKTOK_DELAY)
            try:
                r = session.get(url, params=params or None, headers=HEADERS, timeout=self.config.TIKTOK_TIMEOUT)
                if r.status_code == 429 or r.status_code >= 500:
                    last = Exception(f"HTTP {r.status_code}")
                else:
                    return r
            except requests.RequestException as e:
                last = e
            time.sleep(2 ** (attempt + 1))
        raise Exception(f"{url.split('?')[0]} 请求失败: {last}")

    def _api(self, session, path, **params) -> Dict:
        r = self._get(session, SITE + path, **{**PARAMS, **params})
        try:
            data = r.json()
        except ValueError:
            raise Exception(f"{path} 返回的不是 JSON（HTTP {r.status_code}）：{r.text[:120]}")
        if not isinstance(data, dict):
            raise Exception(f"{path} 返回异常：{str(data)[:120]}")
        return data

    def _page_videos(self, session, slug: str) -> List[Dict]:
        """一个 Discover 页的前 30 条视频；页面不存在返回 []"""
        d = self._api(session, "/api/seo/kap/video_list/", keyword=slug, offset="0", count="30",
                      pageType="7", trafficType="0")
        if d.get("statusCode") != 0:
            return []
        return d.get("videoList") or []

    def _suggest(self, session, keyword: str) -> List[str]:
        d = self._api(session, "/api/search/general/preview/", keyword=keyword)
        return list(dict.fromkeys(w for w in ((x.get("content") or "").strip() for x in d.get("sug_list") or []) if w))

    def _next_port(self) -> Optional[int]:
        """按关键词轮换下一个还能用的 TikTok 账号端口；都停用了返回 None。"""
        ports = [p for p in self.config.TIKTOK_BROWSER_CDP_PORTS if p not in TikTok._port_off]
        if not ports:
            return None
        port = ports[TikTok._port_next % len(ports)]
        TikTok._port_next += 1
        return port

    @contextlib.contextmanager
    def _port_turn(self, port: int, keyword: str):
        """跨进程排队：拿到这个端口的文件锁才搜，并保证和上一次搜索（任何站）至少隔 TIKTOK_BROWSER_MIN_INTERVAL 秒。"""
        cfg = self.config
        os.makedirs(cfg.TIKTOK_BROWSER_LOCK_DIR, exist_ok=True)
        path = os.path.join(cfg.TIKTOK_BROWSER_LOCK_DIR, f"port-{port}.lock")
        with open(path, "a+") as f:
            t0 = time.monotonic()
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                waited = time.monotonic() - t0
                f.seek(0)
                try:
                    last = float(f.read().strip() or 0)
                except ValueError:
                    last = 0.0
                gap = cfg.TIKTOK_BROWSER_MIN_INTERVAL - (time.time() - last)
                if gap > 0:
                    time.sleep(gap)
                if waited + max(gap, 0) > 30:
                    print(f"    ⏳ TikTok 账号 {port} 排队 {waited + max(gap, 0):.0f}s 后开始搜索: {keyword}")
                yield
            finally:
                f.seek(0); f.truncate(); f.write(str(time.time())); f.flush()
                fcntl.flock(f, fcntl.LOCK_UN)

    def _browser_search(self, keyword: str) -> Optional[List[Dict]]:
        """已登录的常驻 Chrome 里搜关键词，返回视频列表（字段同 Discover）；没开 / 已停用 / 出错返回 None。

        TIKTOK_BROWSER_CDP_PORTS 里每个端口是一个不同的 TikTok 账号，按关键词轮流用；
        某个账号撞每日搜索上限 / 未登录 / 人机验证 / 连续失败到上限，就本轮停用这个账号，同一个关键词马上换下一个账号再搜。
        """
        cfg = self.config
        if not cfg.TIKTOK_BROWSER_SEARCH or TikTok._browser_off:
            return None
        with TikTok._browser_lock:
            if TikTok._browser_sem is None:
                TikTok._browser_sem = threading.Semaphore(max(1, cfg.TIKTOK_BROWSER_CONCURRENCY))
        tried = set()
        while True:
            with TikTok._browser_lock:
                port = self._next_port()
                if port in tried:  # 轮了一圈，剩下的账号这次都失败过
                    port = next((p for p in cfg.TIKTOK_BROWSER_CDP_PORTS
                                 if p not in TikTok._port_off and p not in tried), None)
            if port is None or TikTok._browser_off:
                return None
            tried.add(port)
            payload = json.dumps({"keyword": keyword, "cdp_port": port}, ensure_ascii=False)
            p = None
            with TikTok._browser_sem, self._port_turn(port, keyword):
                if TikTok._browser_off or port in TikTok._port_off:  # 排队期间被停用
                    continue
                t0 = time.monotonic()
                try:
                    p = subprocess.run([sys.executable, cfg.TIKTOK_BROWSER_SCRIPT], input=payload, capture_output=True,
                                       text=True, timeout=cfg.TIKTOK_BROWSER_TIMEOUT)
                    out = json.loads((p.stdout or "").strip().splitlines()[-1]) if (p.stdout or "").strip() else {}
                except subprocess.TimeoutExpired:
                    out = {"error": f"超时 {cfg.TIKTOK_BROWSER_TIMEOUT}s"}
                except Exception as e:
                    out = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
            dt = time.monotonic() - t0
            if "items" in out:
                with TikTok._browser_lock:
                    TikTok._port_fails[port] = 0
                print(f"    🌐 TikTok 浏览器搜索 {keyword}（{port}）: {len(out['items'])} 个视频（{dt:.1f}s）")
                return out["items"]
            err = out.get("error") or f"query.py 没有输出（退出码 {p.returncode if p else '?'}）"
            with TikTok._browser_lock:
                TikTok._port_fails[port] = TikTok._port_fails.get(port, 0) + 1
                if port not in TikTok._port_off and (
                        out.get("code") in ("login", "captcha") or "maximum number of searched" in err
                        or TikTok._port_fails[port] >= cfg.TIKTOK_BROWSER_MAX_CONSEC_FAILS):
                    TikTok._port_off[port] = err
                    left = [x for x in cfg.TIKTOK_BROWSER_CDP_PORTS if x not in TikTok._port_off]
                    print(f"  ⛔ 本轮停用 TikTok 账号 {port}: {err}；" + (f"改用 {left}" if left else "没有可用账号了"))
                    if not left and not TikTok._browser_off:
                        TikTok._browser_off = "本轮停用 TikTok 浏览器搜索: " + "；".join(
                            f"{k}: {v}" for k, v in TikTok._port_off.items())
                        print(f"  ⛔ {TikTok._browser_off}；剩下的关键词只走 Discover 页")
            print(f"    ↩️  TikTok 浏览器搜索失败（{port}: {err}，{dt:.1f}s）: {keyword}")
            with TikTok._browser_lock:
                more = [x for x in cfg.TIKTOK_BROWSER_CDP_PORTS if x not in TikTok._port_off and x not in tried]
            if not more:
                print(f"    ↩️  改用 Discover 页: {keyword}")
                return None

    # ---------- 搜索 ----------
    @staticmethod
    def _text_of(v: Dict) -> str:
        tags = " ".join(x.get("hashtagName") or "" for x in v.get("textExtra") or [])
        return f"{v.get('desc') or ''} {tags}"

    def _topic_ok(self, v: Dict, topic_name: str) -> bool:
        if not topic_name:
            return True
        text = _norm(self._text_of(v))
        topic = _norm(topic_name)
        forms = {topic, topic.replace(" ", "")}
        if topic.startswith("the "):          # "The District Games" 也认 "district games"
            forms |= {topic[4:], topic[4:].replace(" ", "")}
        squashed = text.replace(" ", "")
        if any(f in text for f in forms if " " in f) or any(f in squashed for f in forms if " " not in f):
            return True
        # 主题名每个词都在文案里出现也算（"LEGO Odyssey" 认 "LEGO Fortnite Odyssey"）
        words = [w for w in topic.split() if w != "the"]
        return len(words) > 1 and set(words) <= set(text.split())

    def _usable(self, v: Dict) -> bool:
        vid = v.get("video") or {}
        dur = vid.get("duration") or 0
        return (self.config.TIKTOK_MIN_DURATION <= dur <= self.config.TIKTOK_MAX_DURATION
                and _eng_sub(vid.get("subtitleInfos")) is not None)

    def _search_sync(self, keyword: str, topic_name: str) -> List[TikTokItem]:
        session = requests.Session()
        want = self.config.TIKTOK_MAX_RESULTS
        kw_words = {w for w in _norm(keyword).split() if w not in _STOP} - set(_norm(topic_name).split())

        tried, picked, seen = [], [], set()

        # 先在已登录的浏览器里直接搜关键词，筛选与 Discover 页相同
        bv = self._browser_search(keyword)
        for v in bv or []:
            vid_id = v.get("id")
            if not vid_id or vid_id in seen or not self._usable(v) or not self._topic_ok(v, topic_name):
                continue
            seen.add(vid_id)
            picked.append((v, f"{SITE}/search/video?q={quote(keyword)}"))
        if bv is not None and len(picked) < want:
            print(f"    🌐 浏览器搜到可用视频 {len(picked)}/{want}，再走 Discover 页补: {keyword}")

        def scan(slug):
            if not slug or slug in tried:
                return
            tried.append(slug)
            for v in self._page_videos(session, slug):
                vid_id = v.get("id")
                if not vid_id or vid_id in seen or not self._usable(v):
                    continue
                if not self._topic_ok(v, topic_name):
                    continue
                seen.add(vid_id)
                picked.append((v, f"{SITE}/discover/{slug}"))

        if len(picked) < want:
            scan(_slug(keyword))
        if len(picked) < want:
            for s in self._suggest(session, keyword)[:self.config.TIKTOK_SUGGESTIONS]:
                scan(_slug(s))
                if len(picked) >= want:
                    break
        if len(picked) < want and topic_name:
            scan(_slug(topic_name))

        def score(pair):
            v, _ = pair
            text = set(_norm(self._text_of(v)).split())
            return (len(kw_words & text), (v.get("stats") or {}).get("playCount") or 0)

        picked.sort(key=score, reverse=True)
        items = []
        for v, found_on in picked[:want]:
            author = (v.get("author") or {}).get("uniqueId") or "_"
            items.append(TikTokItem(
                title=re.sub(r"\s+", " ", v.get("desc") or "").strip()[:200],
                url=f"{SITE}/@{author}/video/{v['id']}",
                video_id=str(v["id"]),
                author=author,
                duration_seconds=int((v.get("video") or {}).get("duration") or 0),
                view_count=int((v.get("stats") or {}).get("playCount") or 0),
                found_on=found_on,
            ))
        if not items:
            print(f"    ⚠️ TikTok 没有合适的视频（{'浏览器搜索 + ' if bv is not None else ''}试过 Discover 页: {', '.join(tried)}）")
        return items

    async def search_batch(self, keywords: List[str], topic_name: str = '') -> Dict[str, List[TikTokItem]]:
        """
        并行搜索多个关键词。只返回搜索成功的关键词（没找到合适视频的是空列表）；
        请求出错的关键词不在结果里，下次运行会重搜。
        """
        print(f"\n🔍 TikTok 搜索: {len(keywords)} 个关键词")
        semaphore = asyncio.Semaphore(self.config.TIKTOK_SEARCH_WORKERS)

        async def one(keyword):
            async with semaphore:
                try:
                    return keyword, await asyncio.to_thread(self._search_sync, keyword, topic_name), None
                except Exception as e:
                    return keyword, [], e

        result = {}
        done = 0
        for coro in asyncio.as_completed([one(k) for k in keywords]):
            keyword, items, err = await coro
            done += 1
            if err:
                print(f"  ✗ [{done}/{len(keywords)}] TikTok {keyword}: {err}")
                continue
            print(f"  ✓ [{done}/{len(keywords)}] TikTok {keyword}: {len(items)} 个视频")
            result[keyword] = items
        return result

    # ---------- 提取 ----------
    def _transcript_sync(self, item: TikTokItem) -> str:
        session = requests.Session()
        r = self._get(session, item.url)
        m = _REHYDRATION.search(r.text)
        if not m:
            raise Exception(f"视频页没有数据（HTTP {r.status_code}）")
        scope = json.loads(m.group(1)).get("__DEFAULT_SCOPE__", {})
        detail = scope.get("webapp.video-detail") or {}
        it = (detail.get("itemInfo") or {}).get("itemStruct") or {}
        if not it:
            raise Exception(f"视频不可用（statusCode {detail.get('statusCode')}）")
        sub = _eng_sub((it.get("video") or {}).get("subtitleInfos"))
        if not sub:
            return ""
        vtt = self._get(session, sub["Url"])
        if vtt.status_code != 200:
            raise Exception(f"字幕下载 HTTP {vtt.status_code}")
        text = vtt_to_text(vtt.text)
        if not text:
            return ""
        caption = re.sub(r"\s+", " ", it.get("desc") or "").strip()
        return f"TikTok caption: {caption}\n\nTranscript: {text}" if caption else text

    async def _extract_single(self, item: TikTokItem, semaphore) -> Tuple[TikTokItem, str]:
        async with semaphore:
            cache = load_cache(item.video_id, "tiktok", title=item.title[:60])
            if cache and cache.get("content"):
                print(f"  💾 缓存命中: {item.title[:50]}...")
                source_stats.record("tt_transcript", "cache", item.video_id, True, 0, chars=len(cache["content"]))
                return item, cache["content"]
            t = Timer()
            try:
                content = await asyncio.to_thread(self._transcript_sync, item)
                reason = "" if content else "视频没有英文字幕"
            except Exception as e:
                content, reason = "", f"{type(e).__name__}: {str(e)[:120]}"
            source_stats.record("tt_transcript", "tiktok-page", item.video_id, bool(content), t.s,
                                chars=len(content) if content else None, reason=reason)
            if content:
                save_cache(item.video_id, "tiktok", {
                    "title": item.title, "url": item.url, "video_id": item.video_id,
                    "content": content, "source_type": "tiktok", "transcript_source": "tiktok-webvtt",
                }, title=item.title[:60])
                print(f"    ✓ TikTok {item.video_id}: 字幕 {len(content)} 字（{t.s:.1f}s）")
            else:
                print(f"    ✗ TikTok {item.video_id}: {reason}")
            return item, content

    async def extract_batch(self, items: List[TikTokItem]) -> List[Tuple[TikTokItem, str]]:
        print(f"\n📥 TikTok 提取: {len(items)} 个视频")
        if not items:
            return []
        semaphore = asyncio.Semaphore(self.config.TIKTOK_EXTRACT_WORKERS)
        t = Timer()
        results = await asyncio.gather(*[self._extract_single(i, semaphore) for i in items])
        source_stats.summarize("tt_transcript", t.s, len(items))
        print(f"  ✓ 成功: {sum(1 for _, c in results if c)}/{len(items)}")
        return list(results)
