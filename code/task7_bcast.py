#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PROJECT #2 / 任务7：广播业务
================================================================
一条完整的业务链路（对应论文 GreenMST 的四段式）：

    拓扑感知  →  建带权图  →  Kruskal 最小生成树  →  翻译成流表  →  Change Set 增量下发

与 GreenMST (Prete et al., EWSDN 2012) 的对应关系：
    论文：LLDP 发现 → 图(active 标记) → Kruskal → Change Set → OFP_PORT_MOD(关端口)
    本文：Ryu 拓扑   → 图(带权重)     → Kruskal → Change Set → OFPFlowMod(match+output)

关键差异（也是本任务相对论文的增量）：
    论文用「端口 admin down」实现树——粒度是整个端口，会同时切断所有流量；
    本文用「流表 match + output」实现树——粒度是"匹配广播的那部分包"，
    因此可以和 project1 的最长路单播业务共存于同一张网。

运行：
    ryu-manager --observe-links task7_bcast.py
    curl 'http://127.0.0.1:8080/bcast/status'
    curl 'http://127.0.0.1:8080/bcast/build?src=10.0.0.1'
    curl 'http://127.0.0.1:8080/bcast/tree'
    curl 'http://127.0.0.1:8080/bcast/clear'

纯算法自测（不需要 Mininet / Ryu 在跑）：
    python3 task7_bcast.py
"""

import json
import os
import time

from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import (CONFIG_DISPATCHER, MAIN_DISPATCHER,
                                    set_ev_cls)
from ryu.lib import hub
from ryu.ofproto import ofproto_v1_3
from ryu.topology import api as topo_api
from ryu.topology import event as topo_event
from ryu.app.wsgi import ControllerBase, WSGIApplication, route
from ryu.lib.packet import ethernet
from webob import Response

# ================== 可调参数 ==================
BCAST_MAC = 'ff:ff:ff:ff:ff:ff'      # 广播目的 MAC
ETH_IP = 0x0800                      # 只看 IPv4（把 ARP 0x0806 排除在外）
FLOW_PRIORITY = 30                   # 业务优先级：> task5 的 10 > table-miss 的 0
COOKIE = 0xbc00000000000000          # 本应用的 cookie（'bc' = broadcast），便于一次性清理
COOKIE_MASK = 0xffffffffffffffff

# 可选：把广播业务进一步收窄到某个 UDP 端口（None = 不限端口，匹配整个 IP 广播）
# 例：SCOPE_UDP_DST = 9999  →  match 里会多出 ip_proto=17, udp_dst=9999
SCOPE_UDP_DST = None

WEIGHT_MODE = os.environ.get('BCAST_WEIGHT', 'unit')   # unit | file | stats
WEIGHT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           'link_weights.json')
STATS_INTERVAL = max(1, int(os.environ.get('BCAST_STATS_INTERVAL', '3')))
STATS_ALPHA = min(0.95, max(0.05, float(
    os.environ.get('BCAST_STATS_ALPHA', '0.35'))))
STATS_REF = max(0.0, float(os.environ.get('BCAST_STATS_REF', '0')))
WEIGHT_MIN = max(0.1, float(os.environ.get('BCAST_WEIGHT_MIN', '1.0')))
WEIGHT_MAX = max(WEIGHT_MIN + 0.1,
                 float(os.environ.get('BCAST_WEIGHT_MAX', '10.0')))
AUTO_REBUILD = os.environ.get('BCAST_AUTO_REBUILD', '0') == '1'
COPY_TO_CONTROLLER = os.environ.get('BCAST_COPY', '0') == '1'


def sym(dpid):
    """交换机编号 → 人类可读的名字（Mininet 里 dpid = 1..20 对应 s1..s20）"""
    return 's%d' % dpid if dpid < 1000 else '0x%x' % dpid


# ================== ① Kruskal：并查集 + 贪心 ==================
class UnionFind(object):
    """并查集（路径压缩 + 按秩合并），Kruskal 判断"会不会成环"靠它"""

    def __init__(self, keys):
        self.parent = {k: k for k in keys}
        self.rank = {k: 0 for k in keys}

    def find(self, x):
        root = x
        while self.parent[root] != root:      # 找到集合的代表元
            root = self.parent[root]
        while self.parent[x] != root:         # 路径压缩：把沿途节点直接挂到根
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        """合并两个集合；若本来就在同一个集合（会成环）返回 False"""
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1
        return True


def kruskal(nodes, edges):
    """Kruskal 最小生成树

    nodes: 顶点集合（交换机 dpid）
    edges: [(权重, u, v), ...]
    返回:  [(u, v, 权重), ...]，共 len(nodes)-1 条边

    排序键同时带上 (u, v)，是为了让"权重相同时"的结果**可复现**——
    这正是 GreenMST 里"全 1 权重"的问题：权重一样时，谁先谁后决定树长什么样，
    这时"最小"其实没有意义（任何生成树都"最小"）。
    """
    uf = UnionFind(nodes)
    tree = []
    for w, u, v in sorted(edges, key=lambda e: (e[0], e[1], e[2])):
        if uf.union(u, v):                    # 不会成环，收下这条边
            tree.append((u, v, w))
            if len(tree) == len(nodes) - 1:   # n 个点只需要 n-1 条边
                break
    return tree


def stats_weight(rate, reference, wmin, wmax):
    """把实时速率（bytes/s）映射到 [wmin, wmax]。

    reference <= 0 表示还没有有效参考值，返回最小权重。
    rate >= reference 时封顶 wmax，避免单条链路把权重拉得无限大。
    """
    if reference <= 0:
        return wmin
    load = max(0.0, min(1.0, rate / reference))
    return wmin + (wmax - wmin) * load


# ================== ② Ryu 应用 ==================
class BroadcastTreeApp(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]
    _CONTEXTS = {'wsgi': WSGIApplication}

    def __init__(self, *args, **kwargs):
        super(BroadcastTreeApp, self).__init__(*args, **kwargs)
        wsgi = kwargs['wsgi']
        wsgi.register(BcastController, {'app': self})

        # ---- 拓扑缓存 ----
        self.dps = {}                # dpid -> datapath（真正发消息用的句柄）
        self.switch_ids = set()      # 拓扑模块当前认为在线的交换机
        self.link_set = set()        # {(小, 大)} 去重后的物理链路
        self.link_port = {}          # (a, b) -> 交换机 a 上朝向 b 的端口号
        self.host_loc = {}           # MAC -> (dpid, port_no)
        self.mac_by_ip = {}          # IP  -> MAC
        self.sw_host_ports = {}      # dpid -> {该交换机下挂主机的端口}

        # ---- 树与流表状态 ----
        self.tree_edges = []         # [(u, v, w)]
        self.parent = {}             # dpid -> 父 dpid（根的父为 None）
        self.children = {}           # dpid -> [子 dpid]
        self.depth = {}              # dpid -> 到根的跳数
        self.specs = {}              # dpid -> ((match键值对), (输出端口,))  ★已下发的内容
        self.root = None             # 源主机所在交换机
        self.src_port = None
        self.src_mac = None
        self.dirty = False
        self.last_metrics = {}
        self.mode = 'none'           # none | tree | flood

        # ---- 权重 ----
        self.weight_mode = WEIGHT_MODE
        self.weight_file = self._load_weight_file()
        self.raw_rate = {}           # (dpid, port) -> 本轮瞬时 bytes/s
        self.smooth_rate = {}        # (dpid, port) -> EWMA 平滑 bytes/s
        self._stats_prev = {}        # (dpid, port) -> (tx_bytes, timestamp)
        self._rate_max = 1.0
        self.stats_alpha = STATS_ALPHA
        self.stats_ref = STATS_REF
        self.weight_min = WEIGHT_MIN
        self.weight_max = WEIGHT_MAX
        if self.weight_mode == 'stats':
            hub.spawn(self._stats_loop)

        self.logger.info('[初始化] 权重模式=%s，参数：优先级=%d cookie=0x%x',
                         self.weight_mode, FLOW_PRIORITY, COOKIE)
        if self.weight_mode == 'stats':
            self.logger.info(
                '[动态权重] 间隔=%ss alpha=%.2f 参考=%s 范围=%.1f~%.1f',
                STATS_INTERVAL, self.stats_alpha,
                ('auto' if self.stats_ref <= 0 else '%.0f B/s' % self.stats_ref),
                self.weight_min, self.weight_max)

    # ---------- 启动时：给每台交换机装 table-miss ----------
    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        datapath = ev.msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        self.dps[datapath.id] = datapath

        # table-miss：不认识的包一律上交控制器（优先级 0，永远排在最后）
        match = parser.OFPMatch()
        actions = [parser.OFPActionOutput(ofproto.OFPP_CONTROLLER,
                                          ofproto.OFPCML_NO_BUFFER)]
        inst = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS,
                                             actions)]
        mod = parser.OFPFlowMod(datapath=datapath, priority=0,
                                match=match, instructions=inst)
        datapath.send_msg(mod)
        self.logger.info('[上线] %s (0x%x)，已连交换机 %d 台',
                         sym(datapath.id), datapath.id, len(self.dps))
        # 交换机重连：如果之前已经建过树，顺手把它该有的规则补回去
        if self.specs and datapath.id in self.specs:
            self._install_rule(datapath.id, self.specs[datapath.id])

    # ---------- 拓扑变化：打脏标记（可选自动重建） ----------
    @set_ev_cls(topo_event.EventLinkAdd)
    def _link_add(self, ev):
        self.dirty = True
        link = ev.link
        self.logger.info('[拓扑] 新链路 %s:%d <-> %s:%d',
                         sym(link.src.dpid), link.src.port_no,
                         sym(link.dst.dpid), link.dst.port_no)
        if AUTO_REBUILD and self.src_mac:
            hub.spawn(self._deferred_rebuild)

    @set_ev_cls(topo_event.EventLinkDelete)
    def _link_delete(self, ev):
        self.dirty = True
        link = ev.link
        self.logger.warning('[拓扑] 链路断开 %s:%d <-> %s:%d',
                            sym(link.src.dpid), link.src.port_no,
                            sym(link.dst.dpid), link.dst.port_no)
        if AUTO_REBUILD and self.src_mac:
            hub.spawn(self._deferred_rebuild)

    def _deferred_rebuild(self):
        """等拓扑抖动稳定一点再重算（避免连环重建）"""
        hub.sleep(1.0)
        try:
            self.build(self.src_mac)
        except Exception as exc:                     # noqa: BLE001
            self.logger.exception('自动重建失败: %s', exc)

    # ---------- 业务流量日志（默认关闭，避免广播实验时刷屏） ----------
    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        if not COPY_TO_CONTROLLER:
            return
        msg = ev.msg
        try:
            eth, _, _ = ethernet.ethernet.parser(msg.data)
        except Exception:                            # noqa: BLE001
            return
        if eth.ethertype != ETH_IP:
            return
        self.logger.info('[业务] %s -> %s 到达 %s 入端口 %d',
                         eth.src, eth.dst, sym(msg.datapath.id),
                         msg.match['in_port'])

    # ================= 拓扑快照 =================
    def _refresh_topology(self):
        """从 Ryu 拓扑模块拉一次最新快照（相当于论文里的 linkUpdate）"""
        known = {sw.dp.id: sw.dp for sw in topo_api.get_all_switch(self)}
        self.dps.update(known)               # 保留 features 事件里记下的 datapath
        self.switch_ids = set(known) if known else set(self.dps)

        self.link_set = set()
        self.link_port = {}
        for lk in topo_api.get_all_link(self):
            a, b = lk.src.dpid, lk.dst.dpid
            if a == b:
                continue
            # 一条链路 Ryu 会报两次(双向)，这里一次就把两个方向的端口都记下
            self.link_port[(a, b)] = lk.src.port_no
            self.link_port[(b, a)] = lk.dst.port_no
            self.link_set.add((min(a, b), max(a, b)))

        self.host_loc = {}
        self.mac_by_ip = {}
        self.sw_host_ports = {}
        for host in topo_api.get_all_host(self):
            dpid, port = host.port.dpid, host.port.port_no
            self.host_loc[host.mac] = (dpid, port)
            self.sw_host_ports.setdefault(dpid, set()).add(port)
            for ip in host.ipv4:
                self.mac_by_ip[ip] = host.mac

    # ================= 权重 =================
    def _load_weight_file(self):
        weights = {}
        if not os.path.exists(WEIGHT_FILE):
            return weights
        try:
            with open(WEIGHT_FILE, 'r', encoding='utf-8') as fp:
                raw = json.load(fp)
            for key, val in raw.items():
                a, b = [int(x.strip().lstrip('sS')) for x in key.split('-')]
                weights[(min(a, b), max(a, b))] = float(val)
            self.logger.info('[权重] 从 %s 读取 %d 条链路权重',
                             WEIGHT_FILE, len(weights))
        except Exception as exc:                     # noqa: BLE001
            self.logger.error('[权重] 读取失败 %s: %s', WEIGHT_FILE, exc)
        return weights

    def _link_weight(self, a, b):
        """一条链路的权重 —— 这就是"最小生成树"里'最小'的对象"""
        if self.weight_mode == 'file':
            return self.weight_file.get((min(a, b), max(a, b)), 1.0)
        if self.weight_mode == 'stats':
            pa, pb = self.link_port.get((a, b)), self.link_port.get((b, a))
            ra = self.smooth_rate.get((a, pa), 0.0)
            rb = self.smooth_rate.get((b, pb), 0.0)
            rate = max(ra, rb)
            ref = self.stats_ref if self.stats_ref > 0 else max(self._rate_max, 1.0)
            return stats_weight(rate, ref, self.weight_min, self.weight_max)
        return 1.0                              # unit：全 1，等价于 GreenMST 的实验设定

    def _stats_loop(self):
        while True:
            hub.sleep(STATS_INTERVAL)
            try:
                for dp in list(self.dps.values()):
                    req = dp.ofproto_parser.OFPPortStatsRequest(
                        dp, 0, dp.ofproto.OFPP_ANY)
                    dp.send_msg(req)
            except Exception:                        # noqa: BLE001
                self.logger.debug('端口统计请求失败')

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def _port_stats_reply(self, ev):
        now = time.time()
        dp = ev.msg.datapath
        for st in ev.msg.body:
            key = (dp.id, st.port_no)
            prev = self._stats_prev.get(key)
            if prev is not None:
                dt = now - prev[1]
                if dt > 0:
                    raw = max(0.0, (st.tx_bytes - prev[0]) / dt)
                    self.raw_rate[key] = raw
                    old = self.smooth_rate.get(key)
                    if old is None:
                        self.smooth_rate[key] = raw
                    else:
                        # EWMA：新样本占 alpha，旧值占 1-alpha，避免单次抖动
                        self.smooth_rate[key] = (
                            self.stats_alpha * raw + (1.0 - self.stats_alpha) * old
                        )
            self._stats_prev[key] = (st.tx_bytes, now)
        if self.smooth_rate:
            self._rate_max = max(max(self.smooth_rate.values()), 1.0)

    # ================= 广播树的构造 =================
    def _rooted_tree(self, tree, root):
        """把无向的树变成"以源交换机为根"的有向树：BFS 得到父子关系与深度"""
        adj = {}
        for u, v, _ in tree:
            adj.setdefault(u, []).append(v)
            adj.setdefault(v, []).append(u)
        parent = {root: None}
        children = {root: []}
        depth = {root: 0}
        queue = [root]
        while queue:
            u = queue.pop(0)
            for v in sorted(adj.get(u, [])):
                if v in parent:
                    continue
                parent[v] = u
                depth[v] = depth[u] + 1
                children.setdefault(u, []).append(v)
                children.setdefault(v, [])
                queue.append(v)
        return parent, children, depth

    def _build_specs(self):
        """★ 核心一步：把树翻译成每台交换机的流表

        每台交换机一条规则：
            match(eth_dst=ff:..., eth_type=0x0800, in_port=…)  →  output(子端口 + 本地主机端口)

        三类交换机的区别就体现在 in_port 和输出端口上：
            根交换机  in_port = 源主机端口，输出 = 所有子端口 + 本地主机端口（回源端口除外）
            中间交换机 in_port = 父端口，     输出 = 子端口 + 本地主机端口（不回传父端口）
            叶子交换机 in_port = 父端口，     输出 = 本地主机端口
        """
        specs = {}
        for dpid in self.switch_ids:
            outs = []
            for child in self.children.get(dpid, []):
                port = self.link_port.get((dpid, child))
                if port is not None:
                    outs.append(port)
            outs.extend(sorted(self.sw_host_ports.get(dpid, ())))
            outs = sorted(set(outs))

            match = {'eth_dst': BCAST_MAC, 'eth_type': ETH_IP}
            if SCOPE_UDP_DST is not None:
                match.update({'ip_proto': 17, 'udp_dst': SCOPE_UDP_DST})

            if dpid == self.root:
                match['in_port'] = self.src_port
                if self.src_port in outs:        # 别把广播又还给发送方
                    outs.remove(self.src_port)
            else:
                match['in_port'] = self.link_port.get((dpid, self.parent[dpid]))

            if match.get('in_port') is None:     # 不属于这棵树（理论上不会发生）
                continue
            specs[dpid] = (tuple(sorted(match.items())), tuple(outs))
        return specs

    def _install_rule(self, dpid, spec):
        dp = self.dps.get(dpid)
        if dp is None:
            return
        match_kv, ports = spec
        parser, ofproto = dp.ofproto_parser, dp.ofproto
        match = parser.OFPMatch(**dict(match_kv))
        actions = [parser.OFPActionOutput(p) for p in ports]
        inst = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS,
                                             actions)]
        mod = parser.OFPFlowMod(datapath=dp, cookie=COOKIE,
                                priority=FLOW_PRIORITY,
                                match=match, instructions=inst)
        dp.send_msg(mod)

    def _delete_rule(self, dpid, match_kv):
        dp = self.dps.get(dpid)
        if dp is None:
            return
        parser, ofproto = dp.ofproto_parser, dp.ofproto
        match = parser.OFPMatch(**dict(match_kv))
        mod = parser.OFPFlowMod(datapath=dp, cookie=COOKIE,
                                cookie_mask=COOKIE_MASK,
                                command=ofproto.OFPFC_DELETE,
                                out_port=ofproto.OFPP_ANY,
                                out_group=ofproto.OFPG_ANY,
                                priority=FLOW_PRIORITY, match=match)
        dp.send_msg(mod)

    def _apply_specs(self, specs):
        """★ Change Set：只动和上一版不一样的交换机（论文最值得抄的一点）"""
        t0 = time.time()
        added = changed = removed = skipped = 0

        # 1) 已离开树的交换机，或 match 变了（比如换了源）→ 先删旧规则
        for dpid in list(self.specs):
            if dpid not in specs or specs[dpid][0] != self.specs[dpid][0]:
                self._delete_rule(dpid, self.specs[dpid][0])
                removed += 1

        # 2) 按"先叶子后根"的顺序下发，避免业务在树没建全时先跑起来
        order = sorted(specs, key=lambda d: -self.depth.get(d, 0))
        for dpid in order:
            spec = specs[dpid]
            if self.specs.get(dpid) == spec:
                skipped += 1                     # 没变 → 一条消息都不发
                continue
            self._install_rule(dpid, spec)
            if dpid in self.specs:
                changed += 1
            else:
                added += 1

        self.specs = specs
        return {
            'FlowMod_新增': added,
            'FlowMod_修改': changed,
            'FlowMod_删除': removed,
            'FlowMod_跳过(未变化)': skipped,
            'FlowMod_合计': added + changed + removed,
            '全量下发本应需要': len(specs),
            'apply_ms': round((time.time() - t0) * 1000, 2),
        }

    # ================= 对外主流程 =================
    def build(self, src):
        """src：源主机的 IP 或 MAC。算树 + 下发 + 返回可写进报告的指标"""
        t_start = time.time()
        self._refresh_topology()

        n_sw, n_link = len(self.switch_ids), len(self.link_set)
        if n_sw == 0:
            return {'错误': '没有交换机上线，检查 ryu-manager 是否带 --observe-links'}
        if n_link < n_sw - 1:
            return {'错误': '拓扑还不完整：交换机 %d 台、链路 %d 条（至少需要 %d 条）'
                            % (n_sw, n_link, n_sw - 1)}
        if n_link < 31:
            self.logger.warning('[拓扑] 只发现 %d 条链路（4x5 网格应为 31 条），'
                                '可能有链路还没探测到', n_link)

        mac = src if ':' in src else self.mac_by_ip.get(src)
        if mac is None:
            return {'错误': '源主机 %s 还没被发现：先在 mininet 里 pingall 或让它发一次包'
                            % src}
        loc = self.host_loc.get(mac)
        if loc is None:
            return {'错误': '主机 %s 没挂在任何交换机上（主机还未被学习到）' % mac}

        # ---- ① 建带权图 ----
        edges = [(self._link_weight(a, b), a, b) for (a, b) in sorted(self.link_set)]

        # ---- ② Kruskal ----
        t_kr = time.time()
        tree = kruskal(sorted(self.switch_ids), edges)
        kruskal_ms = round((time.time() - t_kr) * 1000, 3)
        if len(tree) != n_sw - 1:
            return {'错误': '图不连通：只连起了 %d 台交换机中的 %d 台'
                            % (n_sw, len(tree) + 1)}

        self.tree_edges = tree
        self.root, self.src_port = loc
        self.src_mac = mac
        parent, children, depth = self._rooted_tree(tree, self.root)
        self.parent, self.children, self.depth = parent, children, depth

        # ---- ③ 树 → 流表 ----
        specs = self._build_specs()

        # ---- ④ Change Set 下发 ----
        metrics = self._apply_specs(specs)

        total_w = sum(w for _, _, w in tree)
        result = {
            '源主机': {'MAC': mac, 'IP': next((ip for ip, m in self.mac_by_ip.items()
                                              if m == mac), '未知'),
                       '接入交换机': sym(self.root), '接入端口': self.src_port},
            '拓扑': {'交换机数': n_sw, '链路数': n_link, '主机数': len(self.host_loc)},
            '权重模式': self.weight_mode,
            'Kruskal': {'树的边数': len(tree), '总权重': round(total_w, 3),
                        '计算耗时ms': kruskal_ms},
            '流的规则数(树覆盖交换机)': len(specs),
            '广播树': [{'边': '%s-%s' % (sym(u), sym(v)), '权重': w}
                       for u, v, w in tree],
        }
        result.update(metrics)
        result['端到端耗时ms'] = round((time.time() - t_start) * 1000, 2)
        result['交叉验证'] = self._cross_check(tree)

        self.last_metrics = result
        self.dirty = False
        self.mode = 'tree'
        self.logger.info('[建树] 源=%s(%s) 边数=%d 总权重=%.3f FlowMod=%d/%d 耗时=%.2fms',
                         sym(self.root), mac, len(tree), total_w,
                         metrics['FlowMod_合计'], metrics['全量下发本应需要'],
                         result['端到端耗时ms'])
        return result

    def _cross_check(self, tree):
        """用 networkx 独立算一遍 MST，核对总权重（报告里的"交叉验证"截图）"""
        try:
            import networkx as nx
        except ImportError:
            return {'networkx': '未安装，已跳过'}
        graph = nx.Graph()
        for (a, b) in self.link_set:
            graph.add_edge(a, b, weight=self._link_weight(a, b))
        mst = nx.minimum_spanning_tree(graph, algorithm='kruskal')
        ours = sum(w for _, _, w in tree)
        theirs = sum(d['weight'] for _, _, d in mst.edges(data=True))
        return {'手写Kruskal总权重': round(ours, 6),
                'networkx总权重': round(theirs, 6),
                '是否一致': abs(ours - theirs) < 1e-9,
                'networkx边数': mst.number_of_edges()}

    def tree_view(self):
        return {
            '根交换机': sym(self.root) if self.root else None,
            '源MAC': self.src_mac,
            '边': [{'边': '%s-%s' % (sym(u), sym(v)), '权重': w,
                    'u端口': self.link_port.get((u, v)),
                    'v端口': self.link_port.get((v, u))}
                   for u, v, w in self.tree_edges],
            '每台交换机的规则': {
                sym(d): {'匹配': dict(spec[0]), '输出端口': list(spec[1]),
                         '深度': self.depth.get(d)}
                for d, spec in sorted(self.specs.items())},
            '指标': self.last_metrics,
        }

    def weight_view(self):
        """动态/静态权重快照，便于报告里对比每条链路的速率和权重。"""
        rows = []
        for (a, b) in sorted(self.link_set):
            pa, pb = self.link_port.get((a, b)), self.link_port.get((b, a))
            ra = self.smooth_rate.get((a, pa), 0.0)
            rb = self.smooth_rate.get((b, pb), 0.0)
            rows.append({
                '边': '%s-%s' % (sym(a), sym(b)),
                '权重': round(self._link_weight(a, b), 3),
                'a方向Bps': round(ra, 1),
                'b方向Bps': round(rb, 1),
            })
        return {
            '模式': self.weight_mode,
            '统计间隔秒': STATS_INTERVAL if self.weight_mode == 'stats' else None,
            '平滑alpha': self.stats_alpha if self.weight_mode == 'stats' else None,
            '参考Bps': (
                (self.stats_ref if self.stats_ref > 0 else 'auto')
                if self.weight_mode == 'stats' else None
            ),
            '权重范围': (
                [self.weight_min, self.weight_max]
                if self.weight_mode == 'stats' else None
            ),
            '链路': rows,
        }

    def flood_mode(self):
        """对照组 B：所有交换机收到广播就 OFPP_FLOOD（有环 → 广播风暴）

        只用来做对照实验：证明"有环拓扑上不能用泛洪"。
        和树模式互斥，所以先清掉树的规则。
        """
        self.clear()
        count = 0
        for dpid in sorted(self.dps):
            dp = self.dps[dpid]
            parser, ofproto = dp.ofproto_parser, dp.ofproto
            match = parser.OFPMatch(eth_dst=BCAST_MAC, eth_type=ETH_IP)
            actions = [parser.OFPActionOutput(ofproto.OFPP_FLOOD)]
            inst = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS,
                                                 actions)]
            mod = parser.OFPFlowMod(datapath=dp, cookie=COOKIE,
                                    priority=FLOW_PRIORITY,
                                    match=match, instructions=inst)
            dp.send_msg(mod)
            count += 1
        self.mode = 'flood'
        return {'模式': 'OFPP_FLOOD 泛洪',
                '已下发规则的交换机数': count,
                '警告': '4x5 网格有 12 个独立环，泛洪会产生广播风暴（这正是对照组的用意）'}

    def clear(self):
        count = 0
        for dpid, dp in self.dps.items():
            parser, ofproto = dp.ofproto_parser, dp.ofproto
            mod = parser.OFPFlowMod(datapath=dp, cookie=COOKIE,
                                    cookie_mask=COOKIE_MASK,
                                    command=ofproto.OFPFC_DELETE,
                                    out_port=ofproto.OFPP_ANY,
                                    out_group=ofproto.OFPG_ANY,
                                    priority=0, match=parser.OFPMatch())
            dp.send_msg(mod)
            count += 1
        self.specs = {}
        self.tree_edges = []
        self.parent, self.children, self.depth = {}, {}, {}
        self.root = self.src_mac = self.src_port = None
        return {'已清理流表的交换机数': count}

    def status(self):
        return {
            '交换机': len(self.switch_ids) or len(self.dps),
            '链路': len(self.link_set),
            '主机': len(self.host_loc),
            '权重模式': self.weight_mode,
            '动态权重参数': (
                {
                    '间隔秒': STATS_INTERVAL,
                    '平滑alpha': self.stats_alpha,
                    '参考Bps': self.stats_ref if self.stats_ref > 0 else 'auto',
                    '权重范围': [self.weight_min, self.weight_max],
                }
                if self.weight_mode == 'stats' else None
            ),
            '当前模式': self.mode,
            '是否已建树': bool(self.specs),
            '根交换机': sym(self.root) if self.root else None,
            '拓扑有变化(待重建)': self.dirty,
            '上一轮指标': self.last_metrics or '还没建过树',
        }


# ================== ③ REST 接口 ==================
class BcastController(ControllerBase):
    def __init__(self, req, link, data, **config):
        super(BcastController, self).__init__(req, link, data, **config)
        self.app = data['app']

    @staticmethod
    def _json(obj):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode('utf-8')
        return Response(content_type='application/json', body=body)

    @route('bcast', '/bcast/build', methods=['GET'])
    def build(self, req, **kwargs):
        src = req.params.get('src')
        if not src:
            return self._json({'错误': '缺少参数 src，例如 /bcast/build?src=10.0.0.1'})
        return self._json(self.app.build(src.strip()))

    @route('bcast', '/bcast/tree', methods=['GET'])
    def tree(self, req, **kwargs):
        return self._json(self.app.tree_view())

    @route('bcast', '/bcast/weights', methods=['GET'])
    def weights(self, req, **kwargs):
        return self._json(self.app.weight_view())

    @route('bcast', '/bcast/status', methods=['GET'])
    def status(self, req, **kwargs):
        return self._json(self.app.status())

    @route('bcast', '/bcast/clear', methods=['GET'])
    def clear(self, req, **kwargs):
        return self._json(self.app.clear())

    @route('bcast', '/bcast/flood', methods=['GET'])
    def flood(self, req, **kwargs):
        """对照组 B：不用树，直接 OFPP_FLOOD（用来对比风暴）"""
        return self._json(self.app.flood_mode())


# ================== ④ 纯算法自测（不依赖 Mininet） ==================
if __name__ == '__main__':
    # 造一个 4x5 的网格（和课程拓扑同构）：20 个点、31 条边
    nodes = list(range(1, 21))
    graph_edges = []
    for r in range(4):
        for c in range(5):
            node = r * 5 + c + 1
            if c < 4:
                graph_edges.append((1, node, node + 1))
            if r < 3:
                graph_edges.append((1, node, node + 5))

    print('顶点=%d 边=%d 期望树边=%d' % (len(nodes), len(graph_edges), len(nodes) - 1))
    tree = kruskal(nodes, graph_edges)
    print('Kruskal 结果：边数=%d 总权重=%d' % (len(tree), sum(w for _, _, w in tree)))

    # 性质检查 1：树必须连通且无环（并查集最终只剩一个集合）
    uf = UnionFind(nodes)
    for u, v, _ in tree:
        assert uf.union(u, v), '出现了环！'
    print('无环检查：通过（每条边都合并了两个不同的集合）')

    # 性质检查 2：再补任何一条非树边都会成环 → 说明树是"极大无环"的
    tree_set = {(min(u, v), max(u, v)) for u, v, _ in tree}
    rest = [(u, v) for _, u, v in graph_edges if (min(u, v), max(u, v)) not in tree_set]
    ok = all(uf.find(u) == uf.find(v) for u, v in rest)
    print('极大性检查：非树边 %d 条，全部两端已连通 = %s' % (len(rest), ok))
    print('剪掉的边数=%d，圈秩 E-V+1=%d' % (len(rest), len(graph_edges) - len(nodes) + 1))

    # 性质检查 3：换一组随机权重，总权重必须等于 networkx 的结果
    try:
        import random
        import networkx as nx
        random.seed(7)
        weighted = [(random.randint(1, 20), u, v) for _, u, v in graph_edges]
        ours = sum(w for _, _, w in kruskal(nodes, weighted))
        g = nx.Graph()
        for w, u, v in weighted:
            g.add_edge(u, v, weight=w)
        theirs = sum(d['weight'] for _, _, d in
                     nx.minimum_spanning_tree(g, algorithm='kruskal').edges(data=True))
        print('随机权重自测：手写=%s networkx=%s 一致=%s'
              % (ours, theirs, ours == theirs))
    except ImportError:
        print('随机权重自测：未安装 networkx，已跳过')
