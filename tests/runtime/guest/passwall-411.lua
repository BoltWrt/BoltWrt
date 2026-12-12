-- Native 4.1.1 configuration. No legacy schema or migration fixture is used.
-- All peers and credentials are private to a disposable acceptance guest.
local mode = assert(arg[1], "expected prepare, verify, verify-rollback or generate")
local root = "/root/boltwrt-upgrade-fixture"
local original = root .. "/current-411"
local uci = require("uci").cursor()
local function read(path)
    local f=assert(io.open(path,"rb")); local s=f:read("*a"); f:close(); return s
end
local function write(path, content)
    local f=assert(io.open(path,"wb")); assert(f:write(content)); f:close()
end
local function release(value)
    assert(read("/etc/openwrt_release"):find("DISTRIB_RELEASE='" .. value .. "'",1,true), "unexpected fixture release")
end
local function put(config,id,kind,options)
    assert(not uci:get(config,id), "fixture section already exists: " .. id)
    assert(uci:set(config,id,kind))
    for key,value in pairs(options) do assert(uci:set(config,id,key,value)) end
end
local uuid="00000000-0000-4000-8000-000000000001"
local server_ids={"bw401_vless","bw401_vless_tls","bw401_sbss","bw401_native"}
local runtime={dnsmasq_servers=true,dnsmasq_dns_redirect=true,dnsmasq_noresolv=true,
    dnsmasq_resolvfile=true,dnsmasq_runtime_resolvfile=true,dnsmasq_restart_pending=true}

if mode=="prepare" then
    release(os.getenv("BOLTWRT_TEST_PREPARE_RELEASE") or "4.1.1")
    assert(read(root .. "/intent"):match("^(enabled)%s*$") or read(root .. "/intent"):match("^(disabled)%s*$"))
    assert(not io.open(original .. "/passwall2"), "current fixture already prepared")
    local enabled=read(root .. "/intent"):match("^enabled")~=nil
    local pin_process=assert(io.popen("openssl x509 -in " .. root .. "/test.crt -outform DER | openssl dgst -sha256"))
    local pin=assert(pin_process:read("*a"):match("(%x+)%s*$")); assert(pin_process:close()); assert(#pin==64)
    for _,item in ipairs({
        {"bw401_vless", "Xray","vless","19100","bw411_vless_account"},
        {"bw401_vless_tls","Xray","vless","19105","bw411_vless_tls_account"},
        {"bw401_sbss","sing-box","shadowsocks","19101",nil},
        {"bw401_native","sing-box","hysteria2","19102","bw411_hysteria_account"},
    }) do
        local id,core,protocol,port,account=unpack(item)
        local options={type=core,protocol=protocol,port=port,enable="1",bind_local="1",
            firewall_allow="0",accept_lan="1",remarks="正式版原生配置 " .. id,transport="raw"}
        if account then
            put("passwall2_server",account,"user",{username=account,uuid=uuid,password="fixture-native"})
            options.users={account}
        end
        if protocol=="shadowsocks" then options.ss_method="aes-128-gcm"; options.ss_password="fixture-sbss" end
        if id=="bw401_vless_tls" or protocol=="hysteria2" then
            options.tls="1";options.tls_certificateFile=root .. "/test.crt";options.tls_keyFile=root .. "/test.key"
        end
        put("passwall2_server",id,"server",options)
    end
    local nodes={
        bw401_xray={type="Xray",protocol="vless",address="127.0.0.1",port="19100",uuid=uuid,transport="raw",encryption="none",tls="0"},
        bw401_xray_tls={type="Xray",protocol="vless",address="127.0.0.1",port="19105",uuid=uuid,transport="raw",encryption="none",tls="1",tls_serverName="boltwrt-upgrade-fixture.invalid",tls_pinSHA256=pin,tls_allowInsecure="0"},
        bw401_singbox={type="sing-box",protocol="shadowsocks",address="127.0.0.1",port="19101",ss_method="aes-128-gcm",password="fixture-sbss"},
        bw401_hysteria={type="sing-box",protocol="hysteria2",address="127.0.0.1",port="19102",hysteria2_auth_password="fixture-native",tls="1",tls_serverName="boltwrt-upgrade-fixture.invalid",tls_allowInsecure="1"},
        bw401_ss={type="SS-Rust",address="127.0.0.1",port="19101",method="aes-128-gcm",password="fixture-sbss"},
        bw401_ws={type="sing-box",protocol="vless",address="127.0.0.1",port="19100",uuid=uuid,transport="ws",ws_path="/ws?token=a%2Fb&ed=2048&eh=Sec-WebSocket-Protocol"},
    }
    for id,options in pairs(nodes) do options.remarks="原生 4.1.1 " .. id;put("passwall2",id,"nodes",options) end
    put("passwall2","bw401_acl_global","acl_rule",{enabled="1",mode="2",boltwrt_401_legacy_acl="1",remarks="Earlier migrated ACL retained in 4.1.1",sources={"10.126.0.33","10.126.0.34"},tcp_redir_ports="1:65535",udp_redir_ports="1:65535"})
    put("passwall2","bw401_acl_node","acl_rule",{enabled="0",mode="1",node="bw401_xray",remarks="Native explicit ACL",sources={"10.126.0.35"},tcp_redir_ports="443"})
    put("passwall2","bw401_acl_bypass","acl_rule",{enabled="1",mode="0",remarks="Native bypass ACL",sources={"10.126.0.36"}})
    local values={enabled=enabled and "1" or "0",node="bw401_xray_tls",node_socks_port="19088",
        localhost_proxy="1",client_proxy="1",socks_enabled="0",acl_enable="1",dns_redirect="0",
        direct_dns_protocol="udp",direct_dns="127.0.0.1:19553",remote_dns_protocol="udp",remote_dns="127.0.0.1:19553"}
    uci:foreach("passwall2","global",function(s) for k,v in pairs(values) do assert(uci:set("passwall2",s[".name"],k,v)) end end)
    uci:foreach("passwall2_server","global",function(s) assert(uci:set("passwall2_server",s[".name"],"enable",enabled and "1" or "0")) end)
    uci:foreach("dhcp","dnsmasq",function(s)
        assert(uci:set("dhcp",s[".name"],"server",{"127.0.0.1#19553","/preserved.boltwrt.invalid/127.0.0.1#19553"}))
        assert(uci:set("dhcp",s[".name"],"noresolv","1"))
    end)
    assert(uci:commit("dhcp"))
    for _,config in ipairs({"passwall2","passwall2_server"}) do assert(uci:commit(config)) end
    assert(os.execute("umask 077; mkdir -p " .. original .. "/state")==0)
    for _,config in ipairs({"passwall2","passwall2_server"}) do
        write(original .. "/" .. config,read("/etc/config/" .. config))
        local f=assert(io.open("/etc/sysupgrade.conf","a"));f:write(original .. "/" .. config .. "\n");f:close()
    end
    -- The loopback DNS peer is part of this synthetic user's retained config.
    -- rc.local runs before PassWall2's S99 boot; no host DNS settings are used.
    local rc=read("/etc/rc.local")
    local command="dnsmasq -k -C /dev/null --no-resolv --no-hosts --bind-interfaces --pid-file=/tmp/boltwrt-fixture-dns.pid --listen-address=127.0.0.1 --port=19553 --user=root --group=root --address=/fixture.boltwrt.example.com/93.184.215.14 --local=/fixture.boltwrt.example.com/ >/tmp/boltwrt-fixture-dns.log 2>&1 </dev/null &\n"
    local count;rc,count=rc:gsub("exit 0%s*$",command .. "exit 0\n");assert(count==1,"unexpected original rc.local")
    write("/etc/rc.local",rc)
    write("/usr/share/passwall2/domains_excluded","fixture-direct.boltwrt.invalid\n")
    print("PASS prepared modern 4.1.1 native client/server/account/ACL configuration; no legacy schema or migration invoked")
elseif mode=="verify" or mode=="verify-rollback" then
    release(mode=="verify-rollback" and "4.1.1" or assert(os.getenv("BOLTWRT_TEST_RELEASE")))
    local old=require("uci").cursor(original,original .. "/state")
    local function equal(a,b)
        if type(a)~=type(b) then return false end
        if type(a)~="table" then return a==b end
        if #a~=#b then return false end
        for i,v in ipairs(a) do if v~=b[i] then return false end end
        return true
    end
    for _,config in ipairs({"passwall2","passwall2_server"}) do
        local count=0;local seen={}
        old:foreach(config,nil,function(s)
            count=count+1;seen[s[".name"]]=true
            assert(uci:get(config,s[".name"])==s[".type"],"native section schema or identity changed: " .. s[".name"])
            for k,v in pairs(s) do
                if k:sub(1,1)~="." and not runtime[k] then assert(equal(uci:get(config,s[".name"],k),v),"native UCI value changed: " .. s[".name"] .. "." .. k) end
            end
            local current=assert(uci:get_all(config,s[".name"]))
            for k in pairs(current) do if k:sub(1,1)~="." and not runtime[k] then assert(s[k]~=nil,"unexpected native option: " .. k) end end
        end)
        local actual=0;uci:foreach(config,nil,function(s) actual=actual+1;assert(seen[s[".name"]],"unexpected account or section") end)
        assert(actual==count)
    end
    assert(read("/usr/share/passwall2/domains_excluded")=="fixture-direct.boltwrt.invalid\n")
    for _,id in ipairs(server_ids) do assert(uci:get("passwall2_server",id)=="server") end
    assert(not io.open(root .. "/legacy-400/passwall2"),"old fixture used in current baseline")
    print("PASS preserved original 4.1.1 UCI semantics, modern accounts, TLS choices, ACLs and exclusions")
elseif mode=="generate" then
    release(assert(os.getenv("BOLTWRT_TEST_RELEASE")))
    local json=require("luci.jsonc");local api=require("luci.passwall2.api")
    local directory="/tmp/boltwrt-401-generated";assert(os.execute("umask 077; mkdir -p " .. directory)==0)
    local inventory={}
    for _,id in ipairs(server_ids) do
        local node=api.uci_get_s(id)
        local config=require("luci.passwall2." .. (node.type=="Xray" and "util_xray" or "util_sing-box")).gen_config_server(node)
        assert(config.inbounds[1].listen=="127.0.0.1")
        local path=directory .. "/" .. id .. ".json";write(path,json.stringify(config,1))
        local check=node.type=="Xray" and "/usr/bin/xray run -test -c " or "/usr/bin/sing-box check -c "
        assert(os.execute(check .. path .. " >" .. directory .. "/" .. id .. ".check.log 2>&1")==0,"core rejected current server: " .. id)
        inventory[#inventory+1]={id=id,type=node.type,path=path,shipped_core_check=true}
    end
    local options={flag="bw411",node="bw401_xray",no_run=true,local_socks_address="127.0.0.1",local_socks_port=19080,dns_listen_port=15353,direct_dns_udp_server="127.0.0.1",direct_dns_udp_port=19553,direct_dns_query_strategy="UseIP",remote_dns_tcp_server="127.0.0.1",remote_dns_tcp_port=19553,remote_dns_query_strategy="UseIP",remote_dns_detour="remote",dns_cache="1"}
    write(directory .. "/client-xray.json",require("luci.passwall2.util_xray").gen_config(options))
    options.node="bw401_xray_tls";options.flag="bw411tls";options.local_socks_port=19083;options.loglevel="debug"
    write(directory .. "/client-xray-tls.json",require("luci.passwall2.util_xray").gen_config(options))
    options.loglevel=nil;options.node="bw401_singbox";options.flag="bw411sb";options.local_socks_port=19081
    write(directory .. "/client-singbox.json",require("luci.passwall2.util_sing-box").gen_config(options))
    options.node="bw401_hysteria";options.local_socks_port=19082
    write(directory .. "/client-hysteria.json",require("luci.passwall2.util_sing-box").gen_config(options))
    write(directory .. "/client-ss-libev.json",require("luci.passwall2.util_shadowsocks").gen_config({node="bw401_ss",local_addr="127.0.0.1",local_port=19085,local_socks_address="127.0.0.1",local_socks_port=19085,mode="tcp_only"}))
    write(directory .. "/inventory.json",json.stringify(inventory,1))
    print("PASS actual native 4.1.1 client/server generators and shipped core configuration checks")
else error("unexpected current fixture mode") end
