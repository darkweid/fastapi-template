-- A sign-in or a password reset may have cleared the counter since the slot was
-- taken: a plain DECR would then leave it at -1, with no expiry.
if tonumber(redis.call('GET', KEYS[1]) or '0') > 0 then
    redis.call('DECR', KEYS[1])
end

return 0
