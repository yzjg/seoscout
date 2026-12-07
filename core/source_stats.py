"""
资料来源统计：每次搜索 / 读正文 / 转字幕记一条（用的哪种方式、成功没有、耗时），便于事后查。

明细：{DATA_DIR}/logs/source_stats.jsonl（每行一条，追加写，多次运行都在一个文件里，按 run 区分）
汇总：每个批次结束时打印到运行日志，并追加一条 kind=summary 的记录到同一个 jsonl。

stage：web_search（搜网页）/ web_read（网页转正文）/ yt_transcript（视频字幕）
source：google（Google 直搜）/ gemini / serper / jina / fandom-api / youtube-transcript-api / cache
seconds：这一种方式这一次花的时间（含它自己的重试）；失败后换下一种方式，下一种另记一条。
"""

import json
import os
import time
from collections import defaultdict
from datetime import datetime

from .config import Config

RUN_ID = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
_events = []

STAGE_NAMES = {"web_search": "网页搜索", "web_read": "网页转正文", "yt_transcript": "YouTube 字幕", "tt_transcript": "TikTok 字幕"}


def _path():
    return os.path.join(Config.LOG_DIR or ".", "source_stats.jsonl")


def _append(rec):
    try:
        with open(_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"    ⚠️ 来源统计写入失败: {e}")


def record(stage, source, target, ok, seconds, **extra):
    rec = {"kind": "event", "run": RUN_ID, "time": datetime.now().isoformat(timespec="seconds"),
           "stage": stage, "source": source, "target": target, "ok": bool(ok), "seconds": round(seconds, 2)}
    rec.update({k: v for k, v in extra.items() if v not in (None, "")})
    _events.append(rec)
    _append(rec)


class Timer:
    def __init__(self):
        self.t0 = time.monotonic()

    @property
    def s(self):
        return time.monotonic() - self.t0


def summarize(stage, wall_seconds, total):
    """打印并记录本批次的汇总：每种方式 尝试/成功/失败次数、成功耗时合计和平均、失败耗时合计；
    以及每个目标最终是被哪种方式拿到的。wall_seconds = 整个批次的实际用时（并发，所以比各项相加小）。"""
    evs = [e for e in _events if e["stage"] == stage and not e.get("summarized")]
    for e in evs:
        e["summarized"] = True
    by = defaultdict(lambda: {"tries": 0, "ok": 0, "fail": 0, "ok_seconds": 0.0, "fail_seconds": 0.0})
    final = {}
    for e in evs:
        b = by[e["source"]]
        b["tries"] += 1
        if e["ok"]:
            b["ok"] += 1
            b["ok_seconds"] += e["seconds"]
            final[e["target"]] = e["source"]
        else:
            b["fail"] += 1
            b["fail_seconds"] += e["seconds"]
    got = defaultdict(int)
    for s in final.values():
        got[s] += 1
    name = STAGE_NAMES.get(stage, stage)
    print(f"\n📊 来源统计 · {name}：共 {total} 个，拿到 {len(final)} 个，没拿到 {total - len(final)} 个，"
          f"批次用时 {wall_seconds:.1f}s（明细 {_path()}）")
    for src, b in sorted(by.items(), key=lambda kv: -kv[1]["tries"]):
        avg = b["ok_seconds"] / b["ok"] if b["ok"] else 0
        print(f"   - {src}: 最终拿到 {got.get(src, 0)} 个｜尝试 {b['tries']} 次，成功 {b['ok']}，失败 {b['fail']}｜"
              f"成功耗时合计 {b['ok_seconds']:.1f}s（平均 {avg:.1f}s），失败耗时合计 {b['fail_seconds']:.1f}s")
    rec = {"kind": "summary", "run": RUN_ID, "time": datetime.now().isoformat(timespec="seconds"), "stage": stage,
           "total": total, "got": len(final), "wall_seconds": round(wall_seconds, 1),
           "final_by_source": dict(got),
           "by_source": {k: {**v, "ok_seconds": round(v["ok_seconds"], 1), "fail_seconds": round(v["fail_seconds"], 1)}
                         for k, v in by.items()}}
    # 网页读取：按链接是哪种搜索方法搜到的（found_by）分组，看各搜索方法给的链接最终读出来多少
    found = {}
    for e in evs:
        if e.get("found_by"):
            f = found.setdefault(e["found_by"], {"links": set(), "got": set()})
            f["links"].add(e["target"])
            if e["ok"]:
                f["got"].add(e["target"])
    if found:
        rec["by_found_by"] = {k: {"links": len(v["links"]), "got": len(v["got"])} for k, v in found.items()}
        print("   按搜索来源：" + "｜".join(f"{k} 给的 {len(v['links'])} 个链接读出 {len(v['got'])} 个"
                                         for k, v in sorted(found.items(), key=lambda kv: -len(kv[1]["links"]))))
    _append(rec)
    return rec
