#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 Mininet 主机里发 UDP 广播 —— PROJECT #2 要转发的"广播业务"流。

为什么不用 ping？
    `ping -b` 发的是 ICMP 广播，Linux 默认 net.ipv4.icmp_echo_ignore_broadcasts=1
    会直接把它丢掉，测不出东西。用 UDP 最干净：能设 SO_BROADCAST、能带序号、
    接收端还能数"收到了几份"，正好对应报告里的"送达率 / 重复数"两个指标。

用法（在 mn 的 CLI 里，主机名后面直接跟命令）：
    mininet> h1 python3 bcast_send.py              # 发 5 个包
    mininet> h1 python3 bcast_send.py 10           # 发 10 个包
    mininet> h1 python3 bcast_send.py 10 0.2       # 10 个包，间隔 0.2 秒

每个包带着"序号 + 发送时间 + 源主机名"，接收端据此统计丢包和重复。
"""

import socket
import sys
import time

DST_PORT = 9999
PAYLOAD_FMT = 'BCAST|seq=%d|ts=%.6f|src=%s'


def local_name():
    """尽量拿到主机名（Mininet 里就是 h1/h2/...），拿不到就算了"""
    try:
        return socket.gethostname()
    except Exception:
        return 'unknown'


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    interval = float(sys.argv[2]) if len(sys.argv) > 2 else 0.5

    # 10.0.0.0/8 的定向广播地址。Mininet 默认给主机配 10.0.0.x/8，
    # 所以广播地址是 10.255.255.255（不是 255.255.255.255）。
    dst = ('10.255.255.255', DST_PORT)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

    name = local_name()
    print('[发送] 本机=%s 目标=%s:%d 共 %d 个包，间隔 %.2fs'
          % (name, dst[0], dst[1], count, interval))

    for i in range(1, count + 1):
        payload = (PAYLOAD_FMT % (i, time.time(), name)).encode('utf-8')
        try:
            sock.sendto(payload, dst)
            print('  已发 seq=%d' % i)
        except OSError as exc:
            print('  发送失败 seq=%d：%s' % (i, exc))
        time.sleep(interval)

    sock.close()
    print('[发送] 结束。接收端用 bcast_recv.py 统计收到了几份。')


if __name__ == '__main__':
    main()
