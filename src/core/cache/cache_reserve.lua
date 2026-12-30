-- KEYS = version counters: [1] namespace, [2..] tags in the key's own order
-- ARGV[1] = reservation ttl
-- Returns the generation of every counter, starting the absent ones from the server
-- clock: one recreated after an invalidation or an eviction never lands on the
-- generation of a value still stored.
local now = redis.call('TIME')
local generation = now[1] .. string.format('%06d', tonumber(now[2]))
local versions = {}
for index = 1, #KEYS do
    local version = redis.call('GET', KEYS[index])
    if not version then
        version = generation
        redis.call('SET', KEYS[index], version, 'EX', ARGV[1])
    end
    versions[index] = version
end
-- A started counter lives for the reservation ttl, so a miss that stores nothing
-- does not fill a Redis that evicts nothing. EXPIRE comes after every SET: past its
-- first write a script is no longer refused, and a full Redis must refuse this one.
for index = 1, #KEYS do
    if redis.call('TTL', KEYS[index]) < tonumber(ARGV[1]) then
        redis.call('EXPIRE', KEYS[index], ARGV[1])
    end
end
return versions
