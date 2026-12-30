local challenge_key = KEYS[1]
local presented_value = ARGV[1]

-- One operation: over two round-trips, two concurrent requests would both read
-- the value as live and both proceed.
local active = redis.call('GET', challenge_key)
if active ~= presented_value then
    return 'INVALID'
end

-- Not GETDEL: that deletes on a mismatch too, so anyone presenting a superseded
-- value would retire the owner's live challenge.
redis.call('DEL', unpack(KEYS))

return 'OK'
