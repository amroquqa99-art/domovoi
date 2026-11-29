from __future__ import annotations

from uuid import uuid4

import pytest

from domovoi.handlers.intercom import (
    IntercomHandler,
    _ANNOUNCE_BARE_RE,
    _ANNOUNCE_TO_RE,
    _TELL_RE,
    _normalize_room_phrase,
    _resolve_target_rooms,
)
from domovoi.models import Context


# ─── Regex tests ────────────────────────────────────────────────────────────

def test_announce_to_regex_with_explicit_recipient_and_colon() -> None:
    m = _ANNOUNCE_TO_RE.match("announce to the house: dinner's ready")
    assert m and m.group("room") == "the house" and m.group("message") == "dinner's ready"


def test_announce_to_regex_in_room_form_with_comma() -> None:
    m = _ANNOUNCE_TO_RE.match("announce in the kitchen, someone is at the door")
    assert m and m.group("room") == "the kitchen"
    assert m.group("message") == "someone is at the door"


def test_announce_to_regex_requires_punctuation_separator() -> None:
    """The explicit-recipient form needs a colon or comma between room and
    message — without it the lazy room capture can't tell where the
    recipient ends. Bare broadcasts (no recipient) skip this constraint
    via _ANNOUNCE_BARE_RE."""
    assert not _ANNOUNCE_TO_RE.match("announce in the kitchen someone is at the door")


def test_announce_bare_regex_with_colon() -> None:
    m = _ANNOUNCE_BARE_RE.match("announce: pizza is here")
    assert m and m.group("message") == "pizza is here"


def test_announce_bare_regex_no_colon() -> None:
    m = _ANNOUNCE_BARE_RE.match("announce dinner is ready")
    assert m and m.group("message") == "dinner is ready"


def test_broadcast_alias_works_for_both_forms() -> None:
    assert _ANNOUNCE_BARE_RE.match("broadcast: the package arrived")
    assert _ANNOUNCE_TO_RE.match("broadcast to the house: pizza")


def test_tell_regex_broadcast_phrases() -> None:
    """The TELL pattern is intentionally restricted to clear broadcast
    phrases — single-room "tell the kitchen X" routes through
    "announce in the kitchen X" instead, since "tell" overlaps with
    conversational requests like "tell the time" or "tell me a joke"."""
    for s in (
        "tell everyone dinner is ready",
        "tell everybody the package is here",
        "tell the house pizza arrived",
        "tell all rooms power is back",
    ):
        m = _TELL_RE.match(s)
        assert m, f"expected match: {s!r}"


def test_tell_regex_does_not_swallow_qa_phrasings() -> None:
    """QA phrasings like "tell me a story" must NOT match — they should
    fall through to Ollama. Regression test for an earlier draft of the
    pattern that captured "me" as the recipient."""
    for s in (
        "tell me a story",
        "tell me about jupiter",
        "tell me what time it is",
        "tell the time",
        "tell us when to leave",
    ):
        assert not _TELL_RE.match(s), f"unexpected match: {s!r}"


# ─── Room resolution ────────────────────────────────────────────────────────

def test_normalize_room_phrase_strips_the_prefix() -> None:
    assert _normalize_room_phrase("The Kitchen") == "kitchen"
    assert _normalize_room_phrase("the Living Room") == "living room"


def test_resolve_target_rooms_broadcast_phrases() -> None:
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"kitchen": (6600, 8001), "garage": (6601, 8002)}
    try:
        for phrase in ("the house", "everyone", "everywhere", "every room", "all rooms"):
            result = _resolve_target_rooms(phrase)
            assert result is not None
            assert set(result) == {"kitchen", "garage"}
    finally:
        mpd_module._room_ports = {}


def test_resolve_target_rooms_specific_room() -> None:
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"kitchen": (6600, 8001), "garage": (6601, 8002)}
    try:
        assert _resolve_target_rooms("the kitchen") == ["kitchen"]
        assert _resolve_target_rooms("garage") == ["garage"]
    finally:
        mpd_module._room_ports = {}


def test_resolve_target_rooms_loose_match_on_spaces_underscores() -> None:
    """Spoken "living room" should match a room_id of "living_room" or
    "livingroom" — collapse spaces / underscores before comparing."""
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"living_room": (6600, 8001)}
    try:
        assert _resolve_target_rooms("the living room") == ["living_room"]
        assert _resolve_target_rooms("living room") == ["living_room"]
    finally:
        mpd_module._room_ports = {}


def test_resolve_target_rooms_unknown_returns_none() -> None:
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"kitchen": (6600, 8001)}
    try:
        assert _resolve_target_rooms("the basement") is None
    finally:
        mpd_module._room_ports = {}


def test_resolve_target_rooms_no_provisioned_rooms_returns_none() -> None:
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {}
    assert _resolve_target_rooms("the house") is None
    assert _resolve_target_rooms(None) is None


# ─── Behavior ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_announce_to_house_populates_response_targets() -> None:
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"kitchen": (6600, 8001), "garage": (6601, 8002)}
    try:
        handler = IntercomHandler()
        ctx = Context(session_id=uuid4(), room_id="kitchen", online=True)
        m = _ANNOUNCE_TO_RE.match("announce to the house: dinner is ready")
        assert m
        response = await handler._from_match(m, ctx, None)

        assert "broadcasting" in response.text.lower()
        assert response.announce_text == "dinner is ready"
        assert set(response.announce_to_rooms) == {"kitchen", "garage"}
    finally:
        mpd_module._room_ports = {}


@pytest.mark.asyncio
async def test_announce_to_specific_room_picks_one() -> None:
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"kitchen": (6600, 8001), "garage": (6601, 8002)}
    try:
        handler = IntercomHandler()
        ctx = Context(session_id=uuid4(), room_id="kitchen", online=True)
        m = _ANNOUNCE_TO_RE.match("announce in the garage: someone's at the door")
        assert m
        response = await handler._from_match(m, ctx, None)

        assert "garage" in response.text.lower()
        assert response.announce_text == "someone's at the door"
        assert response.announce_to_rooms == ["garage"]
    finally:
        mpd_module._room_ports = {}


@pytest.mark.asyncio
async def test_announce_to_unknown_room_returns_helpful_error() -> None:
    """Once the regex commits, an unknown room phrase shouldn't fall
    through silently — IntercomHandler tells the user it didn't understand
    the room rather than broadcasting to nobody."""
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"kitchen": (6600, 8001)}
    try:
        handler = IntercomHandler()
        ctx = Context(session_id=uuid4(), room_id="kitchen", online=True)
        m = _ANNOUNCE_TO_RE.match("announce in the basement: someone is here")
        assert m
        response = await handler._from_match(m, ctx, None)
        assert "don't know" in response.text.lower()
        assert response.announce_to_rooms == []
        assert response.announce_text is None
    finally:
        mpd_module._room_ports = {}


@pytest.mark.asyncio
async def test_announce_with_no_provisioned_rooms() -> None:
    """If no Pis have ever connected, broadcasting is a no-op with a
    user-readable explanation rather than a stack trace."""
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {}
    handler = IntercomHandler()
    ctx = Context(session_id=uuid4(), room_id="kitchen", online=True)
    m = _ANNOUNCE_BARE_RE.match("announce dinner")
    assert m
    response = await handler._from_match(m, ctx, None)
    assert "no rooms" in response.text.lower()
    assert response.announce_to_rooms == []


@pytest.mark.asyncio
async def test_execute_from_tool_with_room_all() -> None:
    """LLM tool routing: 'all' / 'house' / 'everyone' / 'everywhere' all
    map to broadcast (recipient = None)."""
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"kitchen": (6600, 8001), "garage": (6601, 8002)}
    try:
        handler = IntercomHandler()
        ctx = Context(session_id=uuid4(), room_id="kitchen", online=True)
        for room_arg in ("all", "house", "everyone", "everywhere"):
            response = await handler.execute_from_tool(
                {"room": room_arg, "message": "test"}, ctx, None
            )
            assert set(response.announce_to_rooms) == {"kitchen", "garage"}
            assert response.announce_text == "test"
    finally:
        mpd_module._room_ports = {}


@pytest.mark.parametrize("said", [
    "tell everyone things", "tell everybody stuff", "announce stuff", "broadcast things",
])
def test_a_generic_object_is_never_broadcast(said: str) -> None:
    # G1: "can you announce stuff?" asks about the ability; the word
    # "stuff" is never played in every room.
    from domovoi.handlers.intercom import _ANNOUNCE_BARE_RE, _TELL_RE

    assert _ANNOUNCE_BARE_RE.match(said) is None and _TELL_RE.match(said) is None
    assert _TELL_RE.match("tell everyone dinner's ready") is not None


# ─── The house's own words for one (2026-11-28) ─────────────────────────────
#
# "can you make an announcement please? need to tell everyone at home that
# I am on my way", "let everyone know …", "tell the house …". The fast
# paths read the normalized, filler-stripped words (router), as here.

def _plain(said: str) -> str:
    from domovoi.router import normalize_transcript, strip_leading_filler, strip_request_preamble

    return strip_request_preamble(strip_leading_filler(normalize_transcript(said)))


@pytest.mark.parametrize("said", [
    "can you make an announcement", "Can you make an announcement please", "could you make an announcement",
    "would you make an announcement please?", "I need to make an announcement", "I want to make an announcement",
    "I'd like to make an announcement", "make an announcement", "can I make an announcement",
    "make an announcement to everyone, please", "I need to make an announcement about the party",
    "make an announcement, need to tell everyone",
])
def test_a_request_with_nothing_to_say_is_a_request_to_ask(said: str) -> None:
    from domovoi.handlers.intercom import _MAKE_ANNOUNCEMENT_RE, _match_message

    m = _MAKE_ANNOUNCEMENT_RE.match(_plain(said))
    assert m is not None, said
    assert _match_message(m) is None, said


@pytest.mark.parametrize(("said", "announced"), [
    ("can you make an announcement please? need to tell everyone at home that I am on my way", "I'm on my way"),
    ("can you make an announcement please need to tell everyone at home that I am on my way", "I'm on my way"),
    ("make an announcement: Dinner's ready", "Dinner's ready"),
    ("Make an announcement to everyone that the car is here", "the car is here"),
    ("I need to make an announcement. I want to let everyone know Jo is HOME", "Jo is HOME"),
    ("let everyone know dinner's ready", "dinner's ready"),
    ("Let everyone know that I am on my way", "I'm on my way"),
    ("let everyone at home know: Sam is back", "Sam is back"),
    ("let the house know that we're leaving", "we're leaving"),
    ("tell the house Sam is home", "Sam is home"),
    ("Tell everyone at home that I am on my way", "I'm on my way"),
])
def test_the_message_is_what_to_say_in_the_words_said(said: str, announced: str) -> None:
    from domovoi.handlers.intercom import _announce_request

    assert _announce_request(said) == (_announce_request(said)[0], announced)


@pytest.mark.parametrize("said", [
    "let me know when the pizza is ready", "let me know if it rains", "let us know",
    "tell me a joke", "tell me about the moon", "tell everyone a joke", "tell everyone a story",
    "tell everybody another joke", "let everyone know things", "tell the kitchen dinner is ready",
    "make an announcement sound better", "what makes an announcement good",
])
def test_no_other_words_are_taken(said: str) -> None:
    """Not intercom's fast paths: a reminder's "let me know", a joke for
    everyone, a generic object, and "tell <room>" (the tool model's, which
    names the room; Friend Houses' when it is a friend)."""
    from domovoi.handlers.intercom import IntercomHandler

    plain = _plain(said)
    hits = [fp for fp in IntercomHandler().fast_paths if fp.pattern.match(plain)]
    assert hits == [], said


def test_everyone_at_home_is_the_house() -> None:
    from domovoi.clients import mpd as mpd_module

    mpd_module._room_ports = {"kitchen": (6600, 8001), "garage": (6601, 8002)}
    try:
        for phrase in ("everyone at home", "the whole house", "everybody at home"):
            assert set(_resolve_target_rooms(phrase) or []) == {"kitchen", "garage"}, phrase
    finally:
        mpd_module._room_ports = {}
