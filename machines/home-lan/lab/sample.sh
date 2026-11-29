#!/bin/sh
# One line of a node's election state, for the scenarios' sampler: track dhcp-sockets vip cpu-psi memory-psi.
track=$(cat /run/home-lan/track 2>/dev/null || echo 0)
dhcp=$(ss -lunp | grep -c ':67 ')
vip=$(ip -4 -o addr show dev eth0 | grep -c ' 10.77.0.50/')
cpu=$(sed -n 's/^some avg10=\([0-9.]*\).*/\1/p' /sys/fs/cgroup/cpu.pressure)
mem=$(sed -n 's/^some avg10=\([0-9.]*\).*/\1/p' /sys/fs/cgroup/memory.pressure)
echo "$track $dhcp $vip $cpu $mem"
