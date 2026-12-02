"""Product data shared by independent build and artifact checks; no CLI side effects."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    "x86-64": {"directory": "x86/64", "packages_arch": "x86_64", "go_arch": "amd64", "image_platform": "x86-64"},
    "cmcc-rax3000m": {"directory": "mediatek/filogic", "packages_arch": "aarch64_cortex-a53", "go_arch": "arm64", "image_platform": "mediatek-filogic"},
}


def source_lock(root=ROOT):
    return json.loads((Path(root) / "config/source-lock.json").read_text())


def baseline(root=ROOT):
    lock = source_lock(root)
    fields = {name: lock["upstream"][name] for name in ("kernel", "gcc", "binutils")}
    fields["golang"] = lock["toolchains"]["golang"]
    if any(not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", value) for value in fields.values()):
        raise ValueError("invalid product compiler/kernel baseline")
    return fields


def runtime_release(value):
    # The existing fixture exercises the 4.x policy. A new major needs its own
    # acceptance contract rather than silently reusing historical expectations.
    if not re.fullmatch(r"(?:4\.0\.1|4\.[1-9][0-9]*\.(?:0|[1-9][0-9]*)(?:-rc[1-9][0-9]*)?)", value):
        raise ValueError("runtime acceptance supports 4.0.1 or 4.1+ candidates")
    return value

PASSWALL_CLIENT_BACKENDS = {'Haproxy': ('haproxy',),
 'Shadowsocks_Rust_Client': ('shadowsocks-rust-sslocal',),
 'ShadowsocksR_Libev_Client': ('shadowsocksr-libev-ssr-local', 'shadowsocksr-libev-ssr-redir'),
 'Simple_Obfs': ('simple-obfs-client',),
 'V2ray_Plugin': ('v2ray-plugin',)}

REMOVED_BACKENDS = ('hysteria',
 'naiveproxy',
 'tuic-client',
 'shadowsocks-libev-ss-local',
 'shadowsocks-libev-ss-redir',
 'shadowsocks-libev-ss-server')

PASSWALL_BASIC_CORES = {'Xray': ('xray-core',), 'SingBox': ('sing-box',), 'All': ('xray-core', 'sing-box')}

SERVICE_PACKAGES = {'DNS': ('dnsmasq-full', 'smartdns', 'luci-app-smartdns'),
 'DDNS': ('ddns-scripts', 'ddns-scripts-aliyun', 'ddns-scripts-services', 'luci-app-ddns'),
 'proxy': ('luci-app-passwall2',
           'haproxy',
           'sing-box',
           'xray-core',
           'geoview',
           'v2ray-plugin',
           'v2ray-geoip',
           'v2ray-geosite',
           'shadowsocks-rust-sslocal',
           'shadowsocksr-libev-ssr-local',
           'shadowsocksr-libev-ssr-redir',
           'simple-obfs-client'),
 'SQM': ('sqm-scripts', 'luci-app-sqm', 'kmod-sched-cake', 'kmod-ifb'),
 'UPnP': ('miniupnpd-nftables', 'luci-app-upnp'),
 'OpenVPN': ('openvpn-openssl', 'luci-app-openvpn'),
 'ocserv': ('ocserv', 'luci-app-ocserv'),
 'frpc': ('frpc', 'luci-app-frpc'),
 'WireGuard': ('wireguard-tools', 'kmod-wireguard', 'luci-proto-wireguard'),
 'network': ('firewall4',
             'nftables-json',
             'ucode',
             'ucode-mod-fs',
             'ucode-mod-ubus',
             'ucode-mod-uci',
             'ppp',
             'ppp-mod-pppoe',
             'odhcp6c',
             'odhcpd-ipv6only'),
 'web': ('luci-nginx',
         'nginx-ssl',
         'nginx-mod-luci',
         'nginx-mod-ubus',
         'nginx-ssl-util',
         'uwsgi',
         'uwsgi-cgi-plugin',
         'uwsgi-luci-support',
         'uwsgi-syslog-plugin',
         'luci-theme-argon'),
 'defaults': ('boltwrt-defaults',)}

X86_SERVICE_PACKAGES = ('zabbix-agentd-basic',
 'ddns-scripts-cloudflare',
 'ddns-scripts-godaddy',
 'ddns-scripts-huaweicloud')

GO_PROGRAMS = {'usr/bin/xray', 'usr/bin/v2ray-plugin', 'usr/bin/frpc', 'usr/bin/geoview', 'usr/bin/sing-box'}

VERSION_PACKAGES = {'passwall2': ('luci-app-passwall2',),
 'xray': ('xray-core',),
 'argon': ('luci-theme-argon',),
 'smartdns_luci': ('luci-app-smartdns',),
 'shadowsocksr-libev': ('shadowsocksr-libev-ssr-local', 'shadowsocksr-libev-ssr-redir')}
