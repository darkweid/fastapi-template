"""Lua sources for the steps that must not interleave: spread over round-trips, two
concurrent callers would both pass, and a session wipe could slip in between."""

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
