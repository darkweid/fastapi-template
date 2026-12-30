-- One operation: over two round-trips, two concurrent callers would both read the
-- value as current and both proceed.
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
    return 'INVALID'
end

-- Not GETDEL: that deletes on a mismatch too, so anyone presenting a superseded
-- value would delete what replaced it.
redis.call('DEL', unpack(KEYS))

return 'OK'
