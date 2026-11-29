"""The web Chat page while the household's AI is off (owner 2026-11-28).

Typed house commands work with AI off (web/backend/api/chat.py
send_message; test_chat_ai_off.py), so the page no longer says "chat is
off" in place of the conversation. Driven here (jsx_interact_harness.js,
no DB):

* the composer is there, and every chat view (the empty page, a new
  chat, an old thread) has the notice at the top of the thread ("AI is
  off on this house, so I can only do house commands, …"), once: not
  again by the composer;
* the controls only the model can answer are not: the paperclip and its
  file picker, a draft card's Revise box, a pending lookup card's answers;
* a message only the model could answer (409 ai-off) gets the server's
  sentence as its reply, never a red error, and the empty chat made for it
  is deleted;
* the thread list and a thread's history show as with AI on;
* with AI on nothing changes (the paperclip, no notice).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).with_name("jsx_interact_harness.js")
DATA_JS = REPO_ROOT / "web" / "static" / "data.js"
FILES = ["web/static/components.jsx", "web/static/chat_markdown.js", "web/static/chat_details.js",
         "web/static/chat_documents.jsx", "web/static/chat_lookups.jsx", "web/static/chat_drafts.jsx",
         "web/static/chat.jsx"]

NOTICE = "AI is off on this house, so I can only do house commands, like timers, music and announcements."
# The server's refusal is the same sentence (chat.CHAT_AI_OFF_TEXT).
REFUSAL = NOTICE


def _setup(ai: bool) -> str:
    src = DATA_JS.read_text(encoding="utf-8")
    retry = re.search(r"^const useRetryAfterCredential = .*?^};$", src, re.M | re.S)
    caller = re.search(r"^const callerDeviceHeaders = .*?^};$", src, re.M | re.S)
    assert retry and caller
    ls = {"domovoi-ai-features": "on" if ai else "off"}
    return (f"const __LS = {json.dumps(ls)};\n"
            "localStorage = { getItem: (k) => (k in __LS ? __LS[k] : null), setItem: (k, v) => { __LS[k] = String(v); },"
            " removeItem: (k) => { delete __LS[k]; } };\n"
            "window.innerWidth = 1280;\nglobalThis.API_BASE = '';\n"
            "globalThis.withDeviceToken = (u) => u;\n"
            "globalThis.liveRelTime = () => 'now';\n"
            "window.DomovoiPluginManifest = { plugins: [] };\n"
            # The send: refused with AI off, as the server refuses a model turn.
            "globalThis.__sent = []; globalThis.apiFetchRaw = (u, o) => { globalThis.__sent.push(String(u));"
            f" return Promise.resolve({{ status: 409, ok: false, statusText: 'Conflict', body: {{}},"
            f" json: () => Promise.resolve({{ detail: {json.dumps(REFUSAL)} }}),"
            " headers: { get: (k) => (k === 'X-Domovoi-Refusal' ? 'ai-off' : null) } }); };\n"
            + retry.group(0) + "\n" + caller.group(0) + "\n")


THREAD = {"id": 11, "title": "Cover letter", "archived": False, "created_at": "2026-11-28T08:00:00Z",
          "updated_at": "2026-11-28T08:00:00Z", "message_count": 4, "last_snippet": "x"}
CARD = {"id": 5, "kind": "cover_letter", "title": "Cover letter for Acme", "template": "letter-block", "words": 20,
        "version": 1, "action": "create"}


def _msg(i, role, content, **extra):
    return {"id": i, "role": role, "content": content, "images": None, "documents": None, "doc": None,
            "model": None, "error": None, "created_at": "2026-11-28T08:00:00Z", "stats": None, **extra}


MESSAGES = [
    _msg(21, "user", "write me a cover letter"),
    _msg(22, "assistant", "Here's a first draft.", draft=CARD, stats={"model_role": "draft"}),
    _msg(23, "user", "look up the opening hours"),
    _msg(24, "assistant", "", stats={"lookup_card": {"kind": "search", "query": "opening hours",
                                                     "destination": "the internet", "state": "pending"}}),
]


def _api(ai: bool) -> dict:
    return {
        "GET /api/capabilities": {"features": {"ai": ai}},
        "GET /api/chat/threads": {"threads": [THREAD]},
        "GET /api/chat/models": {"installed": [], "default_model": "m", "vision_model": "v",
                                 "vision_installed": True},
        "GET /api/chat/threads/11/messages": {"messages": MESSAGES, "thread": THREAD, "jobs": []},
        "GET /api/chat/threads/11/drafts": {"drafts": []},
        "GET /api/chat/drafts": {"drafts": []},
        "POST /api/chat/threads": {"id": 31, "title": None, "shared": True, "can_write": True},
        "DELETE /api/chat/threads/31": {"deleted": 31},
    }


SCRIPT = r"""
const look = () => ({
  text: h.text().join(' | '),
  composer: !!h.find({ type: 'textarea' }),
  clip: h.findAll((el) => el.type === 'button' && el.props['aria-label'] === 'attach pictures or documents').length,
  picker: h.findAll((el) => el.type === 'input' && el.props.type === 'file').length,
  note: h.findAll((el) => el.props.className === 'chat-ai-off-notice-text').map((el) => el.text),
  notices: h.findAll((el) => el.props.className === 'chat-ai-off-notice').length,
  oldNote: h.findAll((el) => el.props.className === 'chat-ai-off-note').length,
  // The notice sits above the thread, not inside the composer.
  inComposer: h.findAll((el) => el.props.className === 'chat-composer')
                .some((c) => c.text.includes('AI is off on this house')),
  revise: h.findAll((el) => el.props.className === 'chat-draft-revise').length,
  lookupButtons: h.findAll({ type: 'button', text: 'Allow once' }).length,
  rail: h.findAll({ text: 'Cover letter' }).length > 0,
  md: h.findAll((el) => el.props.className === 'chat-md')
        .map((el) => (el.props.dangerouslySetInnerHTML || {}).__html || ''),
  errors: h.findAll((el) => el.props.style && el.props.style.color === 'var(--err-ink)').map((el) => el.text),
});
h.render(); for (let i = 0; i < 4; i++) { await h.settle(); h.rerender(); }
const empty = look();
// A model turn, sent from the empty page (a new chat is made for it).
await h.type({ type: 'textarea' }, 'tell me a joke');
await h.click((el) => el.type === 'button' && String(el.props.className || '').includes('chat-send'));
for (let i = 0; i < 4; i++) { await h.settle(); h.rerender(); }
const refused = look();
// An existing thread: its history as it was.
const has = (node, s) => node != null && (
  node === s
  || (Array.isArray(node) ? node.some((n) => has(n, s))
      : (typeof node === 'object' && node.props ? has(node.props.children, s) : false)));
await h.click((el) => el.type === 'div' && typeof el.props.onClick === 'function'
                      && has(el.props.children, 'Cover letter'));
for (let i = 0; i < 4; i++) { await h.settle(); h.rerender(); }
const thread = look();
return { empty, refused, thread, calls: h.calls.map((c) => `${c.method} ${c.path}`),
         sent: h.global('__sent') };
"""

SCENARIOS = {
    "off": {"files": FILES, "component": "ChatPage", "setup": _setup(False), "api": _api(False), "script": SCRIPT},
    "on": {"files": FILES, "component": "ChatPage", "setup": _setup(True), "api": _api(True), "script": SCRIPT},
}


@pytest.fixture(scope="module")
def driven(tmp_path_factory) -> dict:
    node = shutil.which("node")
    assert node, "node is required to drive web/static JSX (see jsxcheck)"
    spec = tmp_path_factory.mktemp("chat-ai-off") / "scenarios.json"
    spec.write_text(json.dumps(SCENARIOS), encoding="utf-8")
    proc = subprocess.run([node, str(HARNESS), str(REPO_ROOT), f"@{spec}"],
                          capture_output=True, text=True, encoding="utf-8", timeout=180)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    broken = {k: v["__harness_error"] for k, v in out.items() if isinstance(v, dict) and "__harness_error" in v}
    assert not broken, broken
    return out


def test_ai_off_shows_the_composer_with_the_note(driven) -> None:
    e = driven["off"]["empty"]
    assert e["composer"]
    assert "chat is off" not in e["text"]
    assert "house commands" in e["text"]


def test_every_chat_view_has_the_notice_once_at_the_top(driven) -> None:
    for state in ("empty", "refused", "thread"):
        s = driven["off"][state]
        assert s["note"] == [NOTICE], state
        assert s["notices"] == 1 and s["oldNote"] == 0 and not s["inComposer"], state


def test_ai_off_hides_the_model_only_controls(driven) -> None:
    for state in ("empty", "thread"):
        s = driven["off"][state]
        assert (s["clip"], s["picker"]) == (0, 0), state
    t = driven["off"]["thread"]
    assert t["revise"] == 0 and t["lookupButtons"] == 0


def test_a_refused_model_turn_reads_the_servers_sentence_as_the_reply(driven) -> None:
    r = driven["off"]["refused"]
    assert any(REFUSAL in html for html in r["md"]), r["md"]
    assert r["errors"] == [] and "409" not in r["text"]
    # The empty chat made for it goes again; the send went to that chat.
    assert "POST /api/chat/threads" in driven["off"]["calls"]
    assert "DELETE /api/chat/threads/31" in driven["off"]["calls"]
    assert driven["off"]["sent"] == ["/api/chat/threads/31/messages"]


def test_the_list_and_history_show_as_with_ai_on(driven) -> None:
    off, on = driven["off"]["thread"], driven["on"]["thread"]
    assert off["rail"] and on["rail"]
    # The draft card (Save and Print stay) and the lookup card's question.
    for s in (off, on):
        assert "Cover letter for Acme" in s["text"] and "May I look this up online?" in s["text"]
        assert "write me a cover letter" in s["text"]
    assert off["composer"]


def test_with_ai_on_nothing_changes(driven) -> None:
    for state in ("empty", "thread"):
        s = driven["on"][state]
        assert s["note"] == [] and s["notices"] == 0 and s["clip"] == 1 and s["picker"] == 1, state
    t = driven["on"]["thread"]
    assert t["revise"] == 1 and t["lookupButtons"] == 1
    assert "ask anything" in driven["on"]["empty"]["text"]
