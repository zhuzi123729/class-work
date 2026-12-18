#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SDN 广播业务控制台（HTTPS 单页 + 自然语言 + 4×5 树高亮）

设计要点：
  1. 浏览器只访问本服务的 HTTPS 页面和 /api/*，由本服务在服务端调用 Ryu 的
     HTTP REST（127.0.0.1:8080），避免“HTTPS 页面访问 HTTP 接口”的混合内容问题。
  2. 自然语言分两层：
     - 规则解析：常用中文/英文命令，离线、确定、无需 API Key；
     - 可选 LLM：配置 LLM_BASE / LLM_MODEL / LLM_API_KEY 后，用 OpenAI 兼容的
       tool calling 把任意自然语言转成 build/clear/status/tree/flood。
  3. 页面把 /bcast/tree 的 19 条树边画成红色箭头，灰色虚线是剪掉的 12 条边；
     源主机绿色，其余 19 台蓝色。

运行：
    python3 webui.py                     # 默认 0.0.0.0:8443
    python3 webui.py --port 9443
    python3 webui.py --ryu http://127.0.0.1:8080

前置：
    ryu-manager --observe-links task7_bcast.py
    sudo mn --custom mytopo.py ...（另开终端）

LLM（可选）：
    # 推荐：DeepSeek 一键预设
    export DEEPSEEK_API_KEY=sk-xxxx
    python3 webui.py --llm deepseek
    python3 webui.py --llm deepseek --llm-test     # 只测 API，不起网页

    # 或配置文件（推荐 chmod 600，避免 key 进入 shell 历史）
    cp llm_config.example.json llm_config.json
    # 编辑 llm_config.json，填入 api_key
    chmod 600 llm_config.json
    python3 webui.py --llm deepseek

    # 或通用 OpenAI 兼容写法
    export LLM_BASE=https://api.deepseek.com/v1
    export LLM_MODEL=deepseek-chat
    export LLM_API_KEY=sk-xxxx

    # 本地 Ollama：
    export LLM_BASE=http://127.0.0.1:11434/v1
    export LLM_MODEL=qwen2.5:7b
    export LLM_API_KEY=ollama
"""

import argparse
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
HTML_FILE = os.path.join(HERE, "webui.html")
CERT_FILE = os.path.join(HERE, "webui_cert.pem")
KEY_FILE = os.path.join(HERE, "webui_key.pem")

RYU_BASE = os.environ.get("RYU_BASE", "http://127.0.0.1:8080").rstrip("/")

DEEPSEEK_PRESET = {
    "base": "https://api.deepseek.com/v1",
    "model": "deepseek-chat",
}
LLM_CONFIG_FILE = os.path.join(HERE, "llm_config.json")
LLM_BASE = ""
LLM_MODEL = DEEPSEEK_PRESET["model"]
LLM_KEY = ""
LLM_ENABLED = False
LLM_PROVIDER = "none"


def load_llm_config():
    """读取 llm_config.json + 环境变量。

    优先级：llm_config.json < 环境变量 < 命令行（命令行在 main() 里覆盖）。
    环境变量支持：
      DEEPSEEK_API_KEY（推荐）或 LLM_API_KEY
      LLM_BASE / LLM_MODEL（可选）
    """
    global LLM_BASE, LLM_MODEL, LLM_KEY, LLM_ENABLED, LLM_PROVIDER

    cfg = {}
    if os.path.exists(LLM_CONFIG_FILE):
        try:
            with open(LLM_CONFIG_FILE, "r", encoding="utf-8") as fp:
                cfg = json.load(fp) or {}
        except Exception as exc:  # noqa: BLE001
            print("[llm] 读取 %s 失败：%s" % (LLM_CONFIG_FILE, exc), file=sys.stderr)

    provider = str(cfg.get("provider") or "").strip().lower()
    base = str(cfg.get("base") or "").strip().rstrip("/")
    model = str(cfg.get("model") or "").strip()
    key = str(cfg.get("api_key") or "").strip()
    enabled = bool(cfg.get("enabled", True))

    env_base = os.environ.get("LLM_BASE", "").strip().rstrip("/")
    env_model = os.environ.get("LLM_MODEL", "").strip()
    env_key = (
        os.environ.get("LLM_API_KEY")
        or os.environ.get("DEEPSEEK_API_KEY")
        or ""
    ).strip()
    if env_base:
        base = env_base
    if env_model:
        model = env_model
    if env_key:
        key = env_key

    # DeepSeek 预设：只给了 key、没给 base 时自动补 base/model
    if provider == "deepseek" or (key and not base):
        if not base:
            base = DEEPSEEK_PRESET["base"]
        if not model:
            model = DEEPSEEK_PRESET["model"]
        provider = "deepseek"
    if not model:
        model = DEEPSEEK_PRESET["model"]

    LLM_BASE = base
    LLM_MODEL = model
    LLM_KEY = key
    LLM_ENABLED = bool(enabled and base and key)
    if not LLM_ENABLED:
        LLM_PROVIDER = "none"
    elif provider == "deepseek" or "deepseek" in base.lower():
        LLM_PROVIDER = "deepseek"
    elif "11434" in base:
        LLM_PROVIDER = "ollama"
    else:
        LLM_PROVIDER = "openai-compatible"

HOST_RE = re.compile(
    r"h(?:20|1[0-9]|[1-9])"
    r"|10\.0\.0\.(?:20|1[0-9]|[1-9])"
    r"|00:00:00:00:00:(?:0[1-9]|1[0-9]|20)",
    re.I,
)


# ============================== 主机/源解析 ==============================
def host_to_ip(host):
    """hN -> 10.0.0.N"""
    return "10.0.0.%d" % int(host[1:])


def host_to_mac(host):
    """hN -> 00:00:00:00:00:NN（本实验统一用 --mac 的约定）"""
    return "00:00:00:00:00:%02x" % int(host[1:])


def host_from_token(tok):
    """h1 / 10.0.0.1 / 00:00:00:00:00:01 -> h1"""
    if not tok:
        return None
    tok = tok.strip()
    low = tok.lower()

    if re.fullmatch(r"h(?:20|1[0-9]|[1-9])", low):
        return low
    m = re.fullmatch(r"10\.0\.0\.(20|1[0-9]|[1-9])", low)
    if m:
        return "h%d" % int(m.group(1))
    m = re.fullmatch(r"00:00:00:00:00:(0[1-9]|1[0-9]|20)", low)
    if m:
        return "h%d" % int(m.group(1))
    return None


def extract_source(text):
    """从一句话里找第一台主机（hN / IP / MAC）"""
    for m in HOST_RE.finditer(text):
        host = host_from_token(m.group(0))
        if host:
            return host
    return None


# ============================== 规则解析 ==============================
def parse_command(text, last_source=None):
    """把常用自然语言映射成 action；失败返回 None。"""
    t = (text or "").strip()
    if not t:
        return None

    src = extract_source(t)

    if re.search(r"清除|清空|停止|停掉|关闭|关掉|删除|clear|stop|reset", t, re.I):
        return {"action": "clear", "src": None}

    if re.search(r"泛洪|风暴|flood", t, re.I):
        return {"action": "flood", "src": None}

    # “查看广播树”“显示树”是看树，不是建树
    if re.search(r"查看|显示|看看|show|view", t, re.I) and re.search(
        r"树|规则|tree", t, re.I
    ):
        return {"action": "tree", "src": None}

    if re.search(r"状态|拓扑|情况|怎么样|多少|status|info", t, re.I) and not re.search(
        r"建树|构建|广播|生成|发送|build|broadcast", t, re.I
    ):
        return {"action": "status", "src": None}

    if re.search(r"查看|显示|树|tree", t, re.I) and not re.search(
        r"建树|构建|广播|生成|发送|build|broadcast", t, re.I
    ):
        return {"action": "tree", "src": None}

    if src or re.search(
        r"建树|构建|广播|生成|发送|开始|build|broadcast|源", t, re.I
    ):
        s = src or last_source
        if not s:
            return {
                "action": "error",
                "message": "请告诉我要用哪台主机作为源，例如：以 h1 为源建树。",
            }
        return {"action": "build", "src": s}

    return None


# ============================== 可选 LLM ==============================
LLM_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "build_broadcast",
            "description": "以指定源主机建立 Kruskal 广播树并下发流表",
            "parameters": {
                "type": "object",
                "properties": {
                    "src": {
                        "type": "string",
                        "description": "源主机，如 h1、h5、10.0.0.1",
                    }
                },
                "required": ["src"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clear_broadcast",
            "description": "清除本应用的广播流表，停止广播业务",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_status",
            "description": "查看交换机/链路/主机数量、是否已建树",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_tree",
            "description": "查看当前广播树的边和每台交换机的规则",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "flood_control",
            "description": "对照组：安装 OFPP_FLOOD 泛洪规则（会广播风暴，仅实验用）",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

LLM_SYSTEM = """你是 SDN 广播业务助手。把用户的话转换成且仅转换成一次工具调用。
规则：
- 建树/广播/发送/以某台主机为源 -> build_broadcast(src)
- 清除/停止/关闭广播 -> clear_broadcast()
- 查看状态/拓扑/多少台 -> get_status()
- 查看树/显示树/规则 -> get_tree()
- 泛洪/风暴/对照 -> flood_control()
- src 只能是 h1..h20 或 10.0.0.1..10.0.0.20；用户没说源就不要猜，返回纯文本请用户补充。
不要编造执行结果，只调用工具。"""


def _llm_post(payload, timeout=30):
    """向 OpenAI 兼容接口发 POST；DeepSeek / Ollama / 其他兼容网关通用。"""
    req = urllib.request.Request(
        LLM_BASE + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + LLM_KEY,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _http_error_text(exc):
    """把 DeepSeek 的 HTTP 错误翻译成能直接照着排查的中文提示。"""
    try:
        raw = exc.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        raw = ""
    hints = {
        401: "API Key 无效或未授权：检查 sk- 是否复制完整、是否属于当前账号。",
        402: "账户余额不足：请到 platform.deepseek.com 充值。",
        404: "接口地址不对：DeepSeek 用 https://api.deepseek.com/v1，模型用 deepseek-chat。",
        429: "请求过快或额度受限：稍后再试，或检查账户额度。",
        400: "请求参数错误：确认模型是 deepseek-chat，且账号支持 Function Calling。",
        500: "DeepSeek 服务端错误，稍后再试。",
        503: "DeepSeek 服务繁忙，稍后再试。",
    }
    msg = "HTTP %s" % exc.code
    if raw:
        msg += "：" + raw[:400]
    hint = hints.get(exc.code)
    if hint:
        msg += "（%s）" % hint
    return msg


def llm_ping():
    """测试 API Key / 模型 / 网络是否可用，不消耗太多 token。"""
    if not LLM_ENABLED:
        return {
            "ok": False,
            "message": "LLM 未启用。请设置 DEEPSEEK_API_KEY，或启动时加 "
            "--llm deepseek --llm-key sk-...",
        }
    t0 = time.time()
    payload = {
        "model": LLM_MODEL,
        "messages": [{"role": "user", "content": "只回复 OK"}],
        "max_tokens": 5,
        "temperature": 0,
    }
    try:
        data = _llm_post(payload, timeout=25)
        message = ((data.get("choices") or [{}])[0].get("message") or {})
        content = (message.get("content") or "").strip()
        return {
            "ok": True,
            "message": "%s 可用（%s，%.0f ms）"
            % (LLM_PROVIDER, LLM_MODEL, (time.time() - t0) * 1000),
            "reply": content,
            "provider": LLM_PROVIDER,
            "model": LLM_MODEL,
            "base": LLM_BASE,
        }
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "message": "LLM 调用失败：" + _http_error_text(exc),
            "provider": LLM_PROVIDER,
            "model": LLM_MODEL,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "message": "LLM 调用失败：%s（检查网络、LLM_BASE、API Key）" % exc,
            "provider": LLM_PROVIDER,
            "model": LLM_MODEL,
        }


def llm_parse(text, last_source=None):
    """可选：OpenAI 兼容 tool calling。未配置返回 None，走规则解析。"""
    if not LLM_ENABLED:
        return None
    payload = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": LLM_SYSTEM},
            {"role": "user", "content": text},
        ],
        "tools": LLM_TOOLS,
        "tool_choice": "auto",
        "temperature": 0,
    }
    try:
        data = _llm_post(payload, timeout=30)
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        calls = msg.get("tool_calls") or []
        if not calls:
            content = (msg.get("content") or "").strip()
            if content:
                return {"action": "reply", "message": content}
            return {
                "action": "reply",
                "message": "LLM 没有返回工具调用，请换个说法，例如：以 h1 为源建树。",
            }

        fn = calls[0].get("function") or {}
        name = fn.get("name")
        raw_args = fn.get("arguments") or "{}"
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError:
                args = {}
        else:
            args = raw_args or {}

        if name == "build_broadcast":
            src = host_from_token(str(args.get("src", ""))) or extract_source(
                str(args.get("src", ""))
            )
            if not src:
                return {
                    "action": "reply",
                    "message": "请告诉我是哪台主机作为源，例如：以 h1 为源建树。",
                }
            return {"action": "build", "src": src}
        if name == "clear_broadcast":
            return {"action": "clear"}
        if name == "get_status":
            return {"action": "status"}
        if name == "get_tree":
            return {"action": "tree"}
        if name == "flood_control":
            return {"action": "flood"}
        return {
            "action": "error",
            "message": "LLM 返回了未知工具：%s" % name,
        }
    except urllib.error.HTTPError as exc:
        return {"action": "error", "message": "LLM 调用失败：" + _http_error_text(exc)}
    except Exception as exc:  # noqa: BLE001
        return {
            "action": "error",
            "message": "LLM 调用失败：%s（检查网络、LLM_BASE、API Key）" % exc,
        }


# ============================== Ryu REST 代理 ==============================
def ryu_get(path):
    url = RYU_BASE + path
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw)
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return {"错误": "Ryu 返回 HTTP %s" % exc.code}
    except urllib.error.URLError as exc:
        return {
            "错误": "Ryu 不可达：%s（确认 ryu-manager 已启动，8080 未被占用）"
            % exc.reason
        }
    except Exception as exc:  # noqa: BLE001
        return {"错误": "调用 Ryu 失败：%s" % exc}


def _err(result):
    if isinstance(result, dict):
        return result.get("错误")
    return None


def execute(cmd):
    """执行解析出来的动作，返回给前端的 JSON。"""
    action = cmd.get("action")

    if action == "reply":
        return {
            "ok": True,
            "action": "reply",
            "message": cmd.get("message", ""),
        }

    if action == "build":
        src = cmd.get("src")
        if not src:
            return {"ok": False, "action": "build", "message": "缺少源主机。"}
        ip = host_to_ip(src)
        mac = host_to_mac(src)

        # 优先按 IP 建树；如果 Ryu 还没学到 h1 的 IPv4，
        # 自动回退到 --mac 拓扑约定的 MAC，避免页面误报“源主机未发现”。
        result = ryu_get("/bcast/build?src=" + urllib.parse.quote(ip))
        err = _err(result)
        used_mac = False
        if err:
            result = ryu_get("/bcast/build?src=" + urllib.parse.quote(mac))
            err = _err(result)
            used_mac = True
        if err:
            return {
                "ok": False,
                "action": "build",
                "src": src,
                "src_ip": ip,
                "message": err,
            }

        tree = ryu_get("/bcast/tree")
        tree_err = _err(tree)
        if tree_err:
            tree = None
        msg = "已为 %s（%s%s）建树：%s 条树边，%s 条 FlowMod，总权重 %s。" % (
            src,
            ip,
            " / " + mac if used_mac else "",
            len((tree or {}).get("边", [])),
            result.get("FlowMod_合计", "—"),
            (result.get("Kruskal") or {}).get("总权重", "—"),
        )
        return {
            "ok": True,
            "action": "build",
            "src": src,
            "src_ip": ip,
            "src_mac": mac,
            "message": msg,
            "result": result,
            "tree": tree,
        }

    if action == "clear":
        result = ryu_get("/bcast/clear")
        err = _err(result)
        if err:
            return {"ok": False, "action": "clear", "message": err}
        return {
            "ok": True,
            "action": "clear",
            "message": "已清理 %s 台交换机的广播流表。"
            % result.get("已清理流表的交换机数", "—"),
            "result": result,
        }

    if action == "status":
        result = ryu_get("/bcast/status")
        err = _err(result)
        if err:
            return {"ok": False, "action": "status", "message": err}
        msg = "交换机 %s 台 / 链路 %s 条 / 主机 %s 台；已建树：%s。" % (
            result.get("交换机", "—"),
            result.get("链路", "—"),
            result.get("主机", "—"),
            "是" if result.get("是否已建树") else "否",
        )
        return {"ok": True, "action": "status", "message": msg, "data": result}

    if action == "tree":
        result = ryu_get("/bcast/tree")
        err = _err(result)
        if err:
            return {"ok": False, "action": "tree", "message": err}
        n = len(result.get("边", []))
        return {
            "ok": True,
            "action": "tree",
            "message": "当前广播树：%d 条边，根交换机 %s。"
            % (n, result.get("根交换机", "—")),
            "tree": result,
        }

    if action == "flood":
        result = ryu_get("/bcast/flood")
        err = _err(result)
        if err:
            return {"ok": False, "action": "flood", "message": err}
        return {
            "ok": True,
            "action": "flood",
            "message": "已安装 OFPP_FLOOD 对照规则：%s 台交换机。"
            " 4×5 网格有 12 个环，广播会风暴，请只发 1~2 个包并尽快清除。"
            % result.get("已下发规则的交换机数", "—"),
            "result": result,
        }

    if action == "error":
        return {"ok": False, "action": "error", "message": cmd.get("message", "出错了")}

    return {"ok": False, "action": "unknown", "message": "不支持的命令。"}


# ============================== HTTP/HTTPS 服务 ==============================
class Handler(BaseHTTPRequestHandler):
    server_version = "SDNBroadcastUI/1.0"

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            try:
                with open(HTML_FILE, "rb") as fp:
                    body = fp.read()
                self._send(200, body, "text/html; charset=utf-8")
            except OSError as exc:
                self._send(500, ("页面缺失：%s" % exc).encode("utf-8"), "text/plain")
            return
        if path == "/api/health":
            self._json(
                {
                    "ok": True,
                    "ryu": RYU_BASE,
                    "llm": LLM_ENABLED,
                    "llm_provider": LLM_PROVIDER,
                    "llm_model": LLM_MODEL,
                    "llm_base": LLM_BASE,
                    "llm_key_set": bool(LLM_KEY),
                }
            )
            return
        if path == "/api/llm/test":
            self._json(llm_ping())
            return
        if path == "/api/status":
            self._json(ryu_get("/bcast/status"))
            return
        if path == "/api/tree":
            self._json(ryu_get("/bcast/tree"))
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        self._json({"错误": "not found"}, 404)

    def do_POST(self):  # noqa: N802
        if self.path.split("?", 1)[0] != "/api/command":
            self._json({"错误": "not found"}, 404)
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(n)
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:  # noqa: BLE001
            self._json({"ok": False, "message": "请求体不是合法 JSON。"}, 400)
            return

        text = (data.get("text") or "").strip()
        last_source = data.get("last_source")
        cmd = parse_command(text, last_source)
        if cmd is None:
            cmd = llm_parse(text, last_source)
        if cmd is None:
            self._json(
                {
                    "ok": False,
                    "message": "没听懂。可以试试：以 h1 为源建树 / 查看状态 / 清除广播 / 泛洪对照。",
                }
            )
            return
        try:
            self._json(execute(cmd))
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "message": "执行失败：%s" % exc}, 500)


def ensure_cert():
    if os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE):
        return
    print("[cert] 生成自签名证书 ...")
    base = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "365",
        "-keyout",
        KEY_FILE,
        "-out",
        CERT_FILE,
        "-subj",
        "/C=CN/ST=Local/L=Local/O=SDN-Lab/CN=sdn-lab",
    ]
    try:
        san_ips = ["127.0.0.1"]
        for ip in lan_ips():
            if ip not in san_ips:
                san_ips.append(ip)
        san = "DNS:localhost" + "".join(",IP:" + ip for ip in san_ips)
        subprocess.run(
            base + ["-addext", "subjectAltName=" + san],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        subprocess.run(base, check=True)


def lan_ips():
    ips = set()
    # hostname -I 能看到真实网卡 IP；getaddrinfo 往往只返回 127.0.1.1
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=2)
        for ip in out.split():
            if ip and ":" not in ip and not ip.startswith("127."):
                ips.add(ip)
    except Exception:  # noqa: BLE001
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except Exception:  # noqa: BLE001
        pass
    return sorted(ips)


def apply_llm_args(args):
    """命令行参数覆盖 config/env。"""
    global LLM_BASE, LLM_MODEL, LLM_KEY, LLM_ENABLED, LLM_PROVIDER

    # 没有传任何 LLM 参数时，保留 llm_config.json / 环境变量的结果
    # （包括 enabled:false 这种显式关闭）
    if not any([args.llm, args.llm_base, args.llm_model, args.llm_key]):
        return

    if args.llm == "none":
        LLM_KEY = ""
        LLM_ENABLED = False
        LLM_PROVIDER = "none"
        return

    if args.llm == "deepseek":
        LLM_BASE = DEEPSEEK_PRESET["base"]
        LLM_MODEL = DEEPSEEK_PRESET["model"]
    elif args.llm == "ollama":
        LLM_BASE = "http://127.0.0.1:11434/v1"
        LLM_MODEL = "qwen2.5:7b"
        if not LLM_KEY:
            LLM_KEY = "ollama"

    if args.llm_base:
        LLM_BASE = args.llm_base.rstrip("/")
    if args.llm_model:
        LLM_MODEL = args.llm_model
    if args.llm_key:
        LLM_KEY = args.llm_key

    if not LLM_BASE and LLM_KEY:
        LLM_BASE = DEEPSEEK_PRESET["base"]
    if not LLM_MODEL:
        LLM_MODEL = DEEPSEEK_PRESET["model"]

    LLM_ENABLED = bool(LLM_BASE and LLM_KEY)
    if not LLM_ENABLED:
        LLM_PROVIDER = "none"
    elif "deepseek" in LLM_BASE.lower():
        LLM_PROVIDER = "deepseek"
    elif "11434" in LLM_BASE:
        LLM_PROVIDER = "ollama"
    else:
        LLM_PROVIDER = "openai-compatible"


def main():
    global RYU_BASE
    ap = argparse.ArgumentParser(description="SDN 广播业务 HTTPS 控制台")
    ap.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0")
    ap.add_argument("--port", type=int, default=8443, help="HTTPS 端口，默认 8443")
    ap.add_argument("--ryu", default=RYU_BASE, help="Ryu REST 地址")
    ap.add_argument(
        "--llm",
        choices=["deepseek", "ollama", "openai", "none"],
        default=None,
        help="LLM 预设：deepseek / ollama / openai / none",
    )
    ap.add_argument("--llm-base", default=None, help="OpenAI 兼容 base URL")
    ap.add_argument("--llm-model", default=None, help="模型名，DeepSeek 用 deepseek-chat")
    ap.add_argument("--llm-key", default=None, help="API Key（建议用环境变量，避免留在 shell 历史）")
    ap.add_argument("--llm-test", action="store_true", help="测试 LLM 配置后退出")
    args = ap.parse_args()
    RYU_BASE = args.ryu.rstrip("/")

    load_llm_config()
    apply_llm_args(args)

    if args.llm_test:
        print(json.dumps(llm_ping(), ensure_ascii=False, indent=2))
        return

    ensure_cert()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT_FILE, KEY_FILE)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)

    print("=" * 64)
    print("SDN 广播业务控制台已启动")
    print("  本机:   https://127.0.0.1:%d/" % args.port)
    for ip in lan_ips():
        print("  局域网: https://%s:%d/" % (ip, args.port))
    print("  Ryu:    %s" % RYU_BASE)
    if LLM_ENABLED:
        print("  LLM:    %s / %s（Key 已配置）" % (LLM_PROVIDER, LLM_MODEL))
        print("  自然语言: 规则解析 + LLM")
    else:
        print("  LLM:    未配置（用 --llm deepseek --llm-key sk-... 或设置 DEEPSEEK_API_KEY）")
        print("  自然语言: 规则解析")
    print("  证书:   %s（自签名，浏览器需点“继续访问”）" % CERT_FILE)
    print("=" * 64)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[stop] 已停止")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
