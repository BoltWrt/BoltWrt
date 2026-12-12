-- Native UCI/DNS probes for disposable full-system acceptance, never host tools.
local json = require "luci.jsonc"
local fs = require "nixio.fs"
local nixio = require "nixio"
local runtime = {dnsmasq_servers=true,dnsmasq_dns_redirect=true,dnsmasq_noresolv=true,
 dnsmasq_resolvfile=true,dnsmasq_runtime_resolvfile=true,dnsmasq_restart_pending=true}
local function read(path)
 local f=assert(io.open(path,"rb"));local value=f:read("*a");f:close();return value
end
local function snapshot(root)
 local c=require("uci").cursor(root and root.."/etc/config" or nil)
 local result={}
 for _,config in ipairs({"passwall2","passwall2_server"}) do
  local sections={}
  assert(c:load(config),"cannot load "..config)
  c:foreach(config,nil,function(section)
   local entry={type=section[".type"],options={}}
   if not section[".anonymous"] then entry.name=section[".name"] end
   for k,v in pairs(section) do
    if k:sub(1,1)~="." and not(config=="passwall2" and section[".type"]=="global" and runtime[k]) then
     entry.options[k]=v
    end
   end
   sections[#sections+1]=entry
  end)
  result[config]=sections;c:unload(config)
 end
 result.domains_excluded=read((root or "").."/usr/share/passwall2/domains_excluded")
 print(json.stringify(result))
end
local function dns(port)
 local labels={}
 for label in ("bwa.boltwrt.example.com"):gmatch("[^.]+") do labels[#labels+1]=string.char(#label)..label end
 local question="\066\087\001\000\000\001\000\000\000\000\000\000"..table.concat(labels).."\000\000\001\000\001"
 local sock=assert(nixio.socket("inet","dgram"))
 assert(sock:setopt("socket","rcvtimeo",5));assert(sock:connect("127.0.0.1",tonumber(port)))
 assert(sock:send(question)==#question);local reply=sock:recv(4096);sock:close()
 assert(reply and #reply>12 and reply:byte(4)%16==0,"DNS query failed")
 assert(reply:find("\198\018\000\044",1,true),"DNS answer differs")
 print(json.stringify({port=tonumber(port),bytes=#reply,rcode=reply:byte(4)%16,address="198.18.0.44"}))
end
local function configure()
 local c=require("uci").cursor()
 assert(c:set("passwall2","bwa_socks","nodes"))
 for key,value in pairs({type="Xray",protocol="socks",address="127.0.0.1",port="19810",
  remarks="验收 备注 '单引号' \"双引号\"\n下一行"}) do assert(c:set("passwall2","bwa_socks",key,value)) end
 c:foreach("passwall2","global",function(s)
  for k,v in pairs({enabled="1",node="bwa_socks",node_socks_port="19088",localhost_proxy="1",client_proxy="1",
   socks_enabled="0",acl_enable="0",dns_redirect="0",direct_dns_protocol="udp",direct_dns="127.0.0.1:20153",
   remote_dns_protocol="udp",remote_dns="127.0.0.1:20153",loglevel="debug"}) do assert(c:set("passwall2",s[".name"],k,v)) end
 end)
 c:foreach("passwall2","global_delay",function(s)
  assert(c:set("passwall2",s[".name"],"start_delay","0"))
  assert(c:set("passwall2",s[".name"],"start_daemon","1"))
 end)
 c:foreach("passwall2_server","global",function(s) assert(c:set("passwall2_server",s[".name"],"enable","0")) end)
 assert(c:commit("passwall2"));assert(c:commit("passwall2_server"))
end
if arg[1]=="snapshot" then snapshot(arg[2])
elseif arg[1]=="configure" then configure()
elseif arg[1]=="dns" then dns(arg[2] or "53")
elseif arg[1]=="expire" then
 assert(arg[2]:match("^[a-f0-9]+$") and #arg[2]==32)
 local path="/tmp/passwall2-backups/"..arg[2].."/meta"
 local value=assert(json.parse(read(path)));value.created=os.time()-601
 assert(fs.writefile(path,json.stringify(value)))
else error("unknown advanced-state command") end
