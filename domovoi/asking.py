"""How the house asks a question it waits on (owner, 2026-11-29).

Piper has no rising inflection: a question comes out as flat as a
statement, so people didn't notice they were being asked ("Tell everyone a
joke? I'll say it in every room." sounded like an announcement). Every
prompt that waits for an answer is worded the same way:

1. the content first, the question last, so the last thing heard is the
   ask ("I'll say a joke in every room. Should I go ahead?");
2. the question in a clear question form: "Should I …", "Do you want …",
   "Which one …", "How long …", or a fact question ("Did I get that
   right?");
3. on a VOICE turn, an answer cue after it ("Say yes or no."). A typed turn
   (``ctx.trigger == "typed"``: the web chat, the phone's chat, away chat)
   gets the same words without the spoken cue.

:func:`ask` is the one place that adds the cue. The answers the house takes
are unchanged: "yes", "no", "the first one" still match.
domovoi/tests/test_confirm_question_wording.py enforces the wording.
"""

from __future__ import annotations

import re
from typing import Any

#: The cue after a yes/no question.
YES_NO = "Say yes or no."
#: After "How long should the timer be?".
HOW_LONG = "Say how long."
#: After "What time should it go off?" / "When should I remind you?".
A_TIME = "Say a time."

_ORDINALS = ("the first", "the second", "the third")


def typed(ctx: Any) -> bool:
    """Whether the turn was typed (no speech is played for it)."""
    return getattr(ctx, "trigger", None) == "typed"


def pick_cue(n: int) -> str:
    """The cue after a choice of ``n`` options the answer picks by its
    place ("the second one"); a single option is a yes/no."""
    if n <= 1:
        return YES_NO
    if n == 2:
        return "Say the first or the second."
    if n == 3:
        return "Say the first, the second, or the third."
    return "Say which one, like the first or the second."


def ask(ctx: Any, text: str, cue: str = YES_NO) -> str:
    """``text`` (the content, then the question) with ``cue`` after it on a
    voice turn; as it is on a typed one. ``ctx`` None counts as voice."""
    text = (text or "").strip()
    if not cue or (ctx is not None and typed(ctx)):
        return text
    return f"{text} {cue}"


# A yes/no question, as the last sentence of a reply: "Should I …?",
# "Do you want me to …?", "Did you mean X?", "Did I get that right?",
# "Is that right?", "Was that you?". A choice ("A or B") is not one.
_YES_NO_OPENER = re.compile(
    r"^(?:by the way, )?(?:should i|do you want me to|did you mean|did i|is that|was that)\b", re.I,
)
_SENTENCE = re.compile(r"[^.!?]+[.!?]")


def asks_yes_no(text: str) -> bool:
    """Whether ``text`` (a reply, with or without the spoken "Say yes or
    no.") ends in a yes/no question, for a chat's Yes and No buttons."""
    text = (text or "").strip()
    if text.endswith(YES_NO):
        text = text[: -len(YES_NO)].rstrip()
    if not text.endswith("?"):
        return False
    sentences = _SENTENCE.findall(text)
    last = sentences[-1].strip() if sentences else text
    if " or " in last.lower():
        return False
    return bool(_YES_NO_OPENER.match(last))


__all__ = ["A_TIME", "HOW_LONG", "YES_NO", "ask", "asks_yes_no", "pick_cue", "typed"]
