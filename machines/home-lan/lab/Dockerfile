# Lab image for the home-lan DHCP/DNS service: the packages the real nodes run (Kea 2.6.x, keepalived, dnsmasq) plus
# client and load tools. home-lan, lan-lab.toml and pins.json are bind-mounted at run time, not baked in.
FROM debian:trixie-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      kea-dhcp4-server kea-ctrl-agent kea-common keepalived dnsmasq-base \
      python3 iproute2 procps curl jq iptables stress-ng busybox iputils-ping tcpdump ca-certificates \
 && rm -rf /var/lib/apt/lists/*
