"""
Lua sources for the steps that must not interleave. Rotation reads the live
refresh key, settles on a verdict, stamps the used marker and registers the
replacement pair as one operation; consuming a single-use challenge compares
its value and deletes it, with a key that belongs to it, as one; a login attempt
or a mailed link is checked against its limit and counted as one. Spread over
round-trips, two concurrent callers both come back valid, and a session wipe can
slip between them.

Importing this module only reads the files - Redis parses a script on its first
EVAL, so a syntax error here surfaces on the first call, never at startup.
"""

from pathlib import Path

ROTATE_REFRESH_TOKEN_SCRIPT = (
    Path(__file__).with_name("rotate_refresh_token.lua").read_text(encoding="utf-8")
)

CONSUME_CHALLENGE_SCRIPT = (
    Path(__file__).with_name("consume_challenge.lua").read_text(encoding="utf-8")
)

TAKE_LOGIN_SLOT_SCRIPT = (
    Path(__file__).with_name("take_login_slot.lua").read_text(encoding="utf-8")
)

GIVE_BACK_LOGIN_SLOT_SCRIPT = (
    Path(__file__).with_name("give_back_login_slot.lua").read_text(encoding="utf-8")
)

CLAIM_SEND_SLOT_SCRIPT = (
    Path(__file__).with_name("claim_send_slot.lua").read_text(encoding="utf-8")
)
