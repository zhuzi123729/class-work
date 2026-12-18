#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 link_weights.json —— task7_bcast.py 的 BCAST_WEIGHT=file 模式要用它。

为什么要这个文件？
    Kruskal 是"最小"生成树，可如果所有边权重都是 1，"最小"就退化成"随便一棵生成树"，
    算出来的树和 BFS 树一模一样，报告里就讲不出东西（GreenMST 那篇论文就是这个毛病）。
    所以先给每条链路一个"成本"，再让 Kruskal 去最小化总成本，才叫真的在做优化。

网格编号与 任务1-拓扑搭建/mytopo.py 完全一致：
        s1   s2   s3   s4   s5
        s6   s7   s8   s9   s10
        s11  s12  s13  s14  s15
        s16  s17  s18  s19  s20
    节点号 = 行号*5 + 列号 + 1（行、列都从 0 开始）
    横向边 (n, n+1)，纵向边 (n, n+5)，一共 31 条

用法：
    python3 make_weights.py                 # 默认：随机权重 1~10，seed=1
    python3 make_weights.py 7 20            # seed=7，权重范围 1~20
    python3 make_weights.py --pattern hot   # 中心交换机附近很贵、边缘便宜（确定性，好讲解）
    python3 make_weights.py --out /tmp/w.json

生成的 JSON 长这样（键是 "小号-大号"，值就是成本，越大越不想走）：
    {"1-2": 3.0, "1-6": 8.0, ...}
"""

import argparse
import json
import os
import random
import sys

ROWS, COLS = 4, 5
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, 'link_weights.json')

# hot 模式：这几个是网格正中间的交换机，模拟"中心拥塞"
HOT_SWITCHES = {8, 9, 13, 14}


def grid_edges():
    """按 mytopo.py 的连法生成 31 条边"""
    edges = []
    for r in range(ROWS):
        for c in range(COLS):
            node = r * COLS + c + 1
            if c < COLS - 1:
                edges.append((node, node + 1))        # 横向
            if r < ROWS - 1:
                edges.append((node, node + COLS))     # 纵向
    return edges


def build_weights(pattern, seed, max_w):
    edges = grid_edges()
    weights = {}
    if pattern == 'hot':
        for u, v in edges:
            expensive = (u in HOT_SWITCHES) or (v in HOT_SWITCHES)
            weights[(u, v)] = 8.0 if expensive else 1.0
    else:
        rng = random.Random(seed)
        for u, v in edges:
            weights[(u, v)] = float(rng.randint(1, max_w))
    return weights


def main():
    ap = argparse.ArgumentParser(description='为 4x5 网格生成链路权重文件')
    ap.add_argument('seed', nargs='?', type=int, default=1,
                    help='随机种子（默认 1，同一个种子每次生成的树一样，方便复现）')
    ap.add_argument('max_weight', nargs='?', type=int, default=10,
                    help='随机权重的上限（默认 10）')
    ap.add_argument('--pattern', choices=['random', 'hot'], default='random',
                    help='random=随机成本；hot=中心贵边缘便宜')
    ap.add_argument('--out', default=DEFAULT_OUT, help='输出路径')
    args = ap.parse_args()

    if args.max_weight < 2:
        sys.exit('max_weight 至少为 2，否则权重全一样，"最小"又没意义了')

    weights = build_weights(args.pattern, args.seed, args.max_weight)

    # 统一成 "小号-大号" 的键，task7_bcast.py 那边读的时候就不用再判方向
    data = {'%d-%d' % (min(u, v), max(u, v)): w for (u, v), w in weights.items()}

    with open(args.out, 'w', encoding='utf-8') as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2, sort_keys=True)

    values = list(data.values())
    print('已写入：%s' % args.out)
    print('边数=%d 权重范围=%.1f~%.1f 平均=%.2f 总权重(全图)=%.1f'
          % (len(data), min(values), max(values), sum(values) / len(values), sum(values)))

    top = sorted(data.items(), key=lambda kv: -kv[1])[:5]
    print('最贵的 5 条链路：%s' % '，'.join('%s(%.0f)' % (k, w) for k, w in top))

    # 顺手把网格画出来，方便对着讲"为什么树要这样走"
    print('\n横向链路的成本（每一行 4 条）：')
    for r in range(ROWS):
        line = []
        for c in range(COLS - 1):
            u = r * COLS + c + 1
            line.append('%4.0f' % data['%d-%d' % (u, u + 1)])
        print('  行%d: %s' % (r + 1, ''.join(line)))
    print('\n用法：BCAST_WEIGHT=file ryu-manager --observe-links task7_bcast.py')


if __name__ == '__main__':
    main()
