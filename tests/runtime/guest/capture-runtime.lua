-- Read-only /proc snapshot. Credentials and logs stay in the private case tar.
local fs = require 'nixio.fs'
local json = require 'luci.jsonc'
local function read(path)
    local file = io.open(path, 'rb')
    if not file then return false end
    local value = file:read('*a') or ''
    file:close()
    return value
end
local rows = {}
for name in fs.dir('/proc') do
    if name:match('^%d+$') then
        local root = '/proc/' .. name
        local stat = read(root .. '/stat')
        if type(stat) == 'string' then
            local fields = {}
            for value in (stat:match('^%d+ %b() (.*)') or ''):gmatch('%S+') do
                fields[#fields + 1] = value
            end
            local descriptors = {}
            local directory = fs.dir(root .. '/fd')
            if directory then
                for fd in directory do descriptors[fd] = fs.readlink(root .. '/fd/' .. fd) or false end
            end
            local command = read(root .. '/cmdline')
            rows[#rows + 1] = {pid=tonumber(name), ppid=tonumber(fields[2]), state=fields[1],
                starttime_ticks=fields[20], command=type(command) == 'string' and command:gsub('%z', ' ') or false,
                wchan=read(root .. '/wchan'), descriptors=descriptors}
        end
    end
end
table.sort(rows, function(a, b) return a.pid < b.pid end)
print(json.stringify({boot_id=read('/proc/sys/kernel/random/boot_id'), uptime=read('/proc/uptime'),
    kernel_locks=read('/proc/locks'), processes=rows}))
