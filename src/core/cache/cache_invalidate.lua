-- KEYS = version counters to retire
-- A read then finds the counter missing, and the next reservation starts a new
-- generation.
return redis.call('DEL', unpack(KEYS))
