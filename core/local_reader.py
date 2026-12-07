"""
本地网页转正文（代替 Jina Reader，r.jina.ai 额度用完时用）

直接抓网页（curl_cffi 模拟 Chrome 的 TLS 指纹，比普通 requests 少被 Cloudflare 拦），
去掉脚本 / 导航 / 页脚 / 侧栏 / 广告等，按正文密度挑出主体，转成 markdown，
输出和 Jina 相同的格式：

    Title: <标题>

    URL Source: <网址>

    Published Time: <发布时间，有才写>

    Markdown Content:
    <正文 markdown>

只处理服务器直接返回的 HTML；正文要靠 JS 渲染的页面拿不到（返回很短，调用方按"正文过短"回退 Jina）。
命令行测试：python -m core.local_reader <url>
"""
import re
from typing import Optional, Tuple
from urllib.parse import urljoin

from bs4 import BeautifulSoup, NavigableString, Tag, Comment

try:
    from curl_cffi import requests as cffi_requests
except ImportError:  # 没装 curl_cffi 时退回普通 requests
    cffi_requests = None
import requests

# 整块删掉的标签
# 不删 form：Shopify 等商品页的描述在 <form> 里
_DROP_TAGS = ["script", "style", "noscript", "svg", "canvas", "iframe", "button", "input", "select",
              "textarea", "nav", "footer", "aside", "template", "dialog", "object", "embed", "link", "meta"]
# class / id 像这些的块是页面装饰，不是正文
_UNLIKELY = re.compile(
    r"(^|[\s_-])(nav|navbar|menu|footer|sidebar|side-bar|cookie|consent|banner|share|sharing|social|"
    r"comment|comments|related|recommend|breadcrumb|breadcrumbs|advert|ads|ad-slot|adsbygoogle|sponsor|promo|"
    r"popup|modal|newsletter|subscribe|signup|login|toolbar|pagination|pager|skip-link|masthead|site-header|"
    r"author-box|tags|tag-list|toc-toggle)([\s_-]|$)", re.I)
_LIKELY = re.compile(r"article|content|main|post|entry|story|body|text|wiki|page", re.I)
# 优先当正文根的选择器（命中且正文够长就用）
_ROOT_SELECTORS = ["article", "main", "[role=main]", "#mw-content-text", ".mw-parser-output", ".entry-content",
                   ".post-content", ".article-content", ".article-body", ".post-body", "#content", ".content"]
_BLOCK = {"p", "div", "section", "article", "main", "header", "ul", "ol", "li", "table", "blockquote", "pre",
          "h1", "h2", "h3", "h4", "h5", "h6", "figure", "figcaption", "dl", "dt", "dd", "hr", "br", "tr"}

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")


def fetch(url: str, timeout: int = 25, proxy: Optional[str] = None) -> Tuple[int, str, str]:
    """返回 (HTTP 状态码, 最终网址, HTML)。非 HTML 内容抛 ValueError。"""
    headers = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
               "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    proxies = {"http": proxy, "https": proxy} if proxy else None
    if cffi_requests is not None:
        r = cffi_requests.get(url, headers=headers, timeout=timeout, impersonate="chrome", proxies=proxies,
                              allow_redirects=True)
    else:
        r = requests.get(url, headers=headers, timeout=timeout, proxies=proxies, allow_redirects=True)
    ctype = (r.headers.get("content-type") or "").lower()
    if ctype and "html" not in ctype and "xml" not in ctype and "text/plain" not in ctype:
        raise ValueError(f"不是网页（{ctype.split(';')[0]}）")
    return r.status_code, str(r.url), r.text


def _meta(soup, *names):
    for n in names:
        t = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
        if t and t.get("content"):
            return t["content"].strip()
    return ""


def _attr_text(el: Tag) -> str:
    return " ".join(el.get("class") or []) + " " + (el.get("id") or "")


def _clean_tree(root: Tag, light: bool = False):
    """light=True 只删脚本 / 样式 / 隐藏元素，不按 class / id 删块（严格清理把正文误删时用）"""
    for c in root.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for t in root.find_all(_DROP_TAGS):
        t.decompose()
    for el in list(root.find_all(True)):
        if getattr(el, "decomposed", False):   # 祖先已被删掉
            continue
        if el.name in ("body", "html", "article", "main"):
            continue
        attrs = getattr(el, "attrs", None)
        if attrs is None:
            continue
        style = (attrs.get("style") or "").replace(" ", "").lower()
        if "display:none" in style or attrs.get("hidden") is not None or attrs.get("aria-hidden") == "true":
            el.decompose()
            continue
        if light:
            continue
        a = _attr_text(el)
        if a.strip() and _UNLIKELY.search(a) and not _LIKELY.search(a):
            el.decompose()
        elif el.name == "header" and el.find_parent(["article", "main"]) is None:
            el.decompose()  # 站点页头（文章内的 header 保留，里面常有标题）


def _text_len(el: Tag) -> int:
    return len(re.sub(r"\s+", " ", el.get_text(" ", strip=True)))


def _link_density(el: Tag) -> float:
    total = _text_len(el) or 1
    links = sum(len(a.get_text(" ", strip=True)) for a in el.find_all("a"))
    return links / total


def _pick_root(soup: BeautifulSoup) -> Tag:
    body = soup.body or soup
    best, best_len = None, 0
    for sel in _ROOT_SELECTORS:
        for el in body.select(sel):
            n = _text_len(el)
            if n > best_len and _link_density(el) < 0.5:
                best, best_len = el, n
    if best is not None and best_len >= 400:
        return best
    # 类 readability：段落文字计入父节点（全额）和祖父节点（一半），取得分最高的块
    scores = {}
    for p in body.find_all(["p", "pre", "td", "li", "h2", "h3"]):
        n = len(p.get_text(" ", strip=True))
        if n < 25:
            continue
        s = 1 + n / 100 + p.get_text().count(",")
        par = p.parent
        if par is not None:
            scores[id(par)] = (par, scores.get(id(par), (par, 0))[1] + s)
            gp = par.parent
            if gp is not None:
                scores[id(gp)] = (gp, scores.get(id(gp), (gp, 0))[1] + s / 2)
    if scores:
        el, _ = max(((e, s * (1 - _link_density(e))) for e, s in scores.values()), key=lambda x: x[1])
        if _text_len(el) >= 200:
            return el
    return best if best is not None else body


def _inline(el, base: str) -> str:
    if isinstance(el, NavigableString):
        return re.sub(r"\s+", " ", str(el))
    if not isinstance(el, Tag):
        return ""
    name = el.name
    if name == "br":
        return "\n"
    if name == "img":
        src = el.get("src") or el.get("data-src") or el.get("data-lazy-src") or ""
        if not src or src.startswith("data:"):
            return ""
        return f"![{(el.get('alt') or '').strip()}]({urljoin(base, src)})"
    inner = "".join(_inline(c, base) for c in el.children)
    if name == "a":
        href = (el.get("href") or "").strip()
        text = inner.strip()
        if not text:
            return ""
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            return text
        return f"[{text}]({urljoin(base, href)})"
    if name in ("strong", "b") and inner.strip():
        return f"**{inner.strip()}**"
    if name in ("em", "i") and inner.strip():
        return f"_{inner.strip()}_"
    if name == "code" and inner.strip():
        return f"`{inner.strip()}`"
    return inner


def _table(el: Tag, base: str) -> str:
    rows = []
    for tr in el.find_all("tr"):
        cells = [re.sub(r"\s+", " ", _inline(c, base)).strip().replace("|", "\\|") for c in tr.find_all(["th", "td"])]
        if any(cells):
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def _blocks(el: Tag, base: str, out: list, depth: int = 0):
    """把块级元素转成 markdown 段落，追加到 out"""
    buf = []

    def flush():
        text = re.sub(r"[ \t]+", " ", "".join(buf)).strip()
        text = re.sub(r" *\n *", "\n", text)
        if text:
            out.append(text)
        buf.clear()

    for c in el.children:
        if isinstance(c, NavigableString):
            buf.append(_inline(c, base))
            continue
        if not isinstance(c, Tag):
            continue
        n = c.name
        if n not in _BLOCK and not (c.find(list(_BLOCK - {"br"})) and n not in ("a", "span", "strong", "em", "b", "i")):
            buf.append(_inline(c, base))
            continue
        if n == "br":
            buf.append("\n")
            continue
        flush()
        if re.fullmatch(r"h[1-6]", n):
            t = re.sub(r"\s+", " ", _inline(c, base)).strip()
            if t:
                out.append("#" * int(n[1]) + " " + t)
        elif n in ("ul", "ol"):
            i = 0
            for li in c.find_all("li", recursive=False):
                i += 1
                sub = []
                _blocks(li, base, sub, 0)   # 子块相对缩进：嵌套列表逐层多缩 3 格
                if not sub:
                    continue
                mark = f"{i}." if n == "ol" else "*"
                first, rest = sub[0], sub[1:]
                lines = [f"{mark} {first}"] + ["   " + line for s in rest for line in s.split("\n")]
                out.append("\n".join(lines))
        elif n == "table":
            t = _table(c, base)
            if t:
                out.append(t)
        elif n == "pre":
            code = c.get_text().strip("\n")
            if code.strip():
                out.append("```\n" + code + "\n```")
        elif n == "blockquote":
            sub = []
            _blocks(c, base, sub, depth)
            if sub:
                out.append("\n".join("> " + line for s in sub for line in s.split("\n")))
        elif n == "hr":
            out.append("* * *")
        else:
            _blocks(c, base, out, depth)
    flush()


def _markdown(html: str, url: str, light: bool) -> str:
    soup = BeautifulSoup(html, "lxml")
    _clean_tree(soup, light=light)
    parts = []
    _blocks(_pick_root(soup), url, parts)
    # 去掉重复段落（轮播、移动端 / 桌面端各一份等）和只剩符号的行
    seen, md = set(), []
    for p in parts:
        key = re.sub(r"\W+", "", p).lower()
        if not key or (len(key) > 30 and key in seen):
            continue
        seen.add(key)
        md.append(p)
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(md)).strip()


def html_to_jina(html: str, url: str) -> str:
    """HTML → Jina Reader 格式的正文"""
    soup = BeautifulSoup(html, "lxml")
    title = _meta(soup, "og:title", "twitter:title") or (soup.title.get_text(strip=True) if soup.title else "")
    published = _meta(soup, "article:published_time", "datePublished", "pubdate", "date")
    body = _markdown(html, url, light=False)
    if len(body) < 1000:              # 严格清理后太短：可能把正文容器误删了，轻度清理再取一次，取长的
        alt = _markdown(html, url, light=True)
        if len(alt) > len(body) * 2:
            body = alt
    head = f"Title: {title}\n\nURL Source: {url}\n\n"
    if published:
        head += f"Published Time: {published}\n\n"
    return head + "Markdown Content:\n" + body


def read(url: str, timeout: int = 25, proxy: Optional[str] = None) -> str:
    """抓网页并转成 Jina 格式正文；HTTP 非 200 / 不是网页 抛异常（调用方回退 Jina）"""
    status, final_url, html = fetch(url, timeout=timeout, proxy=proxy)
    if status != 200:
        raise RuntimeError(f"HTTP {status}")
    return html_to_jina(html, final_url or url)


if __name__ == "__main__":
    import sys
    print(read(sys.argv[1]))
