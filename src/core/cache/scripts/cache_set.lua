-- KEYS = version counters: [1] namespace, [2..] tags in the key's own order
-- ARGV[1] = "{prefix}:{namespace}", ARGV[2] = suffix, ARGV[3] = payload,
-- ARGV[4] = value ttl,
-- ARGV[5..] = reserved generation of each counter, in the order of KEYS
-- Returns 1 when the value was stored, 0 when a counter is gone or restarted
-- since the reservation: the value may predate the invalidation that did it.
-- A counter gone before its value makes the value unreachable, so one due to expire
-- sooner is raised to the value ttl; GT never shortens one that a longer-lived value
-- needs. The value is written first: a full Redis refuses that SET before anything
-- has changed.
for index = 1, #KEYS do
    if redis.call('GET', KEYS[index]) ~= ARGV[4 + index] then
        return 0
    end
end
local versions = table.concat(ARGV, '.', 5)
redis.call('SET', ARGV[1] .. ':v' .. versions .. ':' .. ARGV[2], ARGV[3], 'EX', ARGV[4])
for index = 1, #KEYS do
    redis.call('EXPIRE', KEYS[index], ARGV[4], 'GT')
end
return 1
