#!/usr/bin/env python3
"""
MDX body safety: escape / check characters that break the MDX 3 build.

Article bodies are plain Markdown (no JSX components), but MDX 3 parses
`{...}` as JS expressions and `<x` as JSX tags, so LLM prose like
"{he sneezed}" or "<5 seconds" fails `next build`.

- escape_mdx_body(text): turns bare `{` `}` into `\\{` `\\}` and every bare `<` into `\\<`
  (`< ` breaks the build too: "| < | Climb stairs |"), outside the `export const metadata = {...}` block,
  fenced code blocks and inline code. Already-escaped characters stay as is.
  HTML links `<a href="U">T</a>` (also already escaped / spaced by translation) become `[T](U)`, or
  plain T when U is not http(s). A `<` glued to a bare URL becomes `&lt;`: GFM autolink swallows the
  backslash of `\\<` as part of the URL, so the escape is lost and the build fails.
  It also puts a blank line between the closing `}` of the metadata block and the body (glued body
  text breaks the build: "Could not parse import/exports with acorn").
- find_mdx_issues(text): line numbers (1-based) that still have such characters.

CLI (used by website_create merge step):
    python3 mdx.py check <dir>    # prints file:line per issue, exit 1 if any
"""

import re
import sys
from pathlib import Path

_INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
_BRACE_RE = re.compile(r"(?<!\\)([{}])")
_LT_RE = re.compile(r"(?<!\\)<")
_A_TAG_RE = re.compile(r"""\\?<\s*a\s[^<>]*?href\s*=\s*["']\s*([^"'<>\s]*)\s*["'][^<>]*>(.*?)(?:\\?<\s*)?\\?<\s*/\s*a\s*>""", re.I)
_URL_LT_RE = re.compile(r"((?:https?://|www\.)[^\s<]*?)\\?<", re.I)


_METADATA_START_RE = re.compile(r"^[ \t]*export const metadata = \{", re.M)


def strip_preamble(text: str) -> str:
    """Drop whatever the model wrote before the `export const metadata = {` line (a note such as
    "the source was a Cloudflare block page…", or an opening ```mdx fence). Must run before
    escape_mdx_body: with text in front, the metadata block is not recognised and its braces
    get escaped to `\\{`. Text without a metadata line is returned unchanged."""
    m = _METADATA_START_RE.search(text or "")
    return text[m.start():].lstrip() if m and m.start() > 0 else text


def _body_start(lines: list) -> int:
    """Line index where the body starts: after the line that closes the
    `export const metadata = {` block (`}` or `};`). None when the block never
    closes, so callers leave the file untouched and report it."""
    if not "\n".join(lines).lstrip().startswith("export const metadata"):
        return 0
    for i, line in enumerate(lines):
        if line.strip() in ("}", "};"):
            return i + 1
    return None


def _map_outside_inline_code(line: str, fn) -> str:
    """Apply fn to the parts of a line that are not inline code."""
    out, pos = [], 0
    for m in _INLINE_CODE_RE.finditer(line):
        out.append(fn(line[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(fn(line[pos:]))
    return "".join(out)


def _link_to_markdown(m) -> str:
    url, label = m.group(1), m.group(2).strip()
    if re.match(r"https?://", url, re.I) and label and not re.search(r"[\[\]()]", label + url):
        return f"[{label}]({url})"
    return label


def _escape_segment(s: str) -> str:
    s = _A_TAG_RE.sub(_link_to_markdown, s)
    s = _URL_LT_RE.sub(r"\1&lt;", s)
    s = _BRACE_RE.sub(r"\\\1", s)
    return _LT_RE.sub(r"\\<", s)


def _has_issue(s: str) -> bool:
    return bool(_BRACE_RE.search(s) or _LT_RE.search(s) or _URL_LT_RE.search(s))


def _body_lines(text: str):
    """Yield (index, line, in_code) for every line; in_code covers fences and metadata."""
    lines = text.split("\n")
    start = _body_start(lines)
    if start is None:
        start = len(lines)
    code = False
    for i, line in enumerate(lines):
        if i < start:
            yield i, line, True
            continue
        if line.lstrip().startswith("```"):
            code = not code
            yield i, line, True
            continue
        yield i, line, code


def _needs_blank_after_metadata(lines: list) -> int:
    """Index of the first body line when it sits right under the closing `}` of the metadata block.
    Without a blank line MDX parses that paragraph as part of the export and the build fails with
    "Could not parse import/exports with acorn" (12-17 spikeevolved.shop emotes). Else None."""
    start = _body_start(lines)
    if start and start < len(lines) and lines[start].strip():
        return start
    return None


# 12-24 galacticgames.shop: the model wrote `date: " "2026-12-24"",` (template line is `date: "{current_date}",`),
# acorn fails on it and the CI build breaks. Rewrite a metadata date line that holds one YYYY-MM-DD but is
# not a clean string literal.
_DATE_LINE_RE = re.compile(r'^([ \t]*date:[ \t]*)(.*?)(,?)[ \t]*$')
_CLEAN_DATE_RE = re.compile(r'"\d{4}-\d{2}-\d{2}"')
_ISO_DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')


def _bad_date_line(lines: list):
    """(index, fixed line) of a malformed `date:` line inside the metadata block, else None."""
    end = _body_start(lines)
    if not end:
        return None
    for i in range(end):
        m = _DATE_LINE_RE.match(lines[i])
        if m and not _CLEAN_DATE_RE.fullmatch(m.group(2)):
            d = _ISO_DATE_RE.findall(m.group(2))
            if len(d) == 1:
                return i, f'{m.group(1)}"{d[0]}",'
    return None


def escape_mdx_body(text: str) -> str:
    lines = text.split("\n")
    fix = _bad_date_line(lines)
    if fix:
        lines[fix[0]] = fix[1]
        text = "\n".join(lines)
    lines = []
    for _, line, in_code in _body_lines(text):
        lines.append(line if in_code else _map_outside_inline_code(line, _escape_segment))
    i = _needs_blank_after_metadata(lines)
    if i is not None:
        lines.insert(i, "")
    return "\n".join(lines)


def find_mdx_issues(text: str) -> list:
    if _body_start(text.split("\n")) is None:
        return [1]   # metadata block never closes
    i = _needs_blank_after_metadata(text.split("\n"))
    bad = [i + 1] if i is not None else []   # body glued to the metadata block
    fix = _bad_date_line(text.split("\n"))
    if fix:
        bad.append(fix[0] + 1)   # malformed date line in the metadata block
    for i, line, in_code in _body_lines(text):
        if not in_code and _has_issue(_INLINE_CODE_RE.sub("", line)):
            bad.append(i + 1)
    return bad


def _cli(argv: list) -> int:
    if len(argv) != 3 or argv[1] != "check":
        print("usage: mdx.py check <dir>", file=sys.stderr)
        return 2
    bad = []
    for f in sorted(Path(argv[2]).glob("**/*.mdx")):
        if not f.is_file():
            continue
        for n in find_mdx_issues(f.read_text(encoding="utf-8")):
            bad.append(f"{f}:{n}")
    for b in bad:
        print(b)
    print(f"MDX 问题: {len(bad)}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
