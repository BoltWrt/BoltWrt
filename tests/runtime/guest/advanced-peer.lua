-- One local HTTP peer; append each observed request for actual traffic evidence.
local nixio=require "nixio"
local socket=assert(nixio.socket("inet","stream"))
assert(socket:setopt("socket","reuseaddr",1));assert(socket:bind("127.0.0.1",19811));assert(socket:listen(16))
while true do
 local peer=assert(socket:accept());peer:setopt("socket","rcvtimeo",5)
 local bytes=peer:recv(65536) or ""
 local f=assert(io.open(arg[1],"ab"));f:write(bytes,"\n");f:close()
 local body="BOLTWRT_ADVANCED_LOCAL_PEER\n"
 local response="HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\nContent-Length: "..#body.."\r\n\r\n"..body
 local offset=1
 while offset<=#response do local n=peer:send(response:sub(offset));if not n or n<=0 then break end;offset=offset+n end
 peer:close()
end
