#!/bin/sh
# Whole-client init, nftables and DNS integration in a disposable x86 guest.
set -eu
umask 077
[ "$(id -u)" = 0 ] && [ -d /rom ] && [ -d /proc/1 ]
. /etc/openwrt_release
[ "$DISTRIB_RELEASE/$DISTRIB_TARGET" = "${BOLTWRT_TEST_RELEASE:-4.0.1}/x86/64" ]
[ "$(uci -q get passwall2.@global[0].enabled)" = 0 ]
[ "$(uci -q get passwall2_server.@global[0].enable)" = 0 ]
[ "$(uci -q get passwall2.bw401_xray_tls.transport)" = raw ]
[ "$(uci -q get passwall2_server.bw401_vless_tls.bind_local)" = 1 ]
case "${1:-}" in
    '')
        for attempt in $(seq 1 90); do
            [ ! -f /var/lock/passwall2_ready.lock ] || break
            sleep 1
        done
        [ -f /var/lock/passwall2_ready.lock ]
        ;;
    --manual-start)
        # A deliberately disabled init service does not run boot_func and
        # therefore must not be required to fabricate its boot-ready marker.
        # This case still performs the real explicit start and traffic below.
        ! /etc/init.d/passwall2 enabled
        ;;
    *) echo 'usage: client-init-401.sh [--manual-start]' >&2; exit 2;;
esac
report=$(mktemp -d /tmp/boltwrt-401-client-init.XXXXXX)
for name in passwall2 passwall2_server dhcp; do cp -p "/etc/config/$name" "$report/$name.original"; done
if [ -f /etc/crontabs/root ]; then cp -p /etc/crontabs/root "$report/root.crontab.original"; fi
probe_pid=
dns_pid=
cleanup() {
    result=$?
    trap - EXIT
    set +e
    [ ! -f /tmp/log/passwall2.log ] || cp /tmp/log/passwall2.log "$report/client-before-stop.log"
    [ ! -d /tmp/etc/passwall2 ] || cp -a /tmp/etc/passwall2 "$report/client-runtime-before-stop"
    /etc/init.d/passwall2 stop > "$report/stop-client.log" 2>&1
    [ "$?" = 0 ] || result=1
    /etc/init.d/passwall2_server stop > "$report/stop-server.log" 2>&1
    [ "$?" = 0 ] || result=1
    for process in "$probe_pid" "$dns_pid"; do
        [ -z "$process" ] || { kill "$process" 2>/dev/null; wait "$process" 2>/dev/null; }
    done
    [ ! -f /tmp/log/passwall2.log ] || cp /tmp/log/passwall2.log "$report/client.log"
    nft list ruleset > "$report/after-stop.nft" 2>&1
    [ ! -d /tmp/etc/passwall2 ] || cp -a /tmp/etc/passwall2 "$report/client-runtime-after-stop"
    for name in passwall2 passwall2_server dhcp; do
        cp -p "$report/$name.original" "/etc/config/$name"
        cmp -s "$report/$name.original" "/etc/config/$name" || result=1
    done
    if [ -f "$report/root.crontab.original" ]; then
        cp -p "$report/root.crontab.original" /etc/crontabs/root
        cmp -s "$report/root.crontab.original" /etc/crontabs/root || result=1
    else
        rm -f /etc/crontabs/root
    fi
    /etc/init.d/dnsmasq restart > "$report/restore-dnsmasq.log" 2>&1
    [ "$?" = 0 ] || result=1
    /etc/init.d/cron restart > "$report/restore-cron.log" 2>&1
    [ "$?" = 0 ] || result=1
    printf '%s\n' "$result" > "$report/exit"
    echo "CLIENT_INIT_EVIDENCE=$report"
    exit "$result"
}
trap cleanup EXIT
nft list ruleset > "$report/before.nft"
if nft -j list table inet passwall2 > "$report/before-client.json" 2>/dev/null; then
    lua - "$report/before-client.json" <<'LUA'
local f=assert(io.open(arg[1]));local rules=assert(require('luci.jsonc').parse(f:read('*a')));f:close()
for _,item in ipairs(rules.nftables) do assert(not item.rule,'unexpected active client rule') end
LUA
fi
lua - <<'LUA'
local c=require('uci').cursor()
c:foreach('passwall2_server','server',function(s)
    assert(c:set('passwall2_server',s['.name'],'enable',s['.name']=='bw401_vless_tls' and '1' or '0'))
end)
c:foreach('passwall2_server','global',function(s) assert(c:set('passwall2_server',s['.name'],'enable','1')) end)
assert(c:commit('passwall2_server'))
-- The migration fixture intentionally omits UI-only labels. The node editor
-- requires remarks; provide a label when using this node as the global client.
assert(c:set('passwall2','bw401_xray_tls','remarks','BoltWrt 401 local init fixture'))
local values={enabled='1',node='bw401_xray_tls',node_socks_port='19088',
    localhost_proxy='1',client_proxy='1',socks_enabled='0',acl_enable='1',
    dns_redirect='0',direct_dns_protocol='udp',direct_dns='127.0.0.1:19553',
    remote_dns_protocol='udp',remote_dns='127.0.0.1:19553',loglevel='debug'}
c:foreach('passwall2','global',function(s)
    for k,v in pairs(values) do assert(c:set('passwall2',s['.name'],k,v)) end
end)
assert(c:commit('passwall2'))
LUA

dnsmasq -k -C /dev/null --no-resolv --no-hosts --bind-interfaces \
    --listen-address=127.0.0.1 --port=19553 --user=root --group=root \
    --log-queries --log-facility=- --address=/fixture.boltwrt.example.com/93.184.215.14 > "$report/upstream-dns.log" 2>&1 &
dns_pid=$!
haproxy -db -f /etc/haproxy.cfg > "$report/probe.log" 2>&1 &
probe_pid=$!
/etc/init.d/passwall2_server start > "$report/start-server.log" 2>&1
/etc/init.d/passwall2 start > "$report/start-client.log" 2>&1
if grep -iE '^Error:|Failed to parse JSON|^lua:|not found' "$report/start-client.log" > "$report/start-errors.log"; then exit 1; fi
nft list table inet passwall2 > "$report/client.nft"
grep -q 'redirect' "$report/client.nft"
if uci -q get passwall2.bw401_acl_global >/dev/null; then
    grep -q '10.126.0.33' "$report/client.nft"
    grep -q '10.126.0.36' "$report/client.nft"
fi
core_pid=$(busybox pgrep -f '/tmp/etc/passwall2/bin/xray' | head -n 1)
[ -n "$core_pid" ] && kill -0 "$core_pid"
core_start=$(awk '{print $22}' "/proc/$core_pid/stat")
printf '%s %s\n' "$core_pid" "$core_start" > "$report/client-process.txt"
cp -a /tmp/etc/passwall2 "$report/client-runtime"
uci export dhcp > "$report/active-dhcp.uci"
ubus call service list '{"name":"dnsmasq"}' > "$report/dnsmasq-service.json"
netstat -lnup > "$report/listeners.txt" 2>&1
set --
for path in /var/etc/dnsmasq* /tmp/dnsmasq*; do [ ! -e "$path" ] || set -- "$@" "$path"; done
if [ "$#" -gt 0 ]; then tar -czf "$report/system-dnsmasq.tar.gz" "$@" 2> "$report/system-dnsmasq-tar.log"; fi

lua - "$report" <<'LUA'
local nixio=require('nixio');local json=require('luci.jsonc');local directory=arg[1]
local f=assert(io.open('/tmp/etc/passwall2/acl/acl_default.json'));local config=assert(json.parse(f:read('*a')));f:close()
local core_port;for _,inbound in ipairs(config.inbounds) do if inbound.tag=='dns-in' then core_port=inbound.port end end
assert(core_port)
local question='\084\069\001\000\000\001\000\000\000\000\000\000\007fixture\007boltwrt\007example\003com\000\000\001\000\001'
local summary={}
for _,peer in ipairs({{'upstream',19553},{'core',core_port}}) do
    local socket=assert(nixio.socket('inet','dgram'));assert(socket:setopt('socket','rcvtimeo',3))
    assert(socket:connect('127.0.0.1',peer[2]));assert(socket:send(question)==#question)
    local response=socket:recv(4096);socket:close()
    summary[peer[1]]={bytes=response and #response or 0,rcode=response and response:byte(4)%16 or -1,
        expected_address=response and response:find('\093\184\215\014',1,true)~=nil or false}
end
f=assert(io.open(directory .. '/dns-peer-probes.json','w'));f:write(json.stringify(summary,1));f:close()
assert(summary.upstream.rcode==0 and summary.upstream.expected_address,'local DNS peer failed')
assert(summary.core.rcode==0 and summary.core.expected_address,'shipped core DNS failed')
print('LOCAL_PEER_AND_CORE_DNS_PASSED')
LUA

flow() {
    local label=$1
    [ "$(curl --noproxy '' -sf --max-time 10 --socks5-hostname 127.0.0.1:19088 http://127.0.0.1:19443/ 2> "$report/$label.curl.log")" = boltwrt-upgrade-fixture ]
    nslookup fixture.boltwrt.example.com 10.126.0.1 > "$report/$label.dns.log" 2>&1
    grep -A 5 'Name:[[:space:]]*fixture\.boltwrt\.example\.com' "$report/$label.dns.log" | grep -q '93\.184\.215\.14'
    echo "CLIENT_INIT_FLOW_PASSED=$label"
}

dnsmasq_snapshot() {
    # pidof also sees transient TCP workers and jail wrappers. Keep that raw
    # evidence, but compare real daemon roots and fresh procd instance identities.
    ubus call service list '{"name":"dnsmasq"}' > "$report/dns-service.$1.json"
    lua - "$report" "$1" "$2" <<'LUA'
local fs=require('nixio.fs'); local json=require('luci.jsonc')
local directory,label,port=arg[1],arg[2],assert(tonumber(arg[3]))
local prefix=directory..'/dns-identity.'..label
local function read(path)
    local f=io.open(path,'rb'); if not f then return nil end
    local value=f:read('*a');f:close();return value
end
local function write(path,value)
    local f=assert(io.open(path,'wb'));f:write(value);f:close()
end
local target=assert(fs.realpath('/usr/sbin/dnsmasq'))
local cache={}
local function process(pid)
    if cache[pid] then return not cache[pid].vanished_during_capture and cache[pid] or nil end
    local stat=read('/proc/'..pid..'/stat')
    if not stat then assert(not fs.stat('/proc/'..pid),'missing live process identity: '..pid);return nil end
    local fields={}
    for value in assert(stat:match('^%d+ %(.*%) (.*)$')):gmatch('%S+') do fields[#fields+1]=value end
    local row={pid=pid,ppid=assert(tonumber(fields[2])),state=fields[1],startticks=assert(fields[20]),raw_stat=stat,argv={},socket_fds={}}
    local cmdline=read('/proc/'..pid..'/cmdline') or ''
    for value in cmdline:gmatch('([^%z]*)%z') do row.argv[#row.argv+1]=value end
    row.cmdline_file=prefix..'.pid-'..pid..'.cmdline'
    cache[pid]=row
    write(prefix..'.pid-'..pid..'.stat',stat)
    write(row.cmdline_file,cmdline)
    row.exe=fs.readlink('/proc/'..pid..'/exe')
    if row.state=='Z' then row.vanished_during_capture=true;return nil end
    if not row.exe then
        row.rechecked_stat=read('/proc/'..pid..'/stat')
        local state=row.rechecked_stat and row.rechecked_stat:match('^%d+ %(.*%) (%S+)')
        if not fs.stat('/proc/'..pid) or state=='Z' then
            row.vanished_during_capture=true;return nil
        end
        error('missing live executable identity: '..pid)
    end
    local iterator=fs.dir('/proc/'..pid..'/fd')
    if iterator then for fd in iterator do
        local value=fs.readlink('/proc/'..pid..'/fd/'..fd)
        if value and value:match('^socket:%[') then row.socket_fds[#row.socket_fds+1]={fd=fd,target=value} end
    end end
    return row
end
local function ancestors(pid,visit)
    local seen={}
    while pid>0 do
        assert(not seen[pid],'cyclic process ancestry');seen[pid]=true
        local row=process(pid);if not row then return end
        visit(row);pid=row.ppid
    end
end
local pidof,service,udp='',nil,nil
local ids,roots,lines,missing={},{},{},{}
local ok,err=pcall(function()
local f=assert(io.popen('pidof dnsmasq','r'));pidof=f:read('*a');f:close()
for value in pidof:gmatch('%d+') do ids[#ids+1]=tonumber(value) end
table.sort(ids)
write(directory..'/dns-pids.'..label,table.concat(ids,'\n')..'\n')
for _,pid in ipairs(ids) do
    local row=process(pid)
    if not row then missing[#missing+1]=pid
    elseif row.state~='Z' and row.exe==target then
        local root=row
        ancestors(pid,function(parent) if parent.state~='Z' and parent.exe==target then root=parent end end)
        roots[root.pid]=root
    end
end
assert(next(roots),'no live dnsmasq daemon identity')
service=assert(json.parse(assert(read(directory..'/dns-service.'..label..'.json'))))
local instances=assert(service.dnsmasq and service.dnsmasq.instances,'missing procd dnsmasq instances')
local registered,count={},0
for name,instance in pairs(instances) do
    local row=assert(process(assert(tonumber(instance.pid))),'missing live procd instance')
    assert(instance.running==true and row.state~='Z','dnsmasq instance not running')
    registered[row.pid]=true;count=count+1
    lines[#lines+1]='procd '..name..' '..row.pid..' '..row.startticks
    local descendant=false
    for _,root in pairs(roots) do ancestors(root.pid,function(parent) if parent.pid==row.pid then descendant=true end end) end
    assert(descendant,'procd instance has no real dnsmasq daemon')
end
assert(count>0,'no procd dnsmasq instance')
udp=assert(read('/proc/net/udp'));local inodes={}
for line in udp:gmatch('[^\n]+') do
    local fields={};for value in line:gmatch('%S+') do fields[#fields+1]=value end
    local hex=fields[2] and fields[2]:match(':(%x+)$')
    if hex and tonumber(hex,16)==port then inodes[assert(fields[10])]=true end
end
local listener=false
for _,root in pairs(roots) do
    lines[#lines+1]='daemon '..root.pid..' '..root.startticks..' '..root.exe
    local owned=false
    for _,fd in ipairs(root.socket_fds) do if inodes[fd.target:match('^socket:%[(%d+)%]$')] then owned=true end end
    if owned then
        local managed=false
        ancestors(root.pid,function(parent) if registered[parent.pid] then managed=true end end)
        assert(managed,'DNS listener is outside registered dnsmasq instances')
        listener=true
    end
end
assert(listener,'no registered real dnsmasq daemon owns the DNS UDP listener')
table.sort(lines)
end)
local processes={}
for _,row in pairs(cache) do processes[#processes+1]=row end
table.sort(processes,function(a,b)return a.pid<b.pid end)
write(prefix..'.raw.json',json.stringify({error=not ok and tostring(err) or nil,raw_pidof=pidof,all_pidof_pids=ids,vanished_before_capture=missing,
    processes=processes,service=service,udp=udp,udp6=read('/proc/net/udp6'),tcp=read('/proc/net/tcp'),tcp6=read('/proc/net/tcp6')},1))
assert(ok,err)
write(directory..'/dns-daemons.'..label,table.concat(lines,'\n')..'\n')
LUA
}

flow started
/etc/init.d/dnsmasq reload > "$report/dnsmasq-reload.log" 2>&1
sleep 5
flow after-dnsmasq-reload
dnsmasq_snapshot before 53
sleep 20
[ "$(awk '{print $22}' "/proc/$core_pid/stat")" = "$core_start" ]
dnsmasq_snapshot after 53
cmp -s "$report/dns-daemons.before" "$report/dns-daemons.after"
flow stable
echo 'CLIENT_INIT_NFT_DNS_RELOAD_PASSED'
