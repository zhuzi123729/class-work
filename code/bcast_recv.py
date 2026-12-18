#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 Mininet 主机里接收 UDP 广播并统计 —— 数"每台主机收到了几份"。

PROJECT #2 的核心指标只有两个：
    送达率 = 收到的主机数 / 20
    重复数 = 每台收到的包数 / 发送包数   （理想值 1.00，泛洪会 >> 1）

用法（在 mn 的 CLI 里）：
    mininet> h2 python3 bcast_recv.py                 # 监听 8 秒
    mininet> h2 python3 bcast_recv.py 15              # 监听 15 秒
    mininet> h2 python3 bcast_recv.py 15 --log /tmp/x.log

推荐打法：20 台主机一起开（px = 在所有主机上并行执行），
每个进程会把自己的结果写进 /tmp/bcast_recv_<自己的IP>.log，最后统一 grep：

    mininet> px sh -c 'python3 bcast_recv.py 10 > /dev/null 2>&1 &'
    mininet> h1 python3 bcast_send.py 10 0.2
    mininet> sh sleep 12; grep -h '重复倍数' /tmp/bcast_recv_*.log | sort | uniq -c

因为 UDP 广播不会重传，所以"收到的份数"就是网络里真实复制出来的份数：
树模式下它等于发送数（每台各 1 份），泛洪模式下它会成倍放大。
"""

import os
import socket
import sys
import time
from collections import Counter

PORT = 9999


def local_ip():
    """取本主机在 10.0.0.0/8 里的 IP（不真的发包，只让内核选路由）"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(('10.255.255.255', 1))
        return sock.getsockname()[0]
    except OSError:
        return '0.0.0.0'
    finally:
        sock.close()


def parse(payload):
    """BCAST|seq=1|ts=1.234567|src=h1 -> (src, seq)"""
    parts = {}
    for seg in payload.split('|')[1:]:
        if '=' in seg:
            key, value = seg.split('=', 1)
            parts[key] = value
    return parts.get('src', '?'), parts.get('seq', '?')


def main():
    args = [a for a in sys.argv[1:]]
    log_path = None
    if '--log' in args:
        idx = args.index('--log')
        log_path = args[idx + 1]
        del args[idx:idx + 2]
    timeout = float(args[0]) if (args and args[0][:1].isdigit()) else 8.0

    ip = local_ip()
    if log_path is None:
        log_path = '/tmp/bcast_recv_%s.log' % ip

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('', PORT))
    sock.settimeout(0.5)

    print('[接收] 本机 %s，端口 %d，监听 %.1f 秒……' % (ip, PORT, timeout))

    deadline = time.time() + timeout
    total = 0
    per_seq = Counter()          # (源主机, seq) -> 收到几份
    sources = Counter()

    while time.time() < deadline:
        try:
            data, _ = sock.recvfrom(2048)
        except socket.timeout:
            continue
        except KeyboardInterrupt:
            break
        total += 1
        src, seq = parse(data.decode('utf-8', 'replace'))
        per_seq[(src, seq)] += 1
        sources[src] += 1
    sock.close()

    n_unique = len(per_seq)
    factor = (total / n_unique) if n_unique else 0.0

    lines = [
        '================ 统计结果 ================',
        '本机 IP         : %s' % ip,
        '收到包总数      : %d' % total,
        '去重后包数      : %d' % n_unique,
        '重复倍数        : %.2f  （理想 1.00，>1 说明有环在复制）' % factor,
    ]
    if n_unique:
        counts = [per_seq[k] for k in per_seq]
        lines.append('单个包最多收到  : %d 份' % max(counts))
        lines.append('单个包最少收到  : %d 份' % min(counts))
    if sources:
        lines.append('来源主机        : %s'
                     % '，'.join('%s=%d' % (k, v)
                                 for k, v in sorted(sources.items())))
    lines.append('==========================================')

    text = '\n'.join(lines)
    print('\n' + text)
    try:
        with open(log_path, 'w', encoding='utf-8') as fp:
            fp.write(text + '\n')
        print('（结果已写入 %s）' % log_path)
    except OSError as exc:
        print('（写日志失败 %s：%s）' % (log_path, exc))


if __name__ == '__main__':
    main()
