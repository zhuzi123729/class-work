# SDN 广播业务 · AI 自然语言控制（PROJECT #2）

在 **Mininet + Ryu + Open vSwitch** 上实现的 4×5 网格广播业务：用 **Kruskal 最小生成树**计算广播树，按树给 20 台交换机下发流表（而不是 `OFPP_FLOOD` 泛洪），并提供 **自然语言控制**（命令行 `chat.py` 与 HTTPS 网页控制台 `webui.py`）。

- 拓扑：s1~s20 + h1~h20，31 条交换机间链路，12 个独立环
- 算法：Kruskal（并查集）→ BFS 定根 → 每台交换机一条广播流表
- 下发：Change Set 增量下发，拓扑不变重建 = 0 条 FlowMod
- 控制：自然语言 → 规则解析 / LLM tool calling → Ryu REST → 流表
- 对照：`OFPP_FLOOD` 泛洪实验（12 个环会产生广播风暴）

## 架构

```
自然语言（"以 h1 为源建树" / "看看现在状态"）
        │
        ├─ 规则解析（离线、确定、无需 API Key）──────────────┐
        │                                                   │
        └─ LLM（OpenAI 兼容 tool calling，可选 DeepSeek / Ollama） │
                                                            ▼
                                         Ryu REST /bcast/*  （127.0.0.1:8080）
                                                            │
                                                            ▼
                              task7_bcast.py（Kruskal + BFS + Change Set + 流表）
                                                            │
                                                            ▼
                                 OpenFlow 1.3 交换机（OVS）→ 只沿树转发
```

## 目录结构

```
.
├── start_all.sh              # 一键启动 Ryu + Mininet + WebUI（三个 GNOME 标签页）
├── stop_all.sh               # 一键停止并清理
├── code/
│   ├── mytopo.py             # 4×5 拓扑：s1~s20、h1~h20、31 条交换机间链路
│   ├── task7_bcast.py        # Ryu 控制器：Kruskal + 广播树 + 流表 + Change Set + REST
│   ├── chat.py               # 命令行自然语言控制器（LLM tool calling + REST）
│   ├── webui.py              # HTTPS 控制台后端（Ryu 代理 + 规则解析 + LLM）
│   ├── webui.html            # HTTPS 单页（输入框 + SVG 拓扑 + 广播树高亮）
│   ├── bcast_send.py         # 主机发 UDP 广播
│   ├── bcast_recv.py         # 主机收广播并统计重复倍数
│   ├── make_weights.py       # 生成赋权文件 link_weights.json
│   ├── link_weights.json     # 链路权重（中心贵、边缘便宜）
│   └── llm_config.example.json
├── docs/
│   ├── 实验步骤.md           # 四组对照实验手册
│   ├── 验收清单.md           # 逐条自检表
│   └── 参考资料清单.md       # 论文 / GitHub / Ryu 源码
└── evidence/                 # 实验截图与日志（按 README.txt 命名）
```

## 环境要求

- Ubuntu 22.04（或其他 Linux）
- Python 3.10+
- Mininet 2.3.0
- Ryu 4.34（`pip install ryu` 或源码安装）
- Open vSwitch 2.17（Mininet 自带）
- OpenFlow 1.3

`chat.py` 与 `webui.py` 仅用 Python 标准库（`urllib` / `http.server`），不需要额外 pip 依赖。

## 快速开始

### 一键启动

```bash
chmod +x start_all.sh stop_all.sh
./start_all.sh
```

会打开三个标签页：Ryu、Mininet、WebUI。随后：

1. 在 Mininet 标签页执行（只学主机，不要用 `pingall`）：
   ```bash
   px ping -c1 -W1 10.0.0.254
   ```
2. 浏览器打开脚本打印的地址：`https://<虚拟机IP>:8443/`（自签名证书，首次访问需点“高级 → 继续访问”）
3. 在网页输入：`以 h1 为源建树`

### 手动启动（三个终端）

```bash
# 终端 1：Ryu 控制器
cd code
ryu-manager --observe-links task7_bcast.py

# 终端 2：Mininet
cd code
sudo mn --custom "$PWD/mytopo.py" --topo mytopo \
  --controller=remote,ip=127.0.0.1,port=6653 \
  --switch ovsk,protocols=OpenFlow13 --mac
# 在 mininet 提示符：
px ping -c1 -W1 10.0.0.254

# 终端 3：HTTPS 控制台
cd code
python3 webui.py
```

### 命令行自然语言控制（chat.py）

```bash
cd code

# 本地 Ollama（免费、可离线，默认预设）
ollama serve
ollama pull qwen2.5:7b
python3 chat.py

# DeepSeek
export LLM_API_KEY=sk-你的Key
python3 chat.py --preset deepseek

# 只问一句
python3 chat.py --preset deepseek --once "以 10.0.0.1 为源把广播树建起来"

# 只看给 AI 的工具清单（不联网）
python3 chat.py --list-tools
```

`chat.py` 暴露 5 个工具，全部映射到 Ryu 的真实 REST 端点：
`get_status` → `/bcast/status`，`build_tree` → `/bcast/build?src=`，`get_tree` → `/bcast/tree`，
`flood_mode` → `/bcast/flood`，`clear_all` → `/bcast/clear`。
模型只决定“调哪个工具、传什么参数”，真正的校验和下发由本地 `execute()` 完成。

## 接入 LLM

不配置 LLM 也能用：`webui.py` 自带**规则解析**，可处理“以 h1 为源建树 / 查看状态 / 清除广播 / 泛洪对照”。

要接 DeepSeek：

```bash
cd code
cp llm_config.example.json llm_config.json
chmod 600 llm_config.json
# 编辑 llm_config.json，填入 api_key
python3 webui.py --llm deepseek
# 或环境变量
export DEEPSEEK_API_KEY=sk-你的Key
python3 webui.py --llm deepseek --llm-test   # 只测 API
```

> **不要提交 `llm_config.json`**：它包含 API Key。`.gitignore` 已把它和证书文件排除。

## REST API（task7_bcast.py）

| 端点 | 作用 |
| --- | --- |
| `GET /bcast/status` | 交换机/链路/主机数量、模式、根主机 |
| `GET /bcast/build?src=<IP或MAC>` | Kruskal 建树 → 广播树 → 下发流表 |
| `GET /bcast/tree` | 当前广播树（根、树边、总权重、深度） |
| `GET /bcast/weights` | 当前链路权重 |
| `GET /bcast/flood` | 对照：切换为 `OFPP_FLOOD` 泛洪（危险，只发 1~2 个包） |
| `GET /bcast/clear` | 按 cookie 清除本应用的流表 |

## 权重模式

| 模式 | 说明 |
| --- | --- |
| `unit` | 所有边权重 1（默认，树总权重 19.0） |
| `file` | 读取 `link_weights.json`（中心贵、边缘便宜，总权重 47.0） |
| `stats` | 读端口 `tx_bytes`，EWMA 平滑后映射到 `[MIN, MAX]` 权重 |

`stats` 模式环境变量：`BCAST_STATS_INTERVAL`（默认 3）、`BCAST_STATS_ALPHA`（0.35）、
`BCAST_STATS_REF`（0=自动归一化）、`BCAST_WEIGHT_MIN` / `BCAST_WEIGHT_MAX`（1 / 10）。

```bash
BCAST_WEIGHT=stats BCAST_STATS_INTERVAL=2 ryu-manager --observe-links task7_bcast.py
curl -s http://127.0.0.1:8080/bcast/weights | python3 -m json.tool
```

## 文档

- [docs/实验步骤.md](docs/实验步骤.md)：基线 / 泛洪 / 树模式 / 增量与赋权 四组实验
- [docs/验收清单.md](docs/验收清单.md)：逐条验收
- [docs/参考资料清单.md](docs/参考资料清单.md)：论文 DOI 与开源项目

## 注意事项

- 4×5 网格有 12 个环，**不要长时间运行 `OFPP_FLOOD`**：广播包会无限复制，可能拖死虚拟机；实验 B 只发 1 个包并在 1~2 秒内 `/bcast/clear`。
- 不要用 `pingall`：380 次探测在内存紧张的 VM 里容易卡死，用 `px ping -c1 -W1 10.0.0.254` 学主机即可。
- 先确认 `free -h` 的 `available` 大于 1 GB 再开 Mininet。
- 流表在交换机上（数据面），控制器只有意图；验证下发是否成功请用 `curl /bcast/tree` 或 `ovs-ofctl -O OpenFlow13 dump-flows`。

## 参考资料

- Prete L., Farina F., Campanella M., Biancini A. *Energy Efficient Minimum Spanning Tree in OpenFlow Networks.* EWSDN 2012. DOI: `10.1109/EWSDN.2012.9`
- AlSaeed Z., Ahmad I., Hussain I. *Multicasting in software defined networks: A comprehensive survey.* JNCA 104 (2018) 61–77. DOI: `10.1016/j.jnca.2017.12.011`
- Kruskal J. B. *On the shortest spanning subtree of a graph and the traveling salesman problem.* Proc. AMS 7(1) (1956) 48–50. DOI: `10.1090/S0002-9939-1956-0078686-7`
- Dalal Y. K., Metcalfe R. M. *Reverse path forwarding of broadcast packets.* CACM 21(12) (1978). DOI: `10.1145/359657.359665`
