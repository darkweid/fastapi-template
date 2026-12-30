local counter_key = KEYS[1]
local limit = tonumber(ARGV[1])
local window_seconds = tonumber(ARGV[2])

local taken = tonumber(redis.call('GET', counter_key) or '0')
local admitted = taken < limit
if admitted then
    redis.call('INCR', counter_key)
end

-- The first slot starts the window and later ones never push it forward.
local remaining = redis.call('TTL', counter_key)
if remaining < 0 then
    redis.call('EXPIRE', counter_key, window_seconds)
    remaining = window_seconds
end

if admitted then
    return 0
end

-- 0 means admitted, yet TTL reads 0 in the key's last half second.
return math.max(remaining, 1)
