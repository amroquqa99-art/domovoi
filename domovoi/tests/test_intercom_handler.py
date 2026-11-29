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
    "tell me a joke", "tell me about the moon", "let everyone know things", "tell the kitchen dinner is ready",
    "make an announcement sound better", "what makes an announcement good",
])
def test_no_other_words_are_taken(said: str) -> None:
    """Not intercom's fast paths: a reminder's "let me know", a joke for
    everyone, a generic object, and "tell <room>" in a house that knows no
    room by that name (the tool model's then)."""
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


# ─── "Tell X …" and "let X know …": a room, a person, a friend (1.5.0) ──────
#
# Who X is decides it, never a model: a friend house (Friend Houses' read-
# back, test_friend_houses_voice), a room (announced there), a person of the
# household (the room they were last heard in; not known, an offer to tell
# every room), or no one the house can reach. Typed chat reads back first
# (test_chat_actions); here, by voice, with no database.


@pytest.fixture
def named_house(monkeypatch):
    """Rooms kitchen, garage and living_room with speakers, an attic with
    none, and Sam and Ana Lopez in the household."""
    import time

    from domovoi.clients import mpd as mpd_module
    from domovoi.handlers.shared import house_names

    monkeypatch.setattr(mpd_module, "_room_ports",
                        {"kitchen": (6600, 8001), "garage": (6601, 8002), "living_room": (6602, 8003)})
    house_names.remember(
        [("kitchen", "Kitchen"), ("garage", "Garage"), ("living_room", "Living Room"), ("attic", "Attic")],
        [(1, "Sam"), (2, "Ana Lopez")],
    )
    house_names._NAMES["at"] = time.monotonic() + 1e9
    return house_names


async def _voice(said: str):
    """``said`` routed to its first fast path as a satellite would, with no
    database: (handler name, response)."""
    from domovoi.router import first_fast_path

    hit = first_fast_path(_plain(said))
    assert hit is not None, said
    handler, fp, m = hit
    ctx = Context(session_id=None, room_id="kitchen", online=True, said=said, trigger="wake_word")
    return handler.name, await fp.method(handler, m, ctx, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("said", "text", "rooms", "announced"), [
    ("Tell the kitchen dinner is ready", "Announcing in the kitchen.", ["kitchen"], "dinner is ready"),
    ("tell the garage that the car is here", "Announcing in the garage.", ["garage"], "the car is here"),
    ("Tell the living room, the movie is starting", "Announcing in the living room.", ["living_room"],
     "the movie is starting"),
    ("let the kitchen know pizza's here", "Announcing in the kitchen.", ["kitchen"], "pizza's here"),
    ("Let the garage know that I am on my way", "Announcing in the garage.", ["garage"], "I'm on my way"),
    ("tell the attic hello", "The attic has no speaker connected, so I can't announce there.", [], None),
])
async def test_a_room_by_name_is_announced_there_by_voice(named_house, said, text, rooms, announced) -> None:
    name, r = await _voice(said)
    assert name == "intercom", said
    assert (r.text, r.announce_to_rooms, r.announce_text) == (text, rooms, announced)


@pytest.mark.asyncio
async def test_a_room_with_nothing_to_say_asks_what() -> None:
    import time

    from domovoi.clients import mpd as mpd_module
    from domovoi.handlers.shared import house_names

    mpd_module._room_ports = {"kitchen": (6600, 8001)}
    try:
        house_names.remember([("kitchen", "Kitchen")], [])
        house_names._NAMES["at"] = time.monotonic() + 1e9
        _, r = await _voice("let the kitchen know")
        assert r.text == "What should I announce?" and not r.announce_text
    finally:
        mpd_module._room_ports = {}


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [
    "Tell Sam that dinner is ready", "Let Sam know dinner is ready", "tell Ana that the car is here",
    "tell Ana Lopez the car is here", "Tell Sam to come down for dinner",
])
async def test_a_person_with_no_room_known_and_no_session_is_told_how(named_house, said) -> None:
    # No session (and no turn record), so where they are isn't known and
    # nothing can be asked: the honest line, never an announcement.
    name, r = await _voice(said)
    assert name == "intercom"
    who = "Sam" if "Sam" in said else ("Ana Lopez" if "Lopez" in said else "Ana")   # as said
    assert r.text == f"I don't know which room {who} is in. To tell every room, say \u201cannounce\u201d and the message."
    assert r.announce_to_rooms == [] and r.announce_text is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("said", "text"), [
    ("tell grandma that I love her",
     "I can't send messages to grandma. I can announce it at home."),
    ("Let the Bassetts know that we're on our way",
     "I can't send messages to the Bassetts. I can announce it at home."),
    ("Tell my wife that I'll be late", "I can't send messages to my wife. I can announce it at home."),
    ("let Grandpa know", "I can't send messages to Grandpa. I can announce it at home."),
    ("tell Grandma: we're here", "I can't send messages to Grandma. I can announce it at home."),
])
async def test_anyone_else_is_a_plain_cant(named_house, said, text) -> None:
    name, r = await _voice(said)
    assert (name, r.text, r.announce_to_rooms) == ("intercom", text, [])


@pytest.mark.asyncio
async def test_with_friend_houses_on_the_cant_offers_a_friend_house(named_house, monkeypatch) -> None:
    from domovoi.config import settings

    monkeypatch.setattr(settings, "friend_houses_enabled", True, raising=False)
    _, r = await _voice("let the Bassetts know that we're on our way")
    assert r.text == ("I can't send messages to the Bassetts. I can announce it at home, "
                      "or message a friend house.")


@pytest.mark.parametrize("said", [
    # The speaker, a pronoun, nobody in particular, the house's own paths.
    "let me know when the pizza is ready", "let me know", "let us know", "let them know I'm coming",
    "let him know", "tell me a joke", "tell me that you love me", "tell him that I said hi",
    "tell them that we're late", "tell us a story", "let people know", "tell someone that it's late",
    # A joke or a story for someone, everyday "tell" objects.
    "tell Sam a joke", "tell the kitchen a story", "tell Ana a riddle", "tell the time", "tell the truth",
    "tell the difference", "tell a joke that is funny",
    # "tell <someone> X" with no "that": only a name the house knows.
    "tell grandma we're here", "tell the kids to come downstairs", "tell the basement dinner is ready",
])
def test_these_are_not_a_message_for_someone(named_house, said: str) -> None:
    from domovoi.handlers.intercom import _LET_NAME_KNOW_RE, _TELL_KNOWN, _TELL_THAT_RE

    plain = _plain(said)
    assert [rx for rx in (_TELL_KNOWN, _LET_NAME_KNOW_RE, _TELL_THAT_RE) if rx.match(plain)] == [], said


@pytest.mark.parametrize(("said", "kind", "rest"), [
    ("the kitchen dinner is ready", "room", "dinner is ready"),
    ("kitchen, dinner is ready", "room", ", dinner is ready"),
    ("the living room the movie is on", "room", "the movie is on"),
    ("ana lopez the car is here", "person", "the car is here"),
    ("ana the car is here", "person", "the car is here"),
    ("sam", "person", ""),
])
def test_split_known_takes_the_longest_name(named_house, said, kind, rest) -> None:
    t = named_house.split_known(said)
    assert t is not None and (t.kind, t.rest) == (kind, rest)


@pytest.mark.parametrize(("said", "message"), [
    ("let them know dinner's ready", "dinner's ready"),
    ("Let them know that I am on my way", "I'm on my way"),
    ("let them know: the car is here", "the car is here"),
    ("tell them dinner is ready", "dinner is ready"),
    ("tell them that we're leaving", "we're leaving"),
    ("let them know", None),
    ("let them know, please", None),
])
def test_let_them_know_is_every_room(said: str, message: str | None) -> None:
    from domovoi.handlers.intercom import IntercomHandler, _clean_message, _match_message

    plain = _plain(said)
    hits = [fp for fp in IntercomHandler().fast_paths if fp.pattern.match(plain)]
    assert [fp.method.__name__ for fp in hits][:1] == ["_from_request"], said
    m = hits[0].pattern.match(plain)
    assert m.groupdict().get("room") is None   # every room
    got = _match_message(m)
    assert (_clean_message(got, said) if got else None) == message


@pytest.mark.parametrize("said", [
    "tell them a joke", "tell them a story", "tell them about the party", "tell them to come down",
    "tell them what time it is", "tell them things", "let him know", "let her know dinner's ready",
])
def test_these_them_phrasings_are_not_every_room(said: str) -> None:
    from domovoi.handlers.intercom import _LET_THEM_KNOW_RE, _TELL_THEM_RE

    plain = _plain(said)
    assert _LET_THEM_KNOW_RE.match(plain) is None and _TELL_THEM_RE.match(plain) is None, said


# ─── "tell them / everyone / the house to X" (Core, 2026-11-28) ──────────


@pytest.mark.parametrize(("said", "plain_line", "alex_line"), [
    ("tell them to come down", "Come down.", "Alex says: come down."),
    ("Tell them to come down, please.", "Come down, please.", "Alex says: come down, please."),
    ("tell everyone to wash their hands", "Wash your hands.", "Alex says: wash your hands."),
    ("tell the house to keep it down please", "Keep it down, please.", "Alex says: keep it down, please."),
    # Said about the listeners, heard by them.
    ("tell them to put their shoes on, they're late", "Put your shoes on, you're late.",
     "Alex says: put your shoes on, you're late."),
    ("tell everyone to help themselves", "Help yourselves.", "Alex says: help yourselves."),
    ("can you tell everyone at home to come to the kitchen", "Come to the kitchen.",
     "Alex says: come to the kitchen."),
    ("tell everybody to call Sam", "Call Sam.", "Alex says: call Sam."),
    ("tell them to please hurry up", "Hurry up, please.", "Alex says: hurry up, please."),
])
def test_an_instruction_is_said_as_given(said: str, plain_line: str, alex_line: str) -> None:
    from domovoi.handlers.intercom import _instruction

    plain = _plain(said)
    hits = [fp for fp in IntercomHandler().fast_paths if fp.pattern.match(plain)]
    assert [fp.method.__name__ for fp in hits][:1] == ["_from_instruction"], said
    message = hits[0].pattern.match(plain).group("message")
    assert _instruction(message, said) == plain_line
    assert _instruction(message, said, "Alex") == alex_line


@pytest.mark.parametrize("said", [
    "tell them a joke", "tell them about the party", "tell them what time it is", "tell everyone a joke",
    "tell everyone the package is here", "let him know dinner's ready", "let her know I'm on my way",
    "tell them that we're leaving", "tell sam to come down", "tell me to relax",
])
def test_these_are_not_instructions_for_every_room(said: str) -> None:
    from domovoi.handlers.intercom import _TELL_TO_RE

    assert _TELL_TO_RE.match(_plain(said)) is None, said


def test_an_instruction_never_reaches_the_plain_tell_path() -> None:
    """_TELL_RE alone would announce "to come down"; the instruction path is first."""
    names = [fp.method.__name__ for fp in IntercomHandler().fast_paths]
    pats = [fp.pattern for fp in IntercomHandler().fast_paths]
    assert names.index("_from_instruction") < pats.index(_TELL_RE)


@pytest.mark.asyncio
async def test_an_instruction_by_voice_is_announced_at_once(monkeypatch) -> None:
    from domovoi.clients import mpd as mpd_module
    from domovoi.models import Context

    monkeypatch.setattr(mpd_module, "_room_ports", {"kitchen": (6600, 8001), "office": (6601, 8002)})
    h = IntercomHandler()
    fp = next(fp for fp in h.fast_paths if fp.method.__name__ == "_from_instruction")
    m = fp.pattern.match("tell them to come down")
    resp = await fp.method(h, m, Context(room_id="kitchen", session_id=uuid4(), said="tell them to come down"),
                           None)
    assert resp.text == "Broadcasting to the house."
    assert resp.announce_text == "Come down." and sorted(resp.announce_to_rooms) == ["kitchen", "office"]


@pytest.mark.parametrize(("said", "kind", "about"), [
    ("tell everyone a joke", "a joke", None),
    ("can you tell everyone a story", "a story", None),
    ("tell the house a fun fact", "a fun fact", None),
    ("tell everyone at home a joke about cats", "a joke", "about cats"),
    ("Tell everybody another joke, please", "another joke", None),
    ("tell the whole house a bedtime story about dragons", "a bedtime story", "about dragons"),
])
def test_a_joke_for_everyone_is_its_own_path_never_an_announcement(said, kind, about) -> None:
    from domovoi.handlers.intercom import (
        _LET_NAME_KNOW_RE, _TELL_HOUSE_TALE_RE, _TELL_KNOWN, _TELL_RE, _TELL_THAT_RE, IntercomHandler,
    )

    plain = _plain(said)
    m = _TELL_HOUSE_TALE_RE.match(plain)
    assert m and (m.group("kind"), m.group("about")) == (kind, about), said
    # Never one of the announce paths.
    assert not any(rx.match(plain) for rx in (_TELL_RE, _TELL_KNOWN, _LET_NAME_KNOW_RE, _TELL_THAT_RE)), said
    hits = [fp.method.__name__ for fp in IntercomHandler().fast_paths if fp.pattern.match(plain)]
    assert hits == ["_offer_tale"], said


@pytest.mark.parametrize("said", [
    "tell me a joke", "tell us a story", "tell everyone dinner is ready", "tell everyone the joke is on them",
    "tell everyone a joke is not funny when it is about them, no",
])
def test_not_a_joke_for_everyone(said: str) -> None:
    from domovoi.handlers.intercom import _TELL_HOUSE_TALE_RE

    assert _TELL_HOUSE_TALE_RE.match(_plain(said)) is None, said


def test_a_story_is_cut_at_a_sentence() -> None:
    from domovoi.handlers.intercom import TALE_MAX_CHARS, cap_tale

    story = " ".join(f"Sentence number {n} of the story goes here." for n in range(40))
    cut = cap_tale(story)
    assert len(cut) <= TALE_MAX_CHARS and cut.endswith("goes here.")
    assert cap_tale("A short one.") == "A short one."
    assert cap_tale("word " * 300).endswith("…")


@pytest.mark.asyncio
async def test_a_joke_for_everyone_with_ai_off_is_the_houses_ai_off_answer() -> None:
    from domovoi import ai_features
    from domovoi.handlers.intercom import _TELL_HOUSE_TALE_RE, CANT_MAKE_ONE_TEXT, IntercomHandler

    ctx = Context(session_id=uuid4(), room_id="kitchen", online=True)
    with ai_features.override(False):
        joke = await IntercomHandler()._offer_tale(_TELL_HOUSE_TALE_RE.match("tell everyone a joke"), ctx, None)
        fact = await IntercomHandler()._offer_tale(_TELL_HOUSE_TALE_RE.match("tell everyone a fun fact"), ctx, None)
    assert joke.text == ai_features.off_request_line("tell me a joke") and not joke.announce_text
    assert "can't tell jokes" in joke.text
    assert fact.text == CANT_MAKE_ONE_TEXT and not fact.expect_followup


def test_a_first_name_two_people_share_is_no_name(named_house) -> None:
    named_house.remember([], [(1, "Sam Smith"), (2, "Sam Jones")])
    assert named_house.split_known("sam dinner is ready") is None
    assert named_house.split_known("sam jones dinner is ready").key == (2, "Sam Jones")
