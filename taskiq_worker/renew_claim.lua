-- A claim that is gone is taken again: it lapsed in a Redis outage, or the run
-- never got it because Redis was away at its start.
local owner = redis.call('GET', KEYS[1])
if not owner or owner == ARGV[1] then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
    return 1
end
return 0
