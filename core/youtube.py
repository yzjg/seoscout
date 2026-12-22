"""
YouTube 搜索和提取模块

支持并行搜索和字幕提取
"""

import asyncio
import os
import subprocess
import json
import re
import threading
from typing import List, Dict, Tuple
from youtube_transcript_api import YouTubeTranscriptApi
import requests

from .config import Config
from .models import YouTubeItem
from .utils import format_duration, load_cache, save_cache
from . import source_stats
from .source_stats import Timer
from .free_proxy import pool as free_proxy_pool, TimeoutSession
from . import yt_proxy


class YouTube:
    """YouTube 搜索和提取（支持并行）"""

    _gemini_sem = None  # 转写并发名额（GEMINI_TRANSCRIPT_CONCURRENCY），第一次转写时按配置创建
    _gemini_fails = 0  # Gemini 转写连续失败次数（成功清零），到 GEMINI_TRANSCRIPT_MAX_CONSEC_FAILS 就设 _gemini_off
    _gemini_off = ""   # 非空后本进程剩下的视频不再问 Gemini，直接走字幕接口
    # 字幕接口熔断，"list"=查有没有字幕、"fetch"=取字幕正文，分开算（实测 list 常常能通而 fetch 被封）
    _api_blocks = {"list": 0, "fetch": 0}  # 连续被封的视频数（订阅节点/免费代理/直连全走完仍是封禁类错误才算；连得通就清零）
    _api_off = {"list": "", "fetch": ""}   # 非空后本进程剩下的视频不再调这一步（查字幕按"有"处理，取字幕直接返回空）
    _api_lock = threading.Lock()
    # 出口 IP 被封/连接被掐：换节点也大概率一样
    BLOCK_ERRORS = ("RequestBlocked", "IpBlocked", "SSLError", "ProxyError", "ConnectionError")

    def _api_ok(self, kind: str):
        with YouTube._api_lock:
            YouTube._api_blocks[kind] = 0

    def _api_blocked(self, kind: str, video_id: str, name: str):
        limit = self.config.YT_API_MAX_CONSEC_BLOCKS
        with YouTube._api_lock:
            YouTube._api_blocks[kind] += 1
            if limit <= 0 or YouTube._api_off[kind] or YouTube._api_blocks[kind] < limit:
                return
            what = "查字幕" if kind == "list" else "取字幕"
            YouTube._api_off[kind] = f"字幕接口{what}连续 {YouTube._api_blocks[kind]} 个视频被封（最后一个 {video_id}: {name}）"
        tail = "剩下的视频按有字幕处理" if kind == "list" else "剩下的视频只靠 Gemini 转写"
        print(f"  ⛔ {YouTube._api_off[kind]}；本轮不再{what}，{tail}")

    def __init__(self):
        self.config = Config
        self._via = {}  # video_id -> 字幕接口这次走的代理（写进来源统计）
        self._captions = {}  # video_id -> 查字幕结果（关键词重试时不重复查）

    async def search_batch(self, keywords: List[str], topic_name: str = '') -> Dict[str, List[YouTubeItem]]:
        """
        并行搜索多个关键词（带实时进度反馈）

        Args:
            keywords: 关键词列表
            topic_name: 主题名，用于过滤不相关视频（可选）

        Returns:
            {keyword: [YouTubeItem, ...]}
        """
        print(f"\n🔍 YouTube 搜索: {len(keywords)} 个关键词")
        if topic_name:
            print(f"   主题名过滤: \"{topic_name}\"")

        # 创建信号量限制并发数
        semaphore = asyncio.Semaphore(self.config.YOUTUBE_SEARCH_WORKERS)

        # 包装函数：搜索并返回 (keyword, result, error, retry_count)
        async def search_and_tag(keyword: str, index: int, total: int):
            retry_count = 0
            async with semaphore:
                # 开始搜索时立即打印
                print(f"  🔄 [{index}/{total}] 开始搜索: {keyword}")

                for attempt in range(self.config.YOUTUBE_RETRIES):
                    try:
                        # 使用 yt-dlp 搜索（传入 topic_name 优化查询）
                        videos = await self._ytdlp_search(keyword, topic_name=topic_name)

                        # 过滤时长
                        filtered = self._filter_by_duration(videos)

                        # 按主题名过滤
                        if topic_name:
                            filtered = self._filter_by_topic(filtered, topic_name)

                        # 查字幕：没字幕的换下一个有字幕的
                        filtered = await self._keep_captioned(keyword, filtered)

                        # 转换为 YouTubeItem
                        items = [self._to_item(v) for v in filtered]

                        return (keyword, items, None, retry_count)

                    except Exception as e:
                        retry_count = attempt + 1
                        if attempt == self.config.YOUTUBE_RETRIES - 1:
                            return (keyword, [], e, retry_count)
                        await asyncio.sleep(2 ** attempt)

        # 创建所有任务
        tasks = [search_and_tag(kw, i+1, len(keywords)) for i, kw in enumerate(keywords)]

        # 实时处理完成的任务
        result_dict = {}
        completed = 0
        total = len(keywords)

        for coro in asyncio.as_completed(tasks):
            keyword, result, error, retry_count = await coro
            completed += 1

            if error:
                retry_info = f" (重试 {retry_count} 次)" if retry_count > 0 else ""
                print(f"  ✗ [{completed}/{total}] {keyword}: {error}{retry_info}")
                result_dict[keyword] = []
            else:
                retry_info = f" (重试 {retry_count} 次)" if retry_count > 0 else ""
                print(f"  ✓ [{completed}/{total}] {keyword}: {len(result)} 个视频{retry_info}")
                result_dict[keyword] = result

        return result_dict

    async def _search_single(self, keyword: str, semaphore, topic_name: str = '') -> List[YouTubeItem]:
        """
        搜索单个关键词

        Args:
            keyword: 关键词
            semaphore: 并发控制信号量
            topic_name: 主题名，用于过滤不相关视频

        Returns:
            YouTubeItem 列表
        """
        async with semaphore:
            for attempt in range(self.config.YOUTUBE_RETRIES):
                try:
                    # 使用 yt-dlp 搜索（传入 topic_name 优化查询）
                    videos = await self._ytdlp_search(keyword, topic_name=topic_name)

                    # 过滤时长
                    filtered = self._filter_by_duration(videos)

                    # 按主题名过滤
                    if topic_name:
                        filtered = self._filter_by_topic(filtered, topic_name)

                    filtered = await self._keep_captioned(keyword, filtered)

                    # 转换为 YouTubeItem
                    items = [self._to_item(v) for v in filtered]

                    return items

                except Exception as e:
                    if attempt == self.config.YOUTUBE_RETRIES - 1:
                        raise Exception(f"搜索失败: {e}")
                    await asyncio.sleep(2 ** attempt)

    async def _ytdlp_search(self, keyword: str, topic_name: str = '') -> List[Dict]:
        """
        使用 yt-dlp 搜索视频

        Args:
            keyword: 关键词
            topic_name: 主题名（可选，用于优化搜索查询）

        Returns:
            视频信息列表
        """
        # 搜索策略：连写优先 → 大写+引号回退
        # 例如 "all firing best characters" → "Allfiring best characters"（连写）
        # 如果连写无结果 → '"All Firing" best characters'（大写+引号）
        search_keyword = keyword
        fallback_keyword = None
        if topic_name:
            import re
            topic_lower = topic_name.lower()
            topic_nospace = topic_name.replace(' ', '')
            # 连写形式：Allfiring
            topic_nospace_cased = topic_nospace[:1].upper() + topic_nospace[1:].lower()
            if topic_lower in keyword.lower():
                # 大写+引号形式作为 fallback："All Firing"
                topic_title_cased = topic_name.title()
                fallback_keyword = re.sub(
                    re.escape(topic_name),
                    f'"{topic_title_cased}"',
                    keyword,
                    flags=re.IGNORECASE
                )
                # 主搜索用连写形式
                search_keyword = re.sub(
                    re.escape(topic_name),
                    topic_nospace_cased,
                    keyword,
                    flags=re.IGNORECASE
                )

        search_query = f"ytsearch{self.config.YOUTUBE_INITIAL_RESULTS}:{search_keyword}"

        # 构建命令
        cmd = [
            "yt-dlp",
            search_query,
            "--skip-download",
            "--dump-json",
            "--no-warnings",
            "--ignore-errors",
            "--flat-playlist",  # 只获取基本信息，不获取格式列表（减少 98% 数据量）
        ]

        # 添加代理（搜索阶段）
        proxy_url = self.config.get_proxy_url_for_stage("search")
        if proxy_url:
            cmd.extend(["--proxy", proxy_url])

        # 执行命令
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.config.YOUTUBE_TIMEOUT
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise Exception("搜索超时")

        # 解析结果
        videos = []
        for line in stdout.decode().strip().split('\n'):
            if line:
                try:
                    data = json.loads(line)
                    videos.append({
                        'title': data.get('title', ''),
                        'video_id': data.get('id', ''),
                        'url': f"https://www.youtube.com/watch?v={data.get('id', '')}",
                        'channel': data.get('uploader', ''),
                        'duration': data.get('duration_string', ''),
                        'duration_seconds': data.get('duration', 0),
                        'view_count': data.get('view_count', 0)
                    })
                except json.JSONDecodeError:
                    continue

        if not videos:
            # 连写搜索无结果时，回退到大写+引号搜索
            if fallback_keyword and fallback_keyword != search_keyword:
                print(f"    🔄 连写搜索无结果，回退大写+引号: \"{fallback_keyword}\"")
                return await self._ytdlp_search(fallback_keyword, topic_name='')
            raise Exception("未找到任何视频")

        return videos

    def _duration_seconds(self, video: Dict) -> float:
        duration = video.get('duration_seconds')
        if duration is None:
            return float('inf')
        return duration

    def _filter_by_duration(self, videos: List[Dict]) -> List[Dict]:
        """
        根据时长过滤视频

        Args:
            videos: 视频列表

        Returns:
            过滤后的视频列表
        """
        if not videos:
            return []

        # 过滤掉超过最大时长的视频
        filtered = [
            v for v in videos
            if self._duration_seconds(v) <= self.config.YOUTUBE_MAX_DURATION
        ]

        # 如果过滤后有视频，返回所有过滤后的视频（不限制数量）
        if filtered:
            return filtered

        # 如果所有视频都超时长，返回时长最短的 1 个
        sorted_by_duration = sorted(
            videos,
            key=self._duration_seconds
        )
        return sorted_by_duration[:1]

    def _filter_by_topic(self, videos: List[Dict], topic_name: str) -> List[Dict]:
        """
        按主题名过滤视频标题，不相关的视频直接丢弃

        Args:
            videos: 视频列表
            topic_name: 主题名（如 "All Firing"）

        Returns:
            过滤后的视频列表
        """
        if not topic_name or not videos:
            return videos

        # 标点当空格处理："BEAR (Alpha)" 要能匹配 "Roblox Bear Alpha Animation"、"BEAR (ALPHA)"
        def _norm(s: str) -> str:
            return ' '.join(re.sub(r'[\W_]+', ' ', s.lower()).split())

        topic_lower = _norm(topic_name)
        topic_nospace = topic_lower.replace(' ', '')
        topic_words = {w for w in topic_lower.split() if w != 'the'}
        kept = []
        filtered_out = []

        for v in videos:
            title = v.get('title', '')
            title_lower = _norm(title)
            # 主题名每个词都在标题里出现也算，不要求连续（"LEGO Odyssey" 认 "LEGO Fortnite Odyssey ..."）
            if (topic_lower in title_lower or topic_nospace in title_lower
                    or (len(topic_words) > 1 and topic_words <= set(title_lower.split()))):
                kept.append(v)
            else:
                filtered_out.append(v)
                print(f"    🗑️ 过滤: \"{title[:60]}\" (不含 \"{topic_name}\")")

        if not kept:
            print(f"    ⚠️ 所有视频均不含 \"{topic_name}\"，无相关视频")

        # 记录被过滤掉的视频到日志文件
        if filtered_out:
            self._log_filtered(topic_name, filtered_out, source="youtube")

        if not kept:
            return []

        return kept

    def _log_filtered(self, topic_name: str, items: list, source: str = "unknown"):
        """记录被过滤掉的条目到日志文件，便于后期审查"""
        import os
        from pathlib import Path

        log_dir = Path(Config.DATA_DIR) / "out" / "filter_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"filtered_{source}.jsonl"

        entry = {
            "topic_name": topic_name,
            "source": source,
            "filtered_count": len(items),
            "items": [{"title": v.get("title", ""), "url": v.get("url", "")} for v in items]
        }

        with open(log_file, "a", encoding="utf-8") as f:
            import json
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _to_item(self, video: Dict) -> YouTubeItem:
        """
        转换为 YouTubeItem

        Args:
            video: 视频信息字典

        Returns:
            YouTubeItem 对象
        """
        return YouTubeItem(
            title=video.get('title', ''),
            url=video.get('url', ''),
            video_id=video.get('video_id', ''),
            channel=video.get('channel', ''),
            duration=video.get('duration', ''),
            duration_seconds=video.get('duration_seconds', 0),
            view_count=video.get('view_count', 0),
            selected=True
        )

    async def extract_batch(self, items: List[YouTubeItem]) -> List[Tuple[YouTubeItem, str]]:
        """
        并行提取多个视频字幕

        Args:
            items: YouTubeItem 列表

        Returns:
            [(item, content), ...]
        """
        print(f"\n📥 YouTube 提取: {len(items)} 个视频")

        # 创建信号量限制并发数
        semaphore = asyncio.Semaphore(self.config.YOUTUBE_EXTRACT_WORKERS)

        # 并行提取
        t_batch = Timer()
        tasks = [self._extract_single(item, semaphore) for item in items]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        source_stats.summarize("yt_transcript", t_batch.s, len(items))

        # 统计成功和失败
        success_count = sum(1 for _, content in results if content and not isinstance(content, Exception))
        failed_count = len(items) - success_count

        print(f"  ✓ 成功: {success_count}/{len(items)}")

        # 显示失败统计
        if failed_count > 0:
            print(f"  ✗ 失败: {failed_count}/{len(items)}")
            failed_items = [(item, content) for item, content in results if not content or isinstance(content, Exception)]
            if failed_items and failed_count <= 10:
                # 如果失败数量不多，列出所有失败项
                for item, _ in failed_items:
                    print(f"    - {item.video_id}: {item.title[:50]}...")
            elif failed_items:
                # 失败太多，只显示前5个
                print(f"    显示前5个失败项:")
                for item, _ in failed_items[:5]:
                    print(f"    - {item.video_id}: {item.title[:50]}...")

        return results

    async def _extract_single(self, item: YouTubeItem, semaphore) -> Tuple[YouTubeItem, str]:
        """
        提取单个视频字幕（带缓存）

        Args:
            item: YouTubeItem 对象
            semaphore: 并发控制信号量

        Returns:
            (item, content) 元组
        """
        async with semaphore:
            # 1. 检查缓存
            cache_data = load_cache(item.video_id, "youtube", title=item.title)
            if cache_data and cache_data.get("content"):
                print(f"  💾 缓存命中: {item.title[:50]}...")
                source_stats.record("yt_transcript", "cache", item.video_id, True, 0, chars=len(cache_data["content"]),
                                    cached_from=cache_data.get("transcript_source") or "youtube-transcript-api")
                return (item, cache_data["content"])

            # 2. 缓存未命中，优先用 Gemini 网页转写（耗时含等锁：同一个 Chrome 串行转写）
            t = Timer()
            content = await self._gemini_transcript(item)
            skipped = not content and getattr(item, "_gemini_reason", None) == YouTube._gemini_off != ""
            if self.config.GEMINI_TRANSCRIPT and not skipped:  # 熔断后跳过的不算一次 Gemini 尝试
                source_stats.record("yt_transcript", "gemini", item.video_id, bool(content), t.s,
                                    chars=len(content) if content else None,
                                    reason="" if content else getattr(item, "_gemini_reason", "Gemini 失败"))
            if content:
                save_cache(item.video_id, "youtube", {
                    "title": item.title,
                    "url": item.url,
                    "video_id": item.video_id,
                    "content": content,
                    "source_type": "youtube",
                    "transcript_source": "gemini"
                }, title=item.title)
                return (item, content)

            # 3. Gemini 失败，回退 youtube_transcript_api（已熔断就不再试）
            if YouTube._api_off["fetch"]:
                source_stats.record("yt_transcript", "youtube-transcript-api", item.video_id, False, 0,
                                    reason=f"已熔断跳过：{YouTube._api_off['fetch']}")
                return (item, "")
            t = Timer()
            self._via.pop(item.video_id, None)
            for attempt in range(self.config.YOUTUBE_RETRIES):
                try:
                    # 在线程池中运行同步代码
                    loop = asyncio.get_event_loop()
                    content = await loop.run_in_executor(
                        None,
                        self._get_transcript,
                        item.video_id
                    )

                    # 3. 保存到缓存
                    if content:
                        save_cache(item.video_id, "youtube", {
                            "title": item.title,
                            "url": item.url,
                            "video_id": item.video_id,
                            "content": content,
                            "source_type": "youtube",
                            "transcript_source": "youtube-transcript-api"
                        }, title=item.title)
                        print(f"    ✓ {item.video_id}: 字幕接口 {len(content)} 字（{t.s:.1f}s）")
                    source_stats.record("yt_transcript", "youtube-transcript-api", item.video_id, bool(content), t.s,
                                        chars=len(content) if content else None,
                                        reason="" if content else "字幕接口没拿到字幕",
                                        via=self._via.get(item.video_id, "直连"))

                    return (item, content)

                except Exception as e:
                    if attempt == self.config.YOUTUBE_RETRIES - 1:
                        # 最后一次重试失败，记录并返回空内容
                        print(f"    ✗ {item.video_id}: 重试{self.config.YOUTUBE_RETRIES}次后失败")
                        source_stats.record("yt_transcript", "youtube-transcript-api", item.video_id, False, t.s,
                                            reason=f"{type(e).__name__}: {str(e)[:120]}")
                        return (item, "")
                    await asyncio.sleep(2 ** attempt)

    async def _gemini_transcript(self, item: YouTubeItem) -> str:
        """
        调 gemini-browser/query.py 让 Gemini 网页转写视频（失败返回空串，由调用方回退）

        最多 GEMINI_TRANSCRIPT_CONCURRENCY 个视频同时转写：query.py 每次开自己的 tab（按 targetId 认领），
        只有"开页→输入→提交"用跨进程文件锁串行，等回答各自并行。设 1 = 旧的整次串行。

        Args:
            item: YouTubeItem 对象

        Returns:
            去掉时间戳的转写文本
        """
        if not self.config.GEMINI_TRANSCRIPT:
            return ""
        if YouTube._gemini_off:
            item._gemini_reason = YouTube._gemini_off
            return ""
        script = self.config.GEMINI_QUERY_SCRIPT
        if not os.path.exists(script):
            print(f"    ⚠️ Gemini 脚本不存在: {script}，改用原字幕接口")
            return ""

        if YouTube._gemini_sem is None:
            YouTube._gemini_sem = asyncio.Semaphore(max(1, self.config.GEMINI_TRANSCRIPT_CONCURRENCY))

        payload = {
            "youtube_url": f"https://www.youtube.com/watch?v={item.video_id}",
            "cdp_port": self.config.GEMINI_CDP_PORT,
            "attempts": self.config.GEMINI_ATTEMPTS,
        }
        if self.config.GEMINI_TRANSCRIPT_MODEL:
            payload["model"] = self.config.GEMINI_TRANSCRIPT_MODEL
        if item.duration_seconds:
            payload["duration_seconds"] = int(item.duration_seconds)

        async with YouTube._gemini_sem:
            if YouTube._gemini_off:  # 排队期间已熔断
                item._gemini_reason = YouTube._gemini_off
                return ""
            print(f"  🤖 Gemini 转写: {item.title[:50]}...")
            proc = await asyncio.create_subprocess_exec(
                self.config.GEMINI_PYTHON, script,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _ = await asyncio.wait_for(
                    proc.communicate(json.dumps(payload).encode()),
                    timeout=self.config.GEMINI_TIMEOUT,
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                print(f"    ⚠️ {item.video_id}: Gemini 超时（{self.config.GEMINI_TIMEOUT}s），改用原字幕接口")
                item._gemini_reason = f"超时 {self.config.GEMINI_TIMEOUT}s"
                self._gemini_failed()
                return ""

        try:
            result = json.loads(stdout.decode().strip().split("\n")[-1])
        except Exception:
            print(f"    ⚠️ {item.video_id}: Gemini 输出无法解析，改用原字幕接口")
            item._gemini_reason = "输出无法解析"
            self._gemini_failed()
            return ""
        if result.get("error") or not result.get("answer"):
            print(f"    ⚠️ {item.video_id}: Gemini 失败（{str(result.get('error'))[:80]}），改用原字幕接口")
            item._gemini_reason = str(result.get("error"))[:200]
            # 额度用完 / 未登录 / 人机验证 / 账号受限：重试没用，立即停用
            self._gemini_failed(stop=result.get("code") in ("usage_limit", "login", "captcha", "restricted"))
            return ""
        YouTube._gemini_fails = 0

        lines = [re.sub(r"^\[[\d:]+\]\s*", "", line).strip() for line in result["answer"].splitlines()]
        content = "\n".join(line for line in lines if line)
        print(f"    ✓ {item.video_id}: Gemini 转写 {result.get('segments')} 段，{len(content)} 字")
        return content

    def _gemini_failed(self, stop: bool = False):
        """记一次 Gemini 转写失败；账号类问题或连续失败到上限就本轮停用 Gemini 转写。"""
        YouTube._gemini_fails += 1
        limit = self.config.GEMINI_TRANSCRIPT_MAX_CONSEC_FAILS
        if YouTube._gemini_off or not (stop or YouTube._gemini_fails >= limit):
            return
        YouTube._gemini_off = "本轮停用: " + ("Gemini 账号不可用（额度/登录/验证/受限）" if stop
                                             else f"Gemini 转写连续失败 {YouTube._gemini_fails} 次")
        print(f"  ⛔ {YouTube._gemini_off}；剩下的视频都直接用字幕接口")

    # 视频本身的问题：换代理也没用，直接放弃
    NO_RETRY_ERRORS = ("TranscriptsDisabled", "NoTranscriptFound", "VideoUnavailable", "InvalidVideoId",
                       "AgeRestricted", "VideoUnplayable", "NotTranslatable")

    @staticmethod
    def _fetch_text(api, video_id):
        try:
            fetched = api.fetch(video_id, languages=['zh-Hans', 'zh', 'en'])
        except Exception as e:
            if type(e).__name__ != "NoTranscriptFound":
                raise
            fetched = api.fetch(video_id)
        return " ".join(snippet.text for snippet in fetched)

    def _via_free_proxy(self, video_id: str, op, what="拿到字幕"):
        """轮流用免费代理执行 op(api)。成功返回结果；视频本身没字幕返回 ""；代理全失败返回 None（调用方再直连）。
        代理失败一次就踢出池子。"""
        import time
        for i in range(self.config.FREE_PROXY_TRIES):
            proxy = free_proxy_pool.get()
            if not proxy:
                print(f"    ⚠️ {video_id}: 免费代理池为空，改直连")
                return None
            t0 = time.monotonic()
            hp = proxy.split('://')[-1]
            try:
                session = TimeoutSession(self.config.FREE_PROXY_TIMEOUT)
                session.proxies.update({"http": proxy, "https": proxy})
                result = op(YouTubeTranscriptApi(http_client=session))
                self._via[video_id] = f"free-proxy {hp}"
                print(f"    🧦 {video_id}: 免费代理 {hp} {what}（第 {i+1} 个代理，{time.monotonic()-t0:.1f}s）")
                return result
            except Exception as e:
                name = type(e).__name__
                if name in self.NO_RETRY_ERRORS:
                    print(f"    ⚠️ {video_id}: {name}（视频本身没字幕，不再换代理）")
                    self._via[video_id] = f"free-proxy {hp}"
                    return ""
                free_proxy_pool.bad(proxy)
                print(f"    🔄 {video_id}: 免费代理 {hp} 失败 {name}（{time.monotonic()-t0:.1f}s），踢掉换下一个 ({i+1}/{self.config.FREE_PROXY_TRIES})")
        print(f"    ⚠️ {video_id}: {self.config.FREE_PROXY_TRIES} 个免费代理都失败，改直连")
        return None

    def _via_sub(self, video_id: str, op, what="拿到字幕"):
        """走订阅节点代理（yt-mihomo，每个新连接换下一个节点）。返回值约定同 _via_free_proxy；没配订阅返回 None。"""
        import time
        url = yt_proxy.proxy_url()
        if not url:
            return None
        for i in range(self.config.YT_PROXY_TRIES):
            t0 = time.monotonic()
            try:
                session = TimeoutSession(15)
                session.proxies.update({"http": url, "https": url})
                result = op(YouTubeTranscriptApi(http_client=session))
                self._via[video_id] = "sub-node"
                print(f"    🛰️ {video_id}: 订阅节点{what}（第 {i+1} 次，{time.monotonic()-t0:.1f}s）")
                return result
            except Exception as e:
                name = type(e).__name__
                if name in self.NO_RETRY_ERRORS:
                    print(f"    ⚠️ {video_id}: {name}（视频本身没字幕，不再换节点）")
                    self._via[video_id] = "sub-node"
                    return ""
                print(f"    🔄 {video_id}: 订阅节点失败 {name}（{time.monotonic()-t0:.1f}s），换下一个节点 ({i+1}/{self.config.YT_PROXY_TRIES})")
        print(f"    ⚠️ {video_id}: 订阅节点 {self.config.YT_PROXY_TRIES} 次都失败，改用免费代理/直连")
        return None

    def _get_transcript_free_proxy(self, video_id: str):
        return self._via_free_proxy(video_id, lambda api: self._fetch_text(api, video_id))

    def _has_captions(self, video_id: str):
        """查视频有没有字幕（只列字幕轨，不下载）：True 有 / False 没有 / None 查不出来（网络问题，按有处理）。
        先轮流试免费代理，再直连。"""
        def op(api):
            return "yes" if list(api.list(video_id)) else ""
        if YouTube._api_off["list"]:  # 熔断后不再查，按有字幕处理（同查不出来）
            return None
        use_tunnel = self.config.use_proxy_for_stage("extract") and self.config.get_proxy_url_for_stage("extract")
        if not use_tunnel:
            r = self._via_sub(video_id, op, what="查到字幕")
            if r is not None:
                self._api_ok("list")
                return bool(r)
        if not use_tunnel and free_proxy_pool.enabled():
            r = self._via_free_proxy(video_id, op, what="查到字幕")
            if r is not None:
                self._api_ok("list")
                return bool(r)
        try:
            if use_tunnel:
                session = requests.Session()
                session.proxies.update({"http": use_tunnel, "https": use_tunnel})
                r = bool(op(YouTubeTranscriptApi(http_client=session)))
            else:
                r = bool(op(YouTubeTranscriptApi()))
            self._api_ok("list")
            return r
        except Exception as e:
            name = type(e).__name__
            if name in self.NO_RETRY_ERRORS:
                self._api_ok("list")
                return False
            print(f"    ⚠️ {video_id}: 直连查字幕失败 {name}，先当作有字幕")
            if name in self.BLOCK_ERRORS:
                self._api_blocked("list", video_id, name)
            return None

    async def _keep_captioned(self, keyword: str, videos: List[Dict]) -> List[Dict]:
        """按顺序查字幕，没字幕的跳过、换下一个，凑够 YOUTUBE_MAX_RESULTS 个就停。"""
        if not self.config.YOUTUBE_REQUIRE_CAPTIONS or not videos:
            return videos
        want = max(self.config.YOUTUBE_MAX_RESULTS, self.config.YOUTUBE_EXTRACT_TOP_K)
        loop = asyncio.get_event_loop()
        kept, dropped = [], []
        for v in videos:
            if len(kept) >= want:
                break
            vid = v.get('video_id', '')
            if vid not in self._captions:
                cache = load_cache(vid, "youtube", title=v.get('title', ''))
                self._captions[vid] = True if cache and cache.get("content") else await loop.run_in_executor(
                    None, self._has_captions, vid)
            ok = self._captions[vid]
            if ok is False:
                dropped.append(v)
                print(f"    🚫 没字幕，换下一个: \"{v.get('title', '')[:60]}\" ({v.get('video_id')})")
            else:
                kept.append(v)
        if dropped:
            self._log_filtered(keyword, dropped, source="youtube_no_captions")
        if not kept:
            print(f"    ⚠️ {keyword}: {len(videos)} 个候选视频都没字幕")
        return kept

    def _get_transcript(self, video_id: str) -> str:
        """
        获取字幕（同步方法，带 IP 轮换重试）

        Args:
            video_id: 视频 ID

        Returns:
            字幕文本
        """
        import time, random

        if YouTube._api_off["fetch"]:
            return ""
        use_proxy = self.config.use_proxy_for_stage("extract") and self.config.get_proxy_url_for_stage("extract")
        max_retries = self.config.YOUTUBE_RETRIES

        # 没配隧道代理：先走订阅节点，再轮流用免费代理，都失败再按原来的方式直连
        if not use_proxy:
            content = self._via_sub(video_id, lambda api: self._fetch_text(api, video_id))
            if content is not None:
                self._api_ok("fetch")
                return content
        if not use_proxy and free_proxy_pool.enabled():
            content = self._get_transcript_free_proxy(video_id)
            if content is not None:
                self._api_ok("fetch")
                return content

        for attempt in range(max_retries):
            try:
                if use_proxy:
                    # 每次重试用不同的 channel 名，获取不同代理 IP
                    base_url = self.config.get_proxy_url_for_stage("extract")
                    # 替换 channel 名加随机后缀，确保每次分配不同 IP
                    unique_tag = f"yt-{video_id[:6]}-{attempt}-{random.randint(1000,9999)}"
                    proxy_url = base_url.replace("channel-extract", f"channel-{unique_tag}")

                    proxies = {"http": proxy_url, "https": proxy_url}
                    session = requests.Session()
                    session.proxies.update(proxies)
                    api = YouTubeTranscriptApi(http_client=session)
                else:
                    api = YouTubeTranscriptApi()

                # 尝试获取字幕（优先中文，然后英文）
                languages = ['zh-Hans', 'zh', 'en']
                try:
                    fetched_transcript = api.fetch(video_id, languages=languages)
                except Exception as e:
                    # 如果指定语言失败，尝试获取任何可用字幕
                    fetched_transcript = api.fetch(video_id)
                self._api_ok("fetch")
                return " ".join([snippet.text for snippet in fetched_transcript])

            except Exception as e:
                error_name = type(e).__name__
                is_ip_blocked = error_name in ("RequestBlocked", "IpBlocked", "SSLError", "ProxyError")
                if error_name in self.NO_RETRY_ERRORS:
                    self._api_ok("fetch")  # 连得通，只是视频本身没字幕
                elif error_name in self.BLOCK_ERRORS and not (use_proxy and attempt < max_retries - 1):
                    self._api_blocked("fetch", video_id, error_name)

                if is_ip_blocked and use_proxy and attempt < max_retries - 1:
                    # IP 被封，换 IP 重试
                    print(f"    🔄 {video_id}: {error_name}，换 IP 重试 ({attempt+1}/{max_retries})")
                    time.sleep(1)
                    continue
                else:
                    # 非 IP 问题或已达最大重试
                    if attempt == max_retries - 1:
                        print(f"    ⚠️ {video_id}: {error_name}（{max_retries}次重试后失败）")
                    else:
                        print(f"    ⚠️ {video_id}: {error_name}")
                    return ""

        return ""

