"""
Web 搜索和提取模块

支持并行搜索和内容提取
"""

import asyncio
import re
import aiohttp
import time
from typing import List, Dict, Tuple, Optional
from urllib.parse import urlparse, unquote, quote

from .config import Config
from .models import WebItem
from .utils import is_blocked_domain, load_cache, save_cache, get_url_hash, source_problem
from .cleaner import ContentCleaner
from . import source_stats
from .source_stats import Timer
from . import local_reader


class TokenBucket:
    """Token Bucket 速率限制器"""

    def __init__(self, rpm: int):
        """
        初始化速率限制器

        Args:
            rpm: 每分钟请求数
        """
        self.rpm = rpm
        self.tokens = rpm
        self.last_update = time.time()
        self.lock = asyncio.Lock()

    async def acquire(self):
        """获取令牌（阻塞直到有令牌可用）"""
        async with self.lock:
            while self.tokens < 1:
                await asyncio.sleep(0.1)
                self._refill()
            self.tokens -= 1

    def _refill(self):
        """补充令牌"""
        now = time.time()
        elapsed = now - self.last_update

        # 每秒补充 rpm/60 个令牌
        self.tokens = min(self.rpm, self.tokens + elapsed * (self.rpm / 60))
        self.last_update = now


def fandom_api_url(url: str) -> Optional[str]:
    """Fandom wiki 页面 → MediaWiki parse API 地址（Jina 抓 fandom 只返回 ~500 字符拦截页）；非 fandom 返回 None"""
    p = urlparse(url)
    host = p.netloc.lower()
    if not (host.endswith(".fandom.com") and p.path.startswith("/wiki/")):
        return None
    title = unquote(p.path[len("/wiki/"):])
    if not title:
        return None
    return (f"{p.scheme or 'https'}://{p.netloc}/api.php?action=parse&format=json&formatversion=2"
            f"&redirects=1&prop=text&disableeditsection=1&page={quote(title, safe='')}")


def fandom_html_to_text(html: str) -> str:
    """parse API 返回的 HTML → 纯文本（去掉导航框、目录、脚注标记）"""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("script, style, .navbox, .toc, #toc, .mw-editsection, sup.reference, .reference"):
        tag.decompose()
    # 只在块级元素处换行，避免句子被链接/加粗拆成多行
    for tag in soup.find_all(["td", "th"]):
        tag.insert_after(" | ")
    for tag in soup.find_all(["p", "li", "tr", "br", "div", "h1", "h2", "h3", "h4", "h5", "dd", "dt", "caption", "figcaption"]):
        tag.insert_after("\n")
    lines = (re.sub(r"[ \t\xa0]+", " ", line).strip(" |") for line in soup.get_text().splitlines())
    return "\n".join(line for line in lines if line)


def fandom_subpages(html: str, title: str, limit: int = 3) -> List[str]:
    """导航页（如 Malbear → Malbear/Alpha、Malbear/Star）里链接到的子页面标题"""
    from bs4 import BeautifulSoup
    prefix = "/wiki/" + quote(title.replace(" ", "_"), safe="/") + "/"
    subs = []
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = a["href"].split("#")[0].split("?")[0]
        if href.startswith(prefix):
            sub = unquote(href[len("/wiki/"):])
            if sub not in subs:
                subs.append(sub)
    return subs[:limit]


def _template(name: str) -> str:
    from pathlib import Path
    return (Path(__file__).resolve().parent.parent / "templates" / name).read_text(encoding="utf-8").strip()


def _read_rec(item, source, ok, seconds, **extra):
    """记一条网页读取事件，带上这条链接是哪种搜索方法 / 哪个关键词搜到的（found_by / found_kw）"""
    source_stats.record("web_read", source, item.url, ok, seconds, found_by=getattr(item, "found_by", ""),
                        found_kw=getattr(item, "found_kw", ""), **extra)


def _gemini_log(kind: str, name: str):
    from pathlib import Path
    log_dir = Path(Config.LOG_DIR or ".") / kind
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / (re.sub(r"[^\w.-]+", "_", name)[:120] + ".log")


async def _ask_gemini(prompt: str, extract: str, max_wait: int, log_file, rnd: int, attempts: int = 0,
                      timeout: float = 0):
    """跑一次 gemini-browser/query.py（9222 上开自己的新 tab，tab 按 targetId 绑定到这个进程，
    出错换新 tab 退避重试 GEMINI_WEB_ATTEMPTS 次）。返回 (result_dict, "") 或 (None, 失败原因)。"""
    import json
    cfg = Config
    timeout = timeout or cfg.GEMINI_SEARCH_TIMEOUT
    payload = {"question": prompt, "cdp_port": cfg.GEMINI_WEB_CDP_PORT, "attempts": attempts or cfg.GEMINI_WEB_ATTEMPTS,
               "extract": extract, "max_wait": max_wait}
    if cfg.GEMINI_MODEL:
        payload["model"] = cfg.GEMINI_MODEL
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            cfg.GEMINI_PYTHON, cfg.GEMINI_QUERY_SCRIPT,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()),
                                          timeout=timeout)
    except asyncio.TimeoutError:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()
        return None, f"超时 {timeout:.0f}s"
    except Exception as e:
        return None, f"启动失败 {e}"
    with open(log_file, "ab") as fh:
        fh.write(f"=== round {rnd}\n".encode() + (err or b""))
    try:
        result = json.loads(out.decode("utf-8", "replace").strip().split("\n")[-1])
    except Exception:
        return None, "输出不是 JSON"
    if result.get("error"):
        if result.get("code") in ("usage_limit", "login", "captcha", "restricted"):
            return None, f"{USAGE_LIMIT}[{result['code']}] " + str(result["error"])[:160]
        return None, str(result["error"])[:200]
    return result, ""


USAGE_LIMIT = "本轮停用: "  # _ask_gemini 失败原因的前缀（额度用完 / 未登录 / 人机验证）：本次运行后面的搜索/读取都不再问 Gemini

# Gemini 说自己打不开链接时，后面常跟一段凭记忆编的"大纲"——这种不能当资料
def _site_name() -> str:
    """DATA_DIR 是 <meta>/<站>/articles 时取 <站>，否则取 DATA_DIR 目录名"""
    import os
    d = (Config.DATA_DIR or "").rstrip("/")
    return os.path.basename(os.path.dirname(d)) if os.path.basename(d) == "articles" else os.path.basename(d) or "seoscout"


def _feishu(message: str):
    """飞书提醒（后台线程发，不阻塞搜索；最多 3 次、间隔 10s）。群号取环境变量 FEISHU_TARGET（建站总控传入），没有就只打日志。"""
    import os, shutil, subprocess, threading
    target = os.getenv("FEISHU_TARGET", "").strip()
    bin_ = shutil.which("openclaw")
    if not target or not bin_:
        print(f"  （没有 FEISHU_TARGET / openclaw，飞书提醒只打日志）{message}")
        return

    def send():
        for i in range(3):
            try:
                if subprocess.run([bin_, "message", "send", "--channel", "feishu", "--target", target, "--message", message],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode == 0:
                    print("  📨 飞书提醒已发送")
                    return
            except Exception:
                pass
            if i < 2:
                time.sleep(10)
        print("  ⚠️ 飞书提醒发送失败（3 次）")

    threading.Thread(target=send, daemon=True).start()


GEMINI_REFUSAL_RE = re.compile(
    r"CANNOT_ACCESS|无法(直接)?(访问|打开|浏览|抓取|获取|读取)|不能(直接)?(访问|打开|浏览)|没有办法(访问|打开)|"
    r"can(no|')t (directly )?(access|browse|open)|unable to (access|browse|open)", re.I)


class Web:
    """Web 搜索和提取（支持并行）"""

    _gemini_off = ""  # Gemini 额度用完的原因；非空后本进程的搜索/读取直接走 Serper / Fandom API / Jina
    _search_fails = 0  # Gemini 搜索连续失败的关键词数（成功清零），到 GEMINI_SEARCH_MAX_CONSEC_FAILS（>0 时）就设 _search_off
    _search_off = ""   # 非空后本进程的搜索直接走 Serper（读取不受影响）
    _google_fails = 0  # Google 直搜页面出错连续次数（成功清零），到 GOOGLE_SEARCH_MAX_CONSEC_FAILS 就设 _google_off
    _google_off = ""   # 非空后本进程不再 Google 直搜（连续出错 / 人机验证暂停次数用完），直接走 Gemini / Serper
    _google_paused_until = 0.0  # 人机验证 / 同意页后暂停到这个时间点；暂停期间关键词原地等，不掉到 Gemini / Serper
    _google_pauses = 0          # 连续暂停次数（Google 直搜成功一次清零），超过 GOOGLE_SEARCH_MAX_PAUSES 才本轮停用

    def __init__(self):
        self.config = Config
        self.cleaner = ContentCleaner()  # 初始化内容清理器
        self._gemini_sem = asyncio.Semaphore(max(1, Config.GEMINI_WEB_CONCURRENCY))
        self._google_sem = asyncio.Semaphore(max(1, Config.GOOGLE_SEARCH_CONCURRENCY))

    async def search_batch(self, keywords: List[str], topic_name: str = '') -> Dict[str, List[WebItem]]:
        """
        并行搜索多个关键词

        Args:
            keywords: 关键词列表
            topic_name: 主题名，用于过滤不相关结果（可选）

        Returns:
            {keyword: [WebItem, ...]}
        """
        print(f"\n🔍 Web 搜索: {len(keywords)} 个关键词")
        if topic_name:
            print(f"   主题名过滤: \"{topic_name}\"")

        # 创建信号量限制并发
        semaphore = asyncio.Semaphore(self.config.WEB_SEARCH_CONCURRENCY)
        order = (["Google 直搜（CDP %d）" % self.config.GOOGLE_SEARCH_CDP_PORT] if self.config.GOOGLE_WEB_SEARCH else []) \
            + (["Gemini 网页端（CDP %d）" % self.config.GEMINI_WEB_CDP_PORT] if self.config.GEMINI_WEB_SEARCH else []) + ["Serper"]
        print(f"   搜索顺序：{' → '.join(order)}，前一种拿不到足够链接再用下一种")

        # 并行搜索（带并发控制）
        t_batch = Timer()
        tasks = [self._search_single(kw, semaphore, topic_name) for kw in keywords]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        source_stats.summarize("web_search", t_batch.s, len(keywords))

        # 构建结果字典
        result_dict = {}
        for keyword, result in zip(keywords, results):
            if isinstance(result, Exception):
                print(f"  ✗ {keyword}: {result}")
                result_dict[keyword] = []
            else:
                result_dict[keyword] = result
                print(f"  ✓ {keyword}: {len(result)} 个页面")

        return result_dict

    async def _search_single(self, keyword: str, semaphore, topic_name: str = '') -> List[WebItem]:
        """
        搜索单个关键词

        Args:
            keyword: 关键词
            semaphore: 并发控制信号量

        Returns:
            WebItem 列表
        """
        if self.config.GOOGLE_WEB_SEARCH:
            items = await self._search_google(keyword)
            if items:
                return items
        if self.config.GEMINI_WEB_SEARCH:
            items = await self._search_gemini(keyword)
            if items:
                return items

        async with semaphore:
            # 添加小延迟避免触发速率限制
            await asyncio.sleep(0.3)

            t = Timer()
            try:
                # 调用 Serper API
                url = "https://google.serper.dev/search"
                headers = {
                    "X-API-KEY": self.config.SERPER_API_KEY,
                    "Content-Type": "application/json"
                }
                payload = {
                    "q": keyword,
                    "num": self.config.WEB_SEARCH_TOP_N
                }

                # 获取搜索阶段代理配置
                proxy_url = self.config.get_proxy_url_for_stage("search")

                async with aiohttp.ClientSession() as session:
                    async with session.post(url, json=payload, headers=headers, timeout=30, proxy=proxy_url) as response:
                        if response.status != 200:
                            raise Exception(f"Serper API 返回错误: {response.status}")

                        data = await response.json()
                        results = data.get("organic", [])

                # 过滤屏蔽域名
                filtered = [
                    r for r in results
                    if not is_blocked_domain(r.get('link', ''), self.config.BLOCKED_DOMAINS)
                ]

                # Web results are NOT filtered by topic_name
                # (only YouTube results are topic-filtered)

                # 转换为 WebItem
                items = []
                for r in filtered[:self.config.WEB_SEARCH_TOP_N]:
                    domain = urlparse(r.get('link', '')).netloc
                    items.append(WebItem(
                        title=r.get('title', ''),
                        url=r.get('link', ''),
                        domain=domain,
                        snippet=r.get('snippet', ''),
                        selected=True,
                        found_by="serper",
                        found_kw=keyword
                    ))

                source_stats.record("web_search", "serper", keyword, bool(items), t.s, links=len(items),
                                    reason="" if items else "Serper 没有可用结果")
                print(f"  🔎 Serper 搜索 {keyword}: {len(items)} 条链接（{t.s:.1f}s）")
                return items

            except Exception as e:
                source_stats.record("web_search", "serper", keyword, False, t.s, reason=str(e)[:200])
                raise Exception(f"搜索失败: {e}")

    async def _search_google(self, keyword: str) -> List[WebItem]:
        """Google 直搜：google-search-browser/query.py 在常驻 Chrome 里开自己的后台 tab 打开 google.com/search，
        抽自然结果链接（排除 BLOCKED_DOMAINS 里的视频平台等，不够就翻第 2 页），页面出错时换新 tab 重试。
        拿到至少 GOOGLE_SEARCH_MIN_LINKS 条才返回，否则返回 [] 交给 Gemini / Serper。
        跳到人机验证 / 同意页：暂停 GOOGLE_SEARCH_COOLDOWN 秒并飞书提醒人工过验证，到点自动重试（期间关键词原地等）；
        连续暂停超过 GOOGLE_SEARCH_MAX_PAUSES 次、或页面连续出错 GOOGLE_SEARCH_MAX_CONSEC_FAILS 次，才本轮停用 Google 直搜。"""
        while True:
            await self._wait_google_pause()
            items, captcha = await self._search_google_once(keyword)
            if not captcha or Web._google_off:
                return items

    async def _wait_google_pause(self):
        while not Web._google_off and time.time() < Web._google_paused_until:
            await asyncio.sleep(min(15.0, max(0.5, Web._google_paused_until - time.time())))

    def _pause_google(self, code: str, reason: str):
        """人机验证 / 同意页：暂停一段时间（并发的多个关键词同时撞上只算一次），飞书提醒人工过验证。"""
        cfg = self.config
        if Web._google_off or time.time() < Web._google_paused_until:
            return
        Web._google_pauses += 1
        if Web._google_pauses > cfg.GOOGLE_SEARCH_MAX_PAUSES:
            Web._google_off = f"本轮停用: [{code}] 连续暂停 {cfg.GOOGLE_SEARCH_MAX_PAUSES} 次后仍是人机验证"
            _feishu(f"seoscout 提醒（{_site_name()}）：Google 直搜连续 {cfg.GOOGLE_SEARCH_MAX_PAUSES} 次暂停后仍跳人机验证"
                    f"（CDP {cfg.GOOGLE_SEARCH_CDP_PORT}），本次运行剩下的搜索改用 Gemini / Serper")
            return
        Web._google_paused_until = time.time() + cfg.GOOGLE_SEARCH_COOLDOWN
        mins = cfg.GOOGLE_SEARCH_COOLDOWN / 60
        print(f"  ⏸️  Google 直搜跳到 [{code}]，暂停 {mins:g} 分钟后自动重试（第 {Web._google_pauses}/{cfg.GOOGLE_SEARCH_MAX_PAUSES} 次）；"
              f"期间关键词原地等，不改用 Serper")
        _feishu(f"seoscout 提醒（{_site_name()}）：Google 直搜跳到人机验证页（CDP {cfg.GOOGLE_SEARCH_CDP_PORT}），"
                f"暂停 {mins:g} 分钟后自动重试（第 {Web._google_pauses}/{cfg.GOOGLE_SEARCH_MAX_PAUSES} 次）。"
                f"请在 {cfg.GOOGLE_SEARCH_CDP_PORT} 的 Chrome 里打开 google.com 搜一下，手动过验证；过了就接着用 Google 直搜")

    async def _search_google_once(self, keyword: str) -> Tuple[List[WebItem], bool]:
        """搜一次；返回 (链接, 是否撞人机验证/同意页)。撞验证时已设暂停，调用方等暂停结束后重试。"""
        import json
        cfg = self.config
        if Web._google_off:
            return [], False
        log_file = _gemini_log("google-search", keyword)
        payload = {"keyword": keyword, "cdp_port": cfg.GOOGLE_SEARCH_CDP_PORT, "pages": cfg.GOOGLE_SEARCH_PAGES,
                   "want": cfg.WEB_SEARCH_TOP_N, "attempts": cfg.GOOGLE_SEARCH_ATTEMPTS,
                   "exclude_domains": sorted(cfg.BLOCKED_DOMAINS)}
        async with self._google_sem:
            if Web._google_off:  # 排队期间已停用
                return [], False
            if time.time() < Web._google_paused_until:  # 排队期间别的关键词撞了验证：回去等暂停结束
                return [], True
            t = Timer()
            reason, page_err, links, captcha = "", False, [], False
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    cfg.GEMINI_PYTHON, cfg.GOOGLE_SEARCH_SCRIPT,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                out, err = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()),
                                                  timeout=cfg.GOOGLE_SEARCH_TIMEOUT)
                with open(log_file, "ab") as fh:
                    fh.write(err or b"")
                result = json.loads(out.decode("utf-8", "replace").strip().split("\n")[-1])
                if result.get("error"):
                    reason = str(result["error"])[:200]
                    if result.get("code") in ("captcha", "consent"):
                        captcha = True
                        self._pause_google(result["code"], reason)
                    else:
                        page_err = True
                else:
                    links = [l for l in result.get("links") or []
                             if not is_blocked_domain(l.get("url", ""), cfg.BLOCKED_DOMAINS)][:cfg.WEB_SEARCH_TOP_N]
                    if len(links) < cfg.GOOGLE_SEARCH_MIN_LINKS:
                        reason = f"排除视频平台等后只有 {len(links)} 条链接"
            except asyncio.TimeoutError:
                if proc and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                reason, page_err = f"超时 {cfg.GOOGLE_SEARCH_TIMEOUT}s", True
            except Exception as e:
                reason, page_err = f"{type(e).__name__}: {e}"[:200], True
        if not reason:
            Web._google_fails = 0
            Web._google_pauses = 0
            items = [WebItem(title=l.get("title") or self._title_from_url(l["url"]), url=l["url"],
                             domain=urlparse(l["url"]).netloc, snippet="", selected=True,
                             found_by="google", found_kw=keyword) for l in links]
            source_stats.record("web_search", "google", keyword, True, t.s, links=len(items))
            print(f"  🌐 Google 直搜 {keyword}: {len(items)} 条链接（{t.s:.1f}s）")
            return items, False
        source_stats.record("web_search", "google", keyword, False, t.s, reason=reason[:200])
        if captcha and not Web._google_off:
            print(f"  ⏸️  Google 直搜撞验证（{t.s:.1f}s），暂停结束后重试: {keyword}")
            return [], True
        print(f"  ↩️  Google 直搜失败（{reason}，{t.s:.1f}s），改用 Gemini/Serper: {keyword} (log {log_file})")
        if page_err:  # 只有页面出错才计入熔断；关键词下全是视频链接不算 Google 坏了
            Web._google_fails += 1
            if Web._google_fails >= cfg.GOOGLE_SEARCH_MAX_CONSEC_FAILS and not Web._google_off:
                Web._google_off = f"本轮停用: Google 直搜连续出错 {Web._google_fails} 次"
        if Web._google_off:
            print(f"  ⛔ Google 直搜{Web._google_off}；后面的关键词直接用 Gemini / Serper")
        return [], False

    async def _search_gemini(self, keyword: str) -> List[WebItem]:
        """Gemini 网页端搜索：让 Gemini 在 Google 搜这个关键词、列出结果链接（gemini-browser/query.py，
        extract=links 读回答里超链接的真实地址）。query.py 每次开自己的新 tab（按 targetId 认领、只关自己的），
        页面出错时自己换新 tab 退避重试；这里再对“链接太少”的回答整轮重问一次。
        拿到至少 GEMINI_SEARCH_MIN_LINKS 条可用链接才返回，否则返回 [] 交给 Serper。"""
        cfg = self.config
        prompt = _template("web-search-gemini.md").replace("{keyword}", keyword)
        log_file = _gemini_log("gemini-search", keyword)
        reason = ""
        t = None
        if Web._search_off:  # 已熔断：不排队、不记失败，直接交给 Serper
            return []
        async with self._gemini_sem:
            t = Timer()  # 从拿到并发名额开始计时，不算排队
            for rnd in range(1, max(1, cfg.GEMINI_SEARCH_ROUNDS) + 1):
                if Web._search_off and rnd == 1:  # 排队期间已熔断：不算一次 Gemini 尝试
                    return []
                if Web._gemini_off or Web._search_off:
                    reason = Web._gemini_off or Web._search_off
                    break
                # 每个关键词总共最多花 GEMINI_SEARCH_BUDGET 秒（12-19：成功的 2785 次里只有 3.4% 超过 600 秒，
                # 失败的词以前 3 轮能耗 15～30 分钟）；剩余不到 60 秒就不再开新一轮，直接交给 Serper
                left = cfg.GEMINI_SEARCH_BUDGET - t.s if cfg.GEMINI_SEARCH_BUDGET > 0 else cfg.GEMINI_SEARCH_TIMEOUT
                if left < 60:
                    reason = f"{reason}；已用 {t.s:.0f}s，超过每词预算 {cfg.GEMINI_SEARCH_BUDGET}s" if reason else f"超过每词预算 {cfg.GEMINI_SEARCH_BUDGET}s"
                    break
                result, reason = await _ask_gemini(prompt, "links", cfg.GEMINI_SEARCH_MAX_WAIT, log_file, rnd,
                                                   cfg.GEMINI_SEARCH_ATTEMPTS,
                                                   timeout=min(cfg.GEMINI_SEARCH_TIMEOUT, left))
                if result is None:
                    if reason.startswith(USAGE_LIMIT):
                        self._disable_gemini(reason)
                    if reason.startswith(("启动失败", USAGE_LIMIT)):
                        break
                    continue
                items, seen = [], set()
                for url in (result.get("answer") or "").split():
                    p = urlparse(url)
                    host = p.netloc.lower()
                    key = url.rstrip("/")
                    if (p.scheme not in ("http", "https") or not host or key in seen
                            or host.endswith(("google.com", "gemini.google.com"))
                            or is_blocked_domain(url, cfg.BLOCKED_DOMAINS)):
                        continue
                    seen.add(key)
                    items.append(WebItem(title=self._title_from_url(url), url=url, domain=host,
                                         snippet="", selected=True, found_by="gemini", found_kw=keyword))
                items = items[:cfg.GEMINI_SEARCH_MAX_LINKS]
                if len(items) >= cfg.GEMINI_SEARCH_MIN_LINKS:
                    Web._search_fails = 0
                    source_stats.record("web_search", "gemini", keyword, True, t.s, links=len(items), rounds=rnd)
                    print(f"  🌐 Gemini 搜索 {keyword}: {len(items)} 条链接（{t.s:.1f}s）")
                    return items
                reason = f"只拿到 {len(items)} 条可用链接"
        source_stats.record("web_search", "gemini", keyword, False, t.s, reason=reason[:200])
        print(f"  ↩️  Gemini 搜索失败（{reason}，{t.s:.1f}s），改用 Serper: {keyword} (log {log_file})")
        Web._search_fails += 1
        if 0 < cfg.GEMINI_SEARCH_MAX_CONSEC_FAILS <= Web._search_fails and not Web._search_off:
            Web._search_off = f"本轮停用: Gemini 搜索连续失败 {Web._search_fails} 次"
            print(f"  ⛔ {Web._search_off}；后面的关键词都直接用 Serper")
        return []

    async def _read_gemini(self, item: WebItem) -> str:
        """Gemini 网页端读链接：提示词 templates/web-read-gemini.md（要求调用浏览工具、整页放进一个 markdown 代码块、
        打不开只回 CANNOT_ACCESS），取回答里的代码块（extract=code；没代码块或只回 CANNOT_ACCESS 时 query.py 换新 tab
        重试）。代码块前的话里出现"无法访问"之类 = 拒答 + 编造，整轮重问；额度用完则本次运行停用 Gemini；
        两轮都不行返回 ""，交给原来的 Fandom API / Jina。"""
        cfg = self.config
        prompt = _template("web-read-gemini.md").replace("{url}", item.url)
        log_file = _gemini_log("gemini-read", item.url.split("://", 1)[-1])
        reason = ""
        t = None
        async with self._gemini_sem:
            t = Timer()
            for rnd in range(1, 3):
                if Web._gemini_off:
                    reason = Web._gemini_off
                    break
                result, reason = await _ask_gemini(prompt, "code", cfg.GEMINI_READ_MAX_WAIT, log_file, rnd)
                if result is None:
                    if reason.startswith(USAGE_LIMIT):
                        self._disable_gemini(reason)
                    if reason.startswith(("启动失败", USAGE_LIMIT)):
                        break
                    continue
                md = (result.get("answer") or "").strip()
                text = result.get("text") or ""
                head = text[:max(0, text.find(md[:40]))] if md[:40] and md[:40] in text else text[:300]
                if GEMINI_REFUSAL_RE.search(head):
                    reason = f"拒答: {head.strip()[:80]!r}"
                    continue
                if len(md) < cfg.GEMINI_READ_MIN_CHARS:
                    reason = f"内容过短 {len(md)} 字符"
                    continue
                if source_problem(md):  # 调用方会丢掉它改用 Fandom API / Jina（行为不变），这里只记成失败
                    _read_rec(item, "gemini", False, t.s, reason=f"内容不可用（{source_problem(md)}）")
                    return md
                _read_rec(item, "gemini", True, t.s, chars=len(md), rounds=rnd)
                print(f"  🌐 Gemini 读取 {len(md)} 字符（{t.s:.1f}s）: {item.url[:80]}")
                return md
        _read_rec(item, "gemini", False, t.s, reason=reason[:200])
        print(f"  ↩️  Gemini 读取失败（{reason}，{t.s:.1f}s），改用 Fandom API / Jina: {item.url[:80]}")
        return ""

    @staticmethod
    def _disable_gemini(reason: str):
        if not Web._gemini_off:
            Web._gemini_off = reason
            print(f"  ⛔ Gemini {reason[:120]}；本次运行后面的搜索/读取都改用 Serper / Fandom API / Jina")

    @staticmethod
    def _title_from_url(url: str) -> str:
        """Gemini 只给链接没有标题：用路径最后一段 + 域名拼一个可读标题（缓存文件名和资料标题用）"""
        p = urlparse(url)
        seg = unquote([s for s in p.path.split("/") if s][-1]) if p.path.strip("/") else ""
        seg = re.sub(r"[_-]+", " ", seg).strip()
        return f"{seg} | {p.netloc}" if seg else p.netloc

    def _log_filtered(self, topic_name: str, items: list, source: str = "web"):
        """记录被过滤掉的条目到日志文件，便于后期审查"""
        import json
        from pathlib import Path

        log_dir = Path(self.config.DATA_DIR) / "out" / "filter_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"filtered_{source}.jsonl"

        entry = {
            "topic_name": topic_name,
            "source": source,
            "filtered_count": len(items),
            "items": [{"title": r.get("title", ""), "link": r.get("link", "")} for r in items]
        }

        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    async def extract_batch(self, items: List[WebItem]) -> List[Tuple[WebItem, str]]:
        """
        并行提取多个页面内容

        Args:
            items: WebItem 列表

        Returns:
            [(item, content), ...]
        """
        print(f"\n📥 Web 提取: {len(items)} 个页面")
        if self.config.GEMINI_WEB_READ:
            print(f"   先用 Gemini 网页端转 markdown（CDP {self.config.GEMINI_WEB_CDP_PORT}），失败再用 Fandom API / Jina" if self.config.GEMINI_READ_FIRST
                  else f"   先用本地读取 / 浏览器渲染 / Fandom API / Jina，都拿不到再问 Gemini 网页端（CDP {self.config.GEMINI_WEB_CDP_PORT}）")

        # 创建信号量和速率限制器
        semaphore = asyncio.Semaphore(self.config.JINA_CONCURRENCY)
        rate_limiter = TokenBucket(self.config.JINA_RPM)

        # 并行提取
        t_batch = Timer()
        tasks = [self._extract_single(item, semaphore, rate_limiter) for item in items]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 统计成功和失败
        success_count = sum(1 for _, content in results if content and not isinstance(content, Exception))
        print(f"  ✓ 成功: {success_count}/{len(items)}")
        source_stats.summarize("web_read", t_batch.s, len(items))

        return results

    async def _extract_single(self, item: WebItem, semaphore, rate_limiter) -> Tuple[WebItem, str]:
        """
        提取单个页面内容（带缓存和重试）

        Args:
            item: WebItem 对象
            semaphore: 并发控制信号量
            rate_limiter: 速率限制器

        Returns:
            (item, content) 元组
        """
        # 12-19：Gemini 网页端读一页平均约 58 秒（失败约 260 秒），本地直抓约 4 秒、抽样 26/30 能读到正文，
        # 所以默认先走本地读取 / 浏览器渲染 / Fandom API / Jina，都拿不到再问 Gemini；GEMINI_READ_FIRST=true 恢复 Gemini 优先
        gem = self.config.GEMINI_WEB_READ
        gem_first = gem and self.config.GEMINI_READ_FIRST
        if gem_first:
            got = await self._read_gemini_cached(item)
            if got:
                return got
        item_, content = await self._extract_chain(item, semaphore, rate_limiter)
        if content or not gem or gem_first:
            return (item_, content)
        return await self._read_gemini_cached(item, check_cache=False) or (item_, content)

    async def _read_gemini_cached(self, item: WebItem, check_cache: bool = True):
        """先查缓存，再让 Gemini 网页端转 markdown；成功返回 (item, content)，失败返回 None"""
        url_hash = get_url_hash(item.url)
        if check_cache:
            cache_data = load_cache(url_hash, "web", title=item.title)
            if cache_data and cache_data.get("content") and not source_problem(cache_data["content"]):
                print(f"  💾 缓存命中: {item.title[:50]}...")
                _read_rec(item, "cache", True, 0, chars=len(cache_data["content"]),
                                    cached_from=cache_data.get("extractor") or "jina/fandom-api（旧缓存未记）")
                return (item, cache_data["content"])
        content = await self._read_gemini(item)
        if content and not source_problem(content):
            cleaned_content = self.cleaner.clean(content)
            save_cache(url_hash, "web", {"title": item.title, "url": item.url, "domain": item.domain,
                                         "content": cleaned_content, "source_type": "web",
                                         "extractor": "gemini-web"}, title=item.title)
            return (item, cleaned_content)
        return None

    async def _extract_chain(self, item: WebItem, semaphore, rate_limiter) -> Tuple[WebItem, str]:
        """缓存 → 本地读取 → 浏览器渲染 → Fandom API / Jina"""
        url_hash = get_url_hash(item.url)
        async with semaphore:
            # 1. 检查缓存
            url_hash = get_url_hash(item.url)
            cache_data = load_cache(url_hash, "web", title=item.title)
            if cache_data and cache_data.get("content") and not source_problem(cache_data["content"]):
                print(f"  💾 缓存命中: {item.title[:50]}...")
                _read_rec(item, "cache", True, 0, chars=len(cache_data["content"]),
                                    cached_from=cache_data.get("extractor") or "jina/fandom-api（旧缓存未记）")
                return (item, cache_data["content"])

            # 2a. 非 fandom 页先用本地代码直接抓网页转正文（与 Jina 同格式）；拿不到或正文不够再走下面原来的 Jina
            if self.config.LOCAL_READER and not fandom_api_url(item.url):
                t = Timer()
                try:
                    content = await asyncio.to_thread(local_reader.read, item.url, self.config.LOCAL_READER_TIMEOUT,
                                                      self.config.get_proxy_url_for_stage("extract"))
                    problem = source_problem(content.split("Markdown Content:\n", 1)[-1])
                except Exception as e:
                    content, problem = "", f"{type(e).__name__}: {str(e)[:100]}"
                if content and not problem:
                    cleaned_content = self.cleaner.clean(content)
                    save_cache(url_hash, "web", {"title": item.title, "url": item.url, "domain": item.domain,
                                                 "content": cleaned_content, "source_type": "web",
                                                 "extractor": "local-reader"}, title=item.title)
                    _read_rec(item, "local-reader", True, t.s, chars=len(cleaned_content))
                    print(f"  📄 本地读取 {len(cleaned_content)} 字符（{t.s:.1f}s）: {item.url[:80]}")
                    return (item, cleaned_content)
                _read_rec(item, "local-reader", False, t.s, reason=problem[:200])
                cfg = self.config
                # 2b. 直接抓拿不到（JS 渲染、拦脚本）：浏览器开本进程自己的 tab 渲染后再取；404/410 死链不浪费浏览器
                if cfg.LOCAL_READER_BROWSER and not re.search(r"HTTP (404|410)\b", problem):
                    print(f"    ↩️  本地读取失败（{problem}，{t.s:.1f}s），改用浏览器渲染: {item.url[:80]}")
                    t = Timer()
                    try:
                        content = await asyncio.to_thread(
                            local_reader.read_rendered, item.url, cfg.LOCAL_READER_BROWSER_SCRIPT,
                            cfg.LOCAL_READER_BROWSER_CDP_PORT, cfg.LOCAL_READER_BROWSER_CONCURRENCY,
                            cfg.LOCAL_READER_BROWSER_TIMEOUT, cfg.LOCAL_READER_BROWSER_MAX_WAIT)
                        problem = source_problem(content.split("Markdown Content:\n", 1)[-1])
                    except Exception as e:
                        content, problem = "", f"{type(e).__name__}: {str(e)[:100]}"
                    if content and not problem:
                        cleaned_content = self.cleaner.clean(content)
                        save_cache(url_hash, "web", {"title": item.title, "url": item.url, "domain": item.domain,
                                                     "content": cleaned_content, "source_type": "web",
                                                     "extractor": "browser-render"}, title=item.title)
                        _read_rec(item, "browser-render", True, t.s,
                                            chars=len(cleaned_content))
                        print(f"  🌐 浏览器渲染读取 {len(cleaned_content)} 字符（{t.s:.1f}s）: {item.url[:80]}")
                        return (item, cleaned_content)
                    _read_rec(item, "browser-render", False, t.s, reason=problem[:200])
                    print(f"    ↩️  浏览器渲染失败（{problem}，{t.s:.1f}s），改用 Jina: {item.url[:80]}")
                else:
                    print(f"    ↩️  本地读取失败（{problem}，{t.s:.1f}s），改用 Jina: {item.url[:80]}")

            # 2. 缓存未命中，提取内容（带重试）；耗时含限速等待和重试
            src = "fandom-api" if fandom_api_url(item.url) else "jina"
            t = Timer()

            def fail(reason):
                _read_rec(item, src, False, t.s, reason=reason[:200])
                return (item, "")

            for attempt in range(self.config.WEB_EXTRACT_RETRIES):
                # 速率限制
                await rate_limiter.acquire()

                try:
                    # fandom 走 MediaWiki API，其余使用 Jina Reader
                    fandom_url = fandom_api_url(item.url)
                    source = "Fandom API" if fandom_url else "Jina"
                    jina_url = fandom_url or f"https://r.jina.ai/{item.url}"
                    headers = {}

                    if self.config.JINA_API_KEY and not fandom_url:
                        headers["Authorization"] = f"Bearer {self.config.JINA_API_KEY}"

                    # 获取提取阶段代理配置
                    proxy_url = self.config.get_proxy_url_for_stage("extract")

                    # trust_env：没有配置 seoscout 代理时沿用系统的 HTTP(S)_PROXY（r.jina.ai 直连会超时）
                    async with aiohttp.ClientSession(trust_env=True) as session:
                        async with session.get(jina_url, headers=headers, timeout=30, proxy=proxy_url) as response:
                            # HTTP 错误处理
                            if response.status != 200:
                                if attempt < self.config.WEB_EXTRACT_RETRIES - 1:
                                    await asyncio.sleep(2 ** attempt)  # 指数退避：2s, 4s, 8s
                                    continue
                                print(f"    ⚠️ {source} HTTP {response.status}（{t.s:.1f}s）: {item.url[:80]}")
                                return fail(f"HTTP {response.status}")

                            if fandom_url:
                                data = await response.json(content_type=None)
                                if "error" in data:
                                    print(f"    ⚠️ Fandom API 错误 {data['error'].get('code')}: {item.url[:80]}")
                                    return fail(f"Fandom API 错误 {data['error'].get('code')}")
                                html = data.get("parse", {}).get("text", "")
                                content = fandom_html_to_text(html)
                                if len(content.strip()) < 500:
                                    # 导航页：正文在子页面，逐个抓取并标注来源
                                    parts = []
                                    for sub in fandom_subpages(html, data.get("parse", {}).get("title", "")):
                                        sub_api = fandom_api_url(f"https://{item.domain}/wiki/{quote(sub, safe='/')}")
                                        async with session.get(sub_api, timeout=30, proxy=proxy_url) as sub_resp:
                                            sub_data = await sub_resp.json(content_type=None)
                                        sub_text = fandom_html_to_text(sub_data.get("parse", {}).get("text", ""))
                                        if sub_text:
                                            parts.append(f"## {sub}\n{sub_text}")
                                    if parts:
                                        content = "\n\n".join(parts)
                            else:
                                content = await response.text()

                            # 拦截页 / 内容过短：重试，仍不行就当抓取失败（不缓存，下次重抓）
                            problem = source_problem(content)
                            if problem:
                                if attempt < self.config.WEB_EXTRACT_RETRIES - 1:
                                    await asyncio.sleep(2 ** attempt)
                                    continue
                                print(f"    ⚠️ {source} {problem}（{t.s:.1f}s）: {item.url[:80]}")
                                return fail(str(problem))

                            # 清理内容（移除导航链接、广告等）
                            cleaned_content = self.cleaner.clean(content)

                            # 3. 保存到缓存
                            save_cache(url_hash, "web", {
                                "title": item.title,
                                "url": item.url,
                                "domain": item.domain,
                                "content": cleaned_content,  # 保存清理后的内容
                                "source_type": "web",
                                "extractor": src
                            }, title=item.title)

                            _read_rec(item, src, True, t.s, chars=len(cleaned_content),
                                                attempts=attempt + 1)
                            print(f"  📄 {source} 读取 {len(cleaned_content)} 字符（{t.s:.1f}s）: {item.url[:80]}")
                            return (item, cleaned_content)

                except Exception as e:
                    if attempt == self.config.WEB_EXTRACT_RETRIES - 1:
                        # 最后一次重试失败，返回空内容
                        print(f"    ⚠️ {source} 提取失败 {type(e).__name__}: {str(e)[:120]} — {item.url[:80]}")
                        return fail(f"{type(e).__name__}: {str(e)[:120]}")
                    await asyncio.sleep(2 ** attempt)  # 指数退避

            return fail("重试用完")

