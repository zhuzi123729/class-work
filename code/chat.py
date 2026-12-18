#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
chat.py —— 用自然语言（对话）控制 task7_bcast.py 广播控制器

它不碰交换机，只做三件事：
    1) 把用户的话 + 工具说明书（JSON Schema）发给 LLM；
    2) 拿到 LLM 返回的"工具调用"，用 HTTP 请求转给你的 Ryu 控制器；
    3) 把结果原样喂回 LLM，让它继续推理或给出中文回答。

依赖：只用 Python 3 标准库（urllib），不需要 pip 安装任何东西。

三种用法
--------
1) 本地 Ollama（不联网、免费、可离线演示）
       ollama serve                       # 另开一个终端
       ollama pull qwen2.5:7b
       python3 chat.py                    # 默认就是 ollama 预设

2) DeepSeek（国内可直连，推荐用于答辩现场）
       python3 chat.py --preset deepseek --api-key sk-xxxxxxxx
       # 或：export LLM_API_KEY=sk-xxxx ; python3 chat.py --preset deepseek

3) 任意 OpenAI 兼容接口（通义 / 智谱 / OpenAI / 自建网关）
       python3 chat.py --llm-base https://api.xxx.com/v1 \
                       --model 模型名 --api-key sk-xxxxxxxx

4) 只问一句（适合写进演示脚本）
       python3 chat.py --preset deepseek --once "以 10.0.0.1 为源把广播树建起来"

其他可选参数
    --preset {ollama,deepseek}        一键配置模型来源
    --base   http://127.0.0.1:8080    Ryu 控制器的 REST 地址
    --list-tools                      只打印工具清单（不联网），可贴进报告

优先级：命令行参数 > 环境变量 > --preset 预设 > 内置默认。
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- 默认配置
DEFAULT_BASE = "http://127.0.0.1:8080"

# 预设：一条 --preset 就配好「接口地址 + 模型名 + 密钥占位」
# 命令行参数与环境变量仍然优先（见文件顶部说明的优先级）
PRESETS = {
    "deepseek": {
        "llm_base": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "key": "",                    # 必须用 --api-key 或 LLM_API_KEY 提供
    },
    "ollama": {
        "llm_base": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "key": "ollama",              # Ollama 不校验 key
    },
}
DEFAULT_PRESET = "ollama"

TIMEOUT_RYU = 10          # 秒；建树要算 Kruskal + 下发流表，给宽一点
TIMEOUT_LLM = 90          # 秒；7B 模型在 CPU 上生成一段话可能要几十秒
MAX_TOOL_ROUNDS = 6       # 一次提问里最多允许几轮工具调用，防止死循环
MAX_HISTORY = 24          # 保留多少条历史消息（控制 token 消耗）

IP_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}$")


# ---------------------------------------------------------------- 工具清单
# 这是整个项目里唯一"给 AI 看的说明书"。
# 每一项都必须对应控制器里真实存在的 REST 端点，否则模型会调用一个 404。
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_status",
            "description": "查看网络现状：交换机数、链路数、是否已建树、当前模式、根在哪。"
                           "在做任何修改之前，应当先调用它确认现状。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "build_tree",
            "description": "以某台主机为源，用 Kruskal 算最小生成树、裁剪成广播树，并下发流表。"
                           "成功后每台主机会恰好收到一份广播。",
            "parameters": {
                "type": "object",
                "properties": {
                    "src": {
                        "type": "string",
                        "description": "源主机的 IPv4 地址（如 10.0.0.1）或 MAC 地址，"
                                       "二者都可，但必须是已连在拓扑上的主机。",
                    }
                },
                "required": ["src"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_tree",
            "description": "读取当前广播树：根交换机、树的边列表、总权重、深度。"
                           "用于执行 build_tree 之后自检，或在用户问'树长什么样'时回答。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "flood_mode",
            "description": "对照实验用：清掉广播树，改成让所有交换机用 OFPP_FLOOD 泛洪。"
                           "本拓扑有 12 个独立环，泛洪会产生广播风暴与重复包，"
                           "仅用于演示'为什么必须用生成树'。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clear_all",
            "description": "清空本应用下发的全部流表（按 cookie 精确删除，不影响其它应用），"
                           "网络回到未配置状态。演示出错时用它复原。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

SYSTEM_PROMPT = """你是一个 SDN（软件定义网络）控制助手，负责用中文帮助用户操作一个基于 Ryu 的广播业务控制器。

规则：
1. 只能调用给定工具，不许编造工具名或参数；参数必须来自用户的话或工具返回结果。
2. 用户提到"建树/开通广播/开始广播"→ 调用 build_tree；"看状态/现在怎么样"→ get_status；
   "树长什么样/有哪些边"→ get_tree；"清掉/复原/停止"→ clear_all；"泛洪对照"→ flood_mode。
3. 做修改之前，如果不知道现状，先调用 get_status，不要假设拓扑大小或源主机。
4. 不要声称"已完成"除非工具返回里确实有成功标志；工具报错时如实告诉用户错误内容。
5. 回答要简洁（3~6 句），并复述你实际调用了哪个工具、什么参数、返回的关键数字
   （例如"树边数 19、FlowMod 合计 20、耗时 3.2 ms"）。
6. 涉及原理时用大白话解释，英文术语后面用括号给出中文。
"""


# ---------------------------------------------------------------- HTTP 小工具
def _ryu(path):
    """向 Ryu 的 REST 端点发 GET，永远返回一个 dict（出错也返回 dict）。"""
    url = base_url + path
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_RYU) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:                      # 404 / 500
        body = e.read().decode("utf-8", "replace")
        return {"错误": "控制器返回 HTTP %s" % e.code, "详情": body[:400]}
    except urllib.error.URLError as e:                       # 连不上
        return {"错误": "连不上控制器（%s）" % url, "详情": str(e.reason)}
    except Exception as e:                                   # 超时等
        return {"错误": "请求失败", "详情": "%s: %s" % (type(e).__name__, e)}

    try:
        return json.loads(raw)
    except Exception:
        return {"错误": "控制器返回的不是 JSON", "原始内容": raw[:400]}


def _llm_chat(messages):
    """调用 OpenAI 兼容的 /chat/completions。"""
    payload = {
        "model": model_name,
        "messages": messages,
        "tools": TOOLS,
        "tool_choice": "auto",
        "temperature": 0,          # 控制类任务要确定性，不要"创意"
        "stream": False,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = llm_base.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", "Bearer " + api_key)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_LLM) as resp:
            return json.loads(resp.read().decode("utf-8", "replace")), None
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        return None, "LLM 返回 HTTP %s：%s" % (e.code, body[:300])
    except urllib.error.URLError as e:
        return None, ("连不上 LLM（%s）。本地模型请先运行 `ollama serve`；"
                      "云端请检查 --llm-base / --api-key。" % e.reason)
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, e)


# ---------------------------------------------------------------- 执行工具
def execute(name, args):
    """把模型请求翻译成对 Ryu 的真实 HTTP 调用。这里是唯一的安全边界。"""
    if name == "get_status":
        return _ryu("/bcast/status")
    if name == "get_tree":
        return _ryu("/bcast/tree")
    if name == "flood_mode":
        return _ryu("/bcast/flood")
    if name == "clear_all":
        return _ryu("/bcast/clear")
    if name == "build_tree":
        src = str(args.get("src", "")).strip()
        if not (IP_RE.match(src) or MAC_RE.match(src)):
            return {
                "错误": "参数 src 不合法：%r" % src,
                "提示": "src 必须是主机 IPv4 地址（如 10.0.0.1）或 MAC 地址；"
                        "不确定有哪些主机时先调用 get_status。",
            }
        return _ryu("/bcast/build?src=" + urllib.parse.quote(src, safe=""))
    return {"错误": "未允许的工具：%s" % name, "提示": "只允许调用清单里的工具。"}


# ---------------------------------------------------------------- 对话
def _trim(messages):
    """丢掉过老的历史，但绝不能把一条 tool 结果和它的 assistant 请求拆散。"""
    if len(messages) <= MAX_HISTORY + 1:
        return messages
    messages = [messages[0]] + messages[-(MAX_HISTORY):]     # messages[0] 是 system
    while len(messages) > 1 and messages[1].get("role") == "tool":
        messages.pop(1)
    return messages


def run_turn(messages, user_text):
    """一轮完整对话：可能包含多轮工具调用，最后返回模型的中文回答。"""
    messages.append({"role": "user", "content": user_text})
    for _ in range(MAX_TOOL_ROUNDS):
        resp, err = _llm_chat(messages)
        if err:
            messages.pop()                      # 这一问没成功，撤掉以免污染历史
            return "（模型调用失败）" + err

        choices = resp.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        tool_calls = msg.get("tool_calls") or []

        if tool_calls:
            # 先把 assistant 的"我要调工具"消息放回历史，否则下一轮上下文断裂
            messages.append({
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": tool_calls,
            })
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                print("  [工具] %s(%s)" % (name, json.dumps(args, ensure_ascii=False)))
                result = execute(name, args)
                shown = json.dumps(result, ensure_ascii=False)
                print("  [返回] " + (shown[:180] + "…" if len(shown) > 180 else shown))
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": shown,
                })
            continue                             # 让模型读结果，决定下一步

        text = (msg.get("content") or "").strip() or "（模型没有给出内容）"
        messages.append({"role": "assistant", "content": text})
        return text

    return "（工具调用超过 %d 轮，已中止；请把问题拆小一点再试）" % MAX_TOOL_ROUNDS


# ---------------------------------------------------------------- 入口
base_url = DEFAULT_BASE
llm_base = PRESETS[DEFAULT_PRESET]["llm_base"]
model_name = PRESETS[DEFAULT_PRESET]["model"]
api_key = PRESETS[DEFAULT_PRESET]["key"]


def main():
    global base_url, llm_base, model_name, api_key

    ap = argparse.ArgumentParser(
        description="用自然语言控制 Ryu 广播控制器（工具调用 + REST）")
    ap.add_argument("--preset", choices=sorted(PRESETS), default=None,
                    help="一键配置模型来源：deepseek 或 ollama（省略则读 LLM_PRESET，再不行用 %s）"
                         % DEFAULT_PRESET)
    ap.add_argument("--base", default=None,
                    help="Ryu 控制器地址，默认 %s" % DEFAULT_BASE)
    ap.add_argument("--llm-base", default=None,
                    help="LLM 接口地址，默认随 --preset")
    ap.add_argument("--model", default=None,
                    help="模型名，默认随 --preset")
    ap.add_argument("--api-key", default=None,
                    help="API Key（DeepSeek 必填；本地 Ollama 无需）")
    ap.add_argument("--once", metavar="问题", help="只问一句就退出")
    ap.add_argument("--list-tools", action="store_true", help="打印工具清单（JSON）后退出")
    args = ap.parse_args()

    # 优先级：命令行 > 环境变量 > --preset 预设 > 内置默认
    preset_name = args.preset or os.environ.get("LLM_PRESET") or DEFAULT_PRESET
    preset = PRESETS.get(preset_name, PRESETS[DEFAULT_PRESET])

    base_url = args.base or os.environ.get("BCAST_BASE") or DEFAULT_BASE
    llm_base = args.llm_base or os.environ.get("LLM_BASE") or preset["llm_base"]
    model_name = args.model or os.environ.get("LLM_MODEL") or preset["model"]
    api_key = args.api_key or os.environ.get("LLM_API_KEY") or preset["key"]

    if args.list_tools:          # 纯离线，先于一切网络检查
        print(json.dumps(TOOLS, ensure_ascii=False, indent=2))
        return 0

    if preset_name == "deepseek" and not api_key:
        print("⚠ 使用 deepseek 预设但没有提供密钥。")
        print("  请用 --api-key sk-xxxx 或先 export LLM_API_KEY=sk-xxxx")
        return 2

    print("=" * 62)
    print("广播控制器对话助手   （Ctrl-C 或输入 退出 结束）")
    print("  Ryu : %s" % base_url)
    print("  LLM : %s   模型 %s   预设 %s" % (llm_base, model_name, preset_name))
    print("  密钥: %s" % ("已提供" if api_key else "未提供（本地模型可忽略）"))
    print("=" * 62)

    snap = _ryu("/bcast/status")
    if "错误" in snap:
        print("⚠ 控制器暂时没响应：%s" % json.dumps(snap, ensure_ascii=False))
        print("  （可以继续提问，助手会在你要求时再试）")
    else:
        print("控制器在线，当前状态：%s" % json.dumps(snap, ensure_ascii=False)[:400])

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    if args.once:
        print("\n你：%s" % args.once)
        print("\nAI：%s" % run_turn(messages, args.once))
        return 0

    while True:
        try:
            q = input("\n你：").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见。")
            return 0
        if not q:
            continue
        if q.lower() in ("退出", "结束", "quit", "exit", "q"):
            print("再见。")
            return 0

        answer = run_turn(messages, q)
        print("\nAI：%s" % answer)
        messages[:] = _trim(messages)


if __name__ == "__main__":
    sys.exit(main())
