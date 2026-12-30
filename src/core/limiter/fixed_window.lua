local key = KEYS[1]
local limit = tonumber(ARGV[1])
local expire_time = tonumber(ARGV[2])

local current = tonumber(redis.call('GET', key) or '0')
if current <= 0 then
    redis.call('SET', key, 1, 'PX', expire_time)
    return 0
end
if current + 1 > limit then
    -- 0 means admitted, yet PTTL reads 0 in the key's last millisecond (and -1
    -- on a key whose TTL was removed): a refusal always answers at least 1.
    return math.max(redis.call('PTTL', key), 1)
end
redis.call('INCR', key)
return 0
