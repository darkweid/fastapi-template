local sends_key = KEYS[1]
local owner = ARGV[1]
local interval_ms = tonumber(ARGV[2]) * 1000
local busy_interval_ms = tonumber(ARGV[3]) * 1000
local busy_after = tonumber(ARGV[4])
local day_seconds = tonumber(ARGV[5])

local time = redis.call('TIME')
local now_ms = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)

redis.call('ZREMRANGEBYSCORE', sends_key, '-inf', now_ms - day_seconds * 1000)
local sent = redis.call('ZCARD', sends_key)
if sent > 0 then
    local last_ms = tonumber(redis.call('ZRANGE', sends_key, -1, -1, 'WITHSCORES')[2])
    local wait_ms = sent >= busy_after and busy_interval_ms or interval_ms
    if now_ms - last_ms < wait_ms then
        return 0
    end
end

redis.call('ZADD', sends_key, now_ms, owner)
redis.call('EXPIRE', sends_key, day_seconds)

return 1
