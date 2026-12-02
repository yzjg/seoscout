"""
YouTube 字幕专用的订阅节点代理（只给 youtube_transcript_api 抓字幕 / 查字幕用）。

用 Clash Verge 自带的 mihomo 内核另起一个独立进程：
  - 二进制复制成 tmp/yt-mihomo/yt-mihomo（换个进程名，免得 Clash Verge 启动时按名字把它当旧内核杀掉）
  - 只监听 127.0.0.1：YT_PROXY_PORT（默认 17899，轮换入口）、+1 控制口、+11 起每个节点一个测试口；
    不开 TUN、不改系统代理、不动 Clash 的配置，别的服务完全不经过它
  - 自己下载订阅 YT_SUB_URL（只有下载订阅这一下走系统代理），每个节点并行真取两次字幕，两次都通才放进轮换组
    （YouTube 封了的节点踢掉）；结果缓存 YT_NODE_RECHECK_HOURS 小时
  - 轮换组 load-balance round-robin：每个新连接换下一个节点
进程常驻，下次运行直接复用；订阅或节点检测结果变了就重写配置并热重载。
"""

import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import yaml

from .config import Config

SRC_BIN = "/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIR = os.path.join(HERE, "tmp", "yt-mihomo")
BIN = os.path.join(DIR, "yt-mihomo")
CONF = os.path.join(DIR, "config.yaml")
SUB = os.path.join(DIR, "sub.yaml")
GOOD = os.path.join(DIR, "good.json")
INFO_RE = ("剩余", "到期", "流量", "官网", "套餐", "重置", "过期", "Expire", "Traffic")

_lock = threading.Lock()
_state = {"url": None, "checked": False}
NOPROXY = {"http": None, "https": None}


def _port_open(port):
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _secret():
    f = os.path.join(DIR, ".secret")
    if not os.path.exists(f):
        with open(f, "w") as fh:
            fh.write(secrets.token_hex(16))
        os.chmod(f, 0o600)
    return open(f).read().strip()


def _api(method, path, **kw):
    port = Config.YT_PROXY_PORT
    return requests.request(method, f"http://127.0.0.1:{port + 1}{path}", timeout=10, proxies=NOPROXY,
                            headers={"Authorization": f"Bearer {_secret()}"}, **kw)


def _load_nodes():
    """下载订阅（订阅域名直连不通：先走系统代理，只是读文件、不改 Clash；不行再直连）；都失败就用上次的。
    返回节点列表（去掉流量/到期这类信息节点）。"""
    try:
        r = None
        for trust in (True, False):
            try:
                s = requests.Session()
                s.trust_env = trust
                r = s.get(Config.YT_SUB_URL, timeout=30, headers={"User-Agent": "clash-verge/v2.0 mihomo"})
                r.raise_for_status()
                break
            except Exception:
                if not trust:
                    raise
        nodes = yaml.safe_load(r.text).get("proxies") or []
        if nodes:
            with open(SUB, "w", encoding="utf-8") as f:
                f.write(r.text)
            os.chmod(SUB, 0o600)
    except Exception as e:
        if not os.path.exists(SUB):
            raise RuntimeError(f"订阅下载失败: {type(e).__name__}")
        print(f"    ⚠️ 订阅下载失败（{type(e).__name__}），用上次的节点")
    nodes = yaml.safe_load(open(SUB, encoding="utf-8")).get("proxies") or []
    return [n for n in nodes if not any(k in n.get("name", "") for k in INFO_RE)]


def _config_text(nodes, rotate):
    port = Config.YT_PROXY_PORT
    conf = {
        "mixed-port": port, "bind-address": "127.0.0.1", "allow-lan": False, "mode": "rule",
        "log-level": "warning", "ipv6": False,
        "external-controller": f"127.0.0.1:{port + 1}", "secret": _secret(),
        "geo-auto-update": False, "profile": {"store-selected": False, "store-fake-ip": False},
        "proxies": nodes,
        # 每个节点一个本地测试口，用来单独检测这个节点能不能取到字幕
        "listeners": [{"name": f"n{i}", "type": "socks", "listen": "127.0.0.1", "port": port + 11 + i,
                       "udp": False, "proxy": n["name"]} for i, n in enumerate(nodes)],
        "proxy-groups": [{"name": "YT", "type": "load-balance", "strategy": "round-robin",
                          "proxies": rotate, "url": "https://www.youtube.com/generate_204", "interval": 300}],
        "rules": ["MATCH,YT"],
    }
    return "# 自动生成（seoscout/core/yt_proxy.py），只给 YouTube 字幕用\n" + yaml.safe_dump(conf, allow_unicode=True, sort_keys=False)


def _write_conf(text):
    with open(CONF, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(CONF, 0o600)


def _running():
    try:
        return _port_open(Config.YT_PROXY_PORT) and _api("GET", "/version").ok
    except Exception:
        return False


def _start():
    """按当前 CONF 启动（或重启）自己的 yt-mihomo 进程。只停自己 pid 文件里记的那个进程。"""
    pid_file = os.path.join(DIR, "pid")
    if os.path.exists(pid_file):
        try:
            pid = int(open(pid_file).read().strip())
            if "yt-mihomo" in subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True).stdout:
                os.kill(pid, 15)
                time.sleep(1)
        except Exception:
            pass
    if _port_open(Config.YT_PROXY_PORT):
        raise RuntimeError(f"端口 {Config.YT_PROXY_PORT} 被别的程序占用，改 YT_PROXY_PORT")
    if not os.path.exists(BIN) or os.path.getsize(BIN) != os.path.getsize(SRC_BIN):
        shutil.copy2(SRC_BIN, BIN)
        os.chmod(BIN, 0o700)
    log = open(os.path.join(DIR, "mihomo.log"), "a")
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}  # 连节点不经过 Clash
    p = subprocess.Popen([BIN, "-d", DIR, "-f", CONF], stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         env=env, start_new_session=True)
    with open(pid_file, "w") as f:
        f.write(str(p.pid))
    for _ in range(30):
        if p.poll() is not None:
            raise RuntimeError(f"yt-mihomo 启动失败（退出码 {p.returncode}），看 {DIR}/mihomo.log")
        if _running():
            return
        time.sleep(1)
    raise RuntimeError("yt-mihomo 30 秒内没起来")


def _apply(text):
    """配置有变化才动：在跑就热重载，没跑就启动。"""
    same = os.path.exists(CONF) and open(CONF, encoding="utf-8").read() == text
    _write_conf(text)
    if _running():
        if not same:
            _api("PUT", "/configs?force=true", json={"path": CONF}).raise_for_status()
            time.sleep(1)
    else:
        _start()


def _node_ok(port):
    from .free_proxy import FreeProxyPool, TEST_VIDEO
    proxy = f"socks5h://127.0.0.1:{port}"
    for _ in range(2):
        t0 = time.monotonic()
        try:
            if not FreeProxyPool.fetch_via(proxy, TEST_VIDEO, timeout=15):
                return False
        except Exception:
            return False
        if time.monotonic() - t0 > 30:
            return False
    return True


def _check_nodes(nodes):
    port = Config.YT_PROXY_PORT
    with ThreadPoolExecutor(max_workers=len(nodes)) as ex:
        res = list(ex.map(_node_ok, [port + 11 + i for i in range(len(nodes))]))
    return [n["name"] for n, ok in zip(nodes, res) if ok]


def proxy_url():
    """返回 socks5h://127.0.0.1:PORT；没配订阅或不可用返回 None（调用方跳过这一步）。每个进程只准备一次。"""
    if not Config.YT_SUB_URL:
        return None
    with _lock:
        if _state["checked"]:
            return _state["url"]
        _state["checked"] = True
        t0 = time.monotonic()
        try:
            os.makedirs(DIR, mode=0o700, exist_ok=True)
            if not os.path.exists(SRC_BIN):
                raise RuntimeError(f"找不到 mihomo 内核: {SRC_BIN}")
            nodes = _load_nodes()
            if not nodes:
                raise RuntimeError("订阅里没有节点")
            names = [n["name"] for n in nodes]
            digest = hashlib.sha256(json.dumps(nodes, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
            cache = json.load(open(GOOD)) if os.path.exists(GOOD) else {}
            fresh = (cache.get("digest") == digest
                     and time.time() - cache.get("time", 0) < Config.YT_NODE_RECHECK_HOURS * 3600)
            if fresh:
                good, how = [n for n in cache["good"] if n in names], "缓存"
            else:
                _apply(_config_text(nodes, names))  # 先全量启动，好用测试口逐个检测
                good, how = _check_nodes(nodes), "实测"
                with open(GOOD, "w") as f:
                    json.dump({"digest": digest, "time": time.time(), "good": good}, f, ensure_ascii=False)
            if not good:
                print(f"    ⚠️ YouTube 字幕专用节点：{len(nodes)} 个节点都取不到字幕（{how}），本次跳过")
                return None
            _apply(_config_text(nodes, good))
            print(f"    🛰️ YouTube 字幕专用节点代理 127.0.0.1:{Config.YT_PROXY_PORT}：订阅 {len(nodes)} 个节点，"
                  f"能取到字幕 {len(good)} 个（{how}），轮换使用（{time.monotonic() - t0:.1f}s）")
            _state["url"] = f"socks5h://127.0.0.1:{Config.YT_PROXY_PORT}"
        except Exception as e:
            print(f"    ⚠️ YouTube 字幕专用节点代理不可用：{type(e).__name__}: {str(e)[:150]}；本次跳过")
        return _state["url"]
