#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""4×5 矩阵拓扑：20 台交换机 s1~s20 + 20 台主机 h1~h20，含 12 个环。"""

from mininet.topo import Topo
class MyTopo(Topo):
    def build(self):
        switches = []                      # 列表：暂存交换机对象，方便后面连线
        for i in range(1, 21):             # i 依次取 1,2,...,20（range 不含 21）
            s = self.addSwitch('s%d' % i)  # 创建交换机：i=1 时叫 s1，i=20 时叫 s20
            h = self.addHost('h%d' % i)    # 创建主机：h1~h20
            self.addLink(s, h)             # 主机挂到自己的交换机上
            switches.append(s)             # 把交换机对象存进列表（s1 在下标 0 的位置）
        for i in range(1, 21):             # 遍历 s1~s20
            if i % 5 != 0:                 # i=5,10,15,20 是每行最后一台，右边没邻居，跳过
                self.addLink(switches[i - 1], switches[i])   # s(i) 连 s(i+1)
        for i in range(1, 16):             # 只到 15：s16~s20 是最后一行，下面没邻居
            self.addLink(switches[i - 1], switches[i + 4])   # s(i) 连 s(i+5)

# 注册表：Mininet 靠这个字典把 --topo 参数翻译成类（必须写！）
topos = { 'mytopo': MyTopo }


# 直接运行本文件（python3 mytopo.py）时，打印结构供检查
if __name__ == '__main__':
    topo = MyTopo()
    sw = topo.switches()
    hosts = topo.hosts()
    links = topo.links()
    sw_links = [l for l in links
                if l[0].startswith('s') and l[1].startswith('s')]
    n = len(sw)
    m = len(sw_links)
    print('交换机数量      :', n)
    print('主机数量        :', len(hosts))
    print('总链路数        :', len(links))
    print('交换机间边数 m  :', m)
    print('独立环数(圈秩)  : m - n + 1 =', m - n + 1)
    print('环数是否 >= 1   :', m >= n)