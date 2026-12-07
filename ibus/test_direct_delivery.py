"""Direct delivery for clients without surrounding text: decide, deliver, never revise.

Rich web editors (the Gmail compose box is the reference case) re-render the DOM
during IME composition and turn every preedit state into permanent text,
including the grey ghost suffix.  Chrome and Electron reach IBus through GTK
im-ibus without SURROUNDING_TEXT, so nothing already delivered can be verified
there, and a forwarded BackSpace is queued while ``commit_text`` is applied at
once ("delete N, then insert" can run out of order).

For such clients the adapter never shows a preedit and never revises: while
the core's dual buffer is in its hypothesis phase nothing is delivered; once
the language locks the word is committed in its final script and later keys
only append.  The only deletion is one character for the operator's own
consumed BackSpace; any other revision is refused and the core's word ends.
Keys the client handles itself first receive the undelivered word, then the
word ends, so nothing typed later can revise text at a caret the engine cannot
see. A mouse click (Chrome sends Reset) or a window switch (focus-out) carries
no keystroke and discards an undelivered word. An opt-in pause can deliver early
and keep the word open. An actual editing chord delivers and ends the word;
a bare modifier tap never delivers. The pause is off by default.

The editor model applies the engine's output in order: commits insert at the
caret, forwarded BackSpace deletes before it, keys the engine does not consume
are handled by the client.  Safety: fake IBus + scripted fake core (see
``test_space_accept``); the live engine, bus and native module are never
reachable.
"""

from __future__ import annotations

import pytest

from .test_space_accept import FakeCore, build_engine, ske

CHROME_CAPS = 0x09   # PREEDIT_TEXT | FOCUS — Chrome/Electron via GTK im-ibus
NATIVE_CAPS = 0x29   # + SURROUNDING_TEXT — Konsole/Qt, ordinary GTK widgets
BACKSPACE = 0xFF08
RELEASE = 1 << 30
CONTROL = 1 << 2
SUPER = 1 << 26

KEYCODE = {"n": 49, "a": 30, "b": 48, "y": 21, "l": 38, "g": 34, "r": 19,
           "s": 31, "k": 37, "i": 23, "c": 46, "p": 25, "o": 24, "z": 44,
           "d": 32, "m": 50, "v": 47,
           "space": 57, "BackSpace": 14, "Tab": 15, "Escape": 1, "NumLock": 69,
           "Control_L": 29, "Alt_L": 56, "Super_L": 125, "Shift_L": 42,
           "ISO_Level3_Shift": 100, "Control_R": 97, "Alt_R": 100, "Super_R": 126,
           "Meta_L": 56, "Hyper_L": 125}
KEYVAL = {"space": 0x20, "BackSpace": BACKSPACE, "Tab": 0xFF09, "Escape": 0xFF1B,
          "NumLock": 0xFF7F, "Control_L": 0xFFE3, "Alt_L": 0xFFE9, "Super_L": 0xFFEB,
          "Shift_L": 0xFFE1, "ISO_Level3_Shift": 0xFE03, "Control_R": 0xFFE4,
          "Alt_R": 0xFFEA, "Super_R": 0xFFEC, "Meta_L": 0xFFE7, "Hyper_L": 0xFFED}

UNLOCKED = (True, False, True)   # (dual_buffer_present, locked, hypothesis_phase)
LOCKED = (True, True, False)
NO_WORD = (False, False, False)


class Core(FakeCore):
    """Scripted core; each press also scripts the lock state it reports."""

    def __init__(self, scripts, states=None, flush=None, cancel=None):
        super().__init__(scripts)
        self._states = list(states or [])
        self._state = NO_WORD
        self._flush = flush if flush is not None else []
        self._cancel = cancel if cancel is not None else []
        self.events = []
        self.keycodes = []
        self.external_rewrite = None

    def process_keycode(self, evdev, state):
        self.keycodes.append((evdev, state))
        return super().process_keycode(evdev, state)

    def handle_key(self, keyval, state):  # keyval path used by the fake harness
        self.keycodes.append((keyval, state))
        return super().handle_key(keyval, state)

    def _next(self):
        if self._states:
            self._state = self._states.pop(0)
        return super()._next()

    def debug_state(self):
        return self._state

    def focus_gained(self):
        self.events.append("focus_gained")

    def focus_lost(self):
        self.events.append("focus_lost")
        return list(self._flush)

    def reset(self):
        self.events.append("reset")
        return list(self._cancel)

    def set_surrounding_text(self, _text, _cursor):
        return None

    def save_personal(self):
        return None

    def set_external_rewrite_supported(self, supported):
        self.external_rewrite = supported

    def set_completion_display_supported(self, supported):
        self.completion_display = supported

    def set_composing_rewrite_supported(self, supported):
        self.composing_rewrite = supported


def build(steps=(), caps=CHROME_CAPS, core_cls=None, **core_kw):
    scripts, states = [], []
    for _key, actions, state in steps:
        scripts += [actions, [("forward", "")]]      # press, then its release
        states += [state, state]
    eng, _rec = build_engine(scripts)
    eng._core = (core_cls or Core)(scripts, states=states, **core_kw)
    eng._last_save = 0.0
    log = []
    eng.commit_text = lambda t: log.append(("commit", t.s))
    eng.update_preedit_text = lambda t, _c, visible: log.append(("preedit", t.s, visible))
    eng.forward_key_event = lambda kv, kc, st: log.append(("fwd", kv, kc, st))
    eng.delete_surrounding_text = lambda off, n: log.append(("delete_surrounding", off, n))
    eng.do_set_capabilities(caps)
    eng._core.events.clear()  # only what the test itself causes is asserted
    return eng, log


def press(eng, log, name, state=0):
    """Press + release one key; a key the engine does not consume is handled by
    the client itself."""
    keyval = KEYVAL[name] if name in KEYVAL else ord(name)
    keycode = KEYCODE[name]
    consumed = eng.do_process_key_event(keyval, keycode, state)
    if not consumed:
        log.append(("client", name, state))
    eng.do_process_key_event(keyval, keycode, state | RELEASE)
    return consumed


def editor(log, initial=""):
    """Editor with a caret.  ('client', name, state) is a key the client handled;
    ('move', pos) is a caret move the engine never hears about."""
    text, pos = list(initial), len(initial)
    for event in log:
        kind = event[0]
        if kind == "commit":
            for ch in event[1]:
                text.insert(pos, ch)
                pos += 1
        elif kind == "fwd" and event[1] == BACKSPACE and not event[3] & RELEASE:
            if pos:
                pos -= 1
                del text[pos]
        elif kind == "client":
            name, state = event[1], event[2]
            if name == "BackSpace" and state & CONTROL:  # delete the previous word
                while pos and text[pos - 1] != " ":
                    pos -= 1
                    del text[pos]
            elif name == "BackSpace" and pos:
                pos -= 1
                del text[pos]
            elif name == "space":
                text.insert(pos, " ")
                pos += 1
            elif len(name) == 1 and not state & CONTROL:  # a letter typed natively
                text.insert(pos, name)
                pos += 1
        elif kind == "move":
            pos = event[1]
    return "".join(text)


def backspaces(log):
    return [e for e in log if e[0] == "fwd" and e[1] == BACKSPACE and not e[3] & RELEASE]


def commits(log):
    return [e[1] for e in log if e[0] == "commit"]


def visible_preedits(log):
    return [e for e in log if e[0] == "preedit" and e[1]]


# Synthetic replay of a short Bulgarian phrase typed phonetically while the
# keyboard layout is US ("po byrzina "): the core's actions and lock state
# per press, with the Latin hypothesis "by" before the language locks.
PHRASE = [
    ("p", [("composing", "п\x00о")], UNLOCKED),
    ("o", [("composing", "по\x00")], UNLOCKED),
    ("space", [("hide", ""), ("commit", "по"), ("forward", "")], NO_WORD),
    ("b", [("composing", "б\x00")], UNLOCKED),
    ("y", [("composing", "by\x00")], UNLOCKED),
    ("r", [("composing", "бър\x00")], LOCKED),
    ("z", [("composing", "бърз\x00")], LOCKED),
    ("i", [("composing", "бързи\x00на")], LOCKED),
    ("n", [("composing", "бързин\x00а")], LOCKED),
    ("a", [("composing", "бързина\x00")], LOCKED),
    ("space", [("hide", ""), ("commit", "бързина"), ("forward", "")], NO_WORD),
]


def run(steps, **kw):
    eng, log = build(steps, **kw)
    for key, _actions, _state in steps:
        press(eng, log, key)
    return eng, log


# --- the reported bug ---------------------------------------------------------

def test_phrase_is_typed_exactly_without_preedit_or_deletion():
    _eng, log = run(PHRASE)
    assert editor(log) == "по бързина "
    assert visible_preedits(log) == [], "direct delivery must never use the preedit"
    assert backspaces(log) == [], "hypothesis-phase flips must never need a deletion"


def test_the_ghost_suffix_is_never_typed():
    _eng, log = run(PHRASE)
    assert editor(log).count("на") == 1


def test_nothing_is_delivered_before_the_language_locks():
    _eng, log = run(PHRASE[3:5])  # "б", "by" — still a hypothesis
    assert editor(log) == ""
    _eng, log = run(PHRASE[3:6])  # locks at "бър"
    assert editor(log) == "бър"
    assert backspaces(log) == []


def test_locked_word_only_appends():
    _eng, log = run(PHRASE[3:9])
    assert commits(log) == ["бър", "з", "и", "н"]


# --- delivered text is never revised -------------------------------------------

def test_a_revision_after_delivery_is_refused_and_the_word_ends():
    steps = [
        ("b", [("composing", "бъ\x00")], LOCKED),
        ("y", [("composing", "by\x00")], LOCKED),
    ]
    eng, log = build(steps)
    eng._caps = 0x29  # even a client claiming SURROUNDING_TEXT gets no rewrite here
    press(eng, log, "b")
    assert press(eng, log, "y") is False, "the refused key goes to the client"
    assert editor(log) == "бъy", "delivered text stays; the letter is typed, not lost"
    assert backspaces(log) == []
    assert not [e for e in log if e[0] == "delete_surrounding"]
    assert "reset" in eng._core.events, "the core's word must end"


def test_backspace_in_the_hypothesis_phase_outputs_nothing():
    steps = [
        ("b", [("composing", "б\x00")], UNLOCKED),
        ("y", [("composing", "бъ\x00")], UNLOCKED),
        ("BackSpace", [("composing", "б\x00")], UNLOCKED),
        ("BackSpace", [("hide", "")], NO_WORD),
    ]
    _eng, log = run(steps)
    assert commits(log) == [] and backspaces(log) == []


def test_operator_backspace_after_delivery_deletes_one_character_each():
    steps = PHRASE[3:7] + [
        ("BackSpace", [("composing", "бър\x00")], LOCKED),
        ("BackSpace", [("composing", "бъ\x00")], LOCKED),
        ("BackSpace", [("composing", "б\x00")], LOCKED),
        ("BackSpace", [("hide", "")], NO_WORD),
    ]
    _eng, log = run(steps)
    assert editor(log) == ""
    assert len(backspaces(log)) == 4
    presses = [e for e in log if e[0] == "fwd" and not e[3] & RELEASE]
    releases = [e for e in log if e[0] == "fwd" and e[3] & RELEASE]
    assert len(presses) == len(releases), "each forwarded BackSpace needs its release"


def test_a_multi_character_deletion_is_refused_even_on_backspace():
    steps = PHRASE[3:7] + [("BackSpace", [("composing", "б\x00")], LOCKED)]
    eng, log = run(steps)
    assert editor(log) == "бър", "one BackSpace deletes exactly one character"
    assert backspaces(log) == [], "the deletion is the client's own"
    assert "reset" in eng._core.events


# --- keys the client handles ------------------------------------------------------

def test_a_forwarded_key_first_receives_the_word_and_then_the_word_ends():
    steps = PHRASE[3:5] + [("c", [("forward", "")], UNLOCKED)]  # e.g. Ctrl+C
    eng, log = build(steps)
    press(eng, log, "b")
    press(eng, log, "y")
    assert editor(log) == ""
    press(eng, log, "c", state=CONTROL)
    commit_at = [i for i, e in enumerate(log) if e[0] == "commit"]
    key_at = [i for i, e in enumerate(log) if e[:2] == ("client", "c")]
    assert commit_at and key_at and commit_at[-1] < key_at[0]
    assert commits(log) == ["by"]
    assert "reset" in eng._core.events, "the word ends before the client acts"


def test_ctrl_backspace_then_a_flip_never_deletes_text_before_the_word():
    # Audit repro: the core keeps its word across a Ctrl chord and later flips.
    steps = [
        ("b", [("composing", "б\x00")], UNLOCKED),
        ("y", [("composing", "by\x00")], UNLOCKED),
        ("BackSpace", [("forward", "")], UNLOCKED),
        ("n", [("composing", "бън\x00")], LOCKED),
    ]
    eng, log = build(steps)
    # The actual chord press is handled entirely by the adapter. Its release
    # still reaches the scripted core, so omit only the bypassed press slot.
    del eng._core._scripts[4]
    del eng._core._states[4]
    press(eng, log, "b")
    press(eng, log, "y")
    press(eng, log, "BackSpace", state=CONTROL)  # client deletes the word "by"
    press(eng, log, "n")
    assert editor(log, initial="по ") == "по бън"
    assert backspaces(log) == []


def test_a_click_reset_discards_the_hypothesis_instead_of_moving_it():
    # Chrome sends Reset on a mouse press; an undelivered hypothesis is then
    # dropped like a cleared preedit, never typed at the new caret.
    steps = [
        ("b", [("composing", "б\x00")], UNLOCKED),
        ("y", [("composing", "by\x00")], UNLOCKED),
        ("l", [("composing", "л\x00")], UNLOCKED),
    ]
    eng, log = build(steps, cancel=[("hide", "")])
    press(eng, log, "b")
    press(eng, log, "y")
    log.append(("move", 0))
    eng.do_reset()
    press(eng, log, "l")
    assert editor(log, initial="hello ") == "hello "


def test_releases_do_not_flush_the_hypothesis():
    _eng, log = run(PHRASE[3:5])
    assert commits(log) == []


def test_inert_keys_do_not_flush_or_end_the_word():
    steps = PHRASE[3:5] + [("NumLock", [("forward", "")], UNLOCKED)]
    eng, log = build(steps)
    for key, _a, _s in steps:
        press(eng, log, key)
    assert commits(log) == []
    assert "reset" not in eng._core.events


@pytest.mark.parametrize("keycode,raw_api", [(0, True), (69, False), (105, True)])
def test_navigation_delivers_before_forwarding_on_the_actual_key_route(
    monkeypatch, keycode, raw_api,
):
    steps = PHRASE[3:5] + [("KP_Left", [("forward", "")], UNLOCKED)]
    eng, log = build(steps)
    monkeypatch.setattr(ske, "_HAS_CORE", True)
    press(eng, log, "b")
    press(eng, log, "y")
    if not raw_api:
        eng._core.process_keycode = None

    assert eng.do_process_key_event(0xFF96, keycode, 0) is False
    log.append(("client", "KP_Left", 0))

    assert commits(log) == ["by"]
    assert log.index(("commit", "by")) < log.index(("client", "KP_Left", 0))
    assert eng._direct_pending == ""
    assert "reset" in eng._core.events


@pytest.mark.parametrize("keyval", [0, 0xFFE1, 0xFFE3, 0xFFEB, 0xFE03,
                                    0xFF7F, 0xFF14, 0xFF20, 0xFF67])
@pytest.mark.parametrize("keycode,raw_api", [(0, True), (105, False)])
def test_fallback_modifiers_locks_and_empty_events_keep_pending_word(
    monkeypatch, keyval, keycode, raw_api,
):
    steps = PHRASE[3:5] + [("inert", [("forward", "")], UNLOCKED)]
    eng, log = build(steps)
    monkeypatch.setattr(ske, "_HAS_CORE", True)
    press(eng, log, "b")
    press(eng, log, "y")
    if not raw_api:
        eng._core.process_keycode = None

    assert eng.do_process_key_event(keyval, keycode, 0) is False

    assert commits(log) == []
    assert eng._direct_pending == "by"
    assert "reset" not in eng._core.events


def test_tab_types_the_word_but_never_an_undisplayed_ghost():
    steps = [("b", [("composing", "б\x00ързина")], UNLOCKED)]
    eng, log = build(steps, cancel=[("hide", "")])
    press(eng, log, "b")
    assert press(eng, log, "Tab") is False, "Tab belongs to the client"
    assert editor(log) == "б"
    assert "reset" in eng._core.events


def test_super_escape_bypasses_the_adapter_before_dispatch_to_the_core():
    eng, _log = build()
    assert eng.do_process_key_event(KEYVAL["Escape"], KEYCODE["Escape"], SUPER)
    assert eng._literal_english
    assert not eng.do_process_key_event(ord("a"), 30, 0)
    assert eng._core.keycodes == []


# --- sensitive fields ---------------------------------------------------------------

def test_sensitivity_switch_forgets_the_word_without_deleting_it():
    steps = PHRASE[3:7] + [("n", [("composing", "н\x00")], UNLOCKED),
                           ("space", [("commit", "н"), ("forward", "")], NO_WORD)]
    eng, log = build(steps, cancel=[("hide", "")])
    for key, _a, _s in steps[:4]:
        press(eng, log, key)
    assert editor(log) == "бърз"
    eng._switch_sensitivity(True)
    eng._switch_sensitivity(False)
    assert eng._direct_word == "" and eng._direct_pending == ""
    press(eng, log, "n")
    press(eng, log, "space")
    assert editor(log) == "бързн "
    assert backspaces(log) == []


def test_tab_in_a_sensitive_field_never_replays_the_discarded_word():
    eng, log = build(PHRASE[3:5], cancel=[("hide", "")])
    press(eng, log, "b")
    press(eng, log, "y")
    eng._switch_sensitivity(True)
    eng.do_process_key_event(KEYVAL["Tab"], KEYCODE["Tab"], 0)
    assert commits(log) == []


# --- focus and cancel paths -------------------------------------------------------------

def test_focus_out_keeps_delivered_text_and_flushes_nothing():
    eng, log = build(PHRASE[3:8], flush=[("commit", "бързи"), ("hide", "")])
    for key, _a, _s in PHRASE[3:8]:
        press(eng, log, key)
    eng.do_focus_out()
    assert editor(log) == "бързи"
    assert "focus_lost" not in eng._core.events, "no flush may race into the next window"
    assert "reset" in eng._core.events


def test_focus_out_drops_an_undelivered_hypothesis():
    # By the time focus-out runs, ibus-daemon has already moved its focus: a
    # flushed hypothesis could land in the next window.  It is dropped instead,
    # like a cleared preedit.
    eng, log = build(PHRASE[3:5], flush=[("commit", "by"), ("hide", "")])
    for key, _a, _s in PHRASE[3:5]:
        press(eng, log, key)
    eng.do_focus_out()
    assert commits(log) == []


# --- refused revisions never swallow the operator's key ----------------------------

def test_a_refused_backspace_is_handled_by_the_client():
    # Re-audit probe A: after "бър" was delivered the core unlocks on BackSpace
    # and re-scores to the Latin "by"; the revision is refused, so the client
    # deletes one character natively instead of the key doing nothing.
    steps = PHRASE[3:6] + [("BackSpace", [("composing", "by\x00")], UNLOCKED)]
    eng, log = build(steps)
    for key, _a, _s in steps[:-1]:
        press(eng, log, key)
    assert press(eng, log, "BackSpace") is False
    assert editor(log) == "бъ"
    assert backspaces(log) == [], "the deletion is the client's own"
    assert "reset" in eng._core.events


def test_a_refused_letter_is_typed_by_the_client_not_lost():
    # Re-audit probe B: BackSpace to "бъ", then the next letter flips to "byr".
    steps = PHRASE[3:6] + [
        ("BackSpace", [("composing", "бъ\x00")], UNLOCKED),
        ("r", [("composing", "byr\x00")], UNLOCKED),
    ]
    eng, log = build(steps)
    for key, _a, _s in steps[:-1]:
        press(eng, log, key)
    assert press(eng, log, "r") is False
    assert editor(log) == "бъr", "the letter must not be lost"


def test_one_operator_backspace_never_deletes_two_characters():
    steps = PHRASE[3:6] + [
        ("BackSpace", [("composing", "бъ\x00"), ("composing", "б\x00")], LOCKED),
    ]
    eng, log = build(steps)
    for key, _a, _s in steps:
        press(eng, log, key)
    assert editor(log) == "бъ"
    assert len(backspaces(log)) == 1


def test_no_action_runs_after_a_refusal_in_the_same_batch():
    steps = [
        ("b", [("composing", "бъ\x00")], LOCKED),
        ("y", [("composing", "by\x00"), ("commit", "by")], LOCKED),
    ]
    _eng, log = run(steps)
    assert commits(log) == ["бъ"], "a refused word must never be delivered again"


# --- delivery-mode transitions -----------------------------------------------------------

def test_switching_to_direct_transfers_only_the_typed_prefix():
    steps = [("b", [("composing", "б\x00ързина")], UNLOCKED)]
    eng, log = build(steps, caps=NATIVE_CAPS)
    press(eng, log, "b")
    assert visible_preedits(log), "preedit mode showed the composing word"
    eng.do_set_capabilities(CHROME_CAPS)
    assert eng._direct_delivery is True
    last_preedit = [e for e in log if e[0] == "preedit"][-1]
    assert last_preedit == ("preedit", "", False), "the preedit (and its ghost) is taken down"
    assert eng._direct_pending == "б" and not getattr(eng, "_direct_word", "")
    assert commits(log) == []
    assert press(eng, log, "Escape", SUPER)
    assert commits(log) == ["b"]


def test_switching_back_to_preedit_ends_a_delivered_word():
    eng, log = build(PHRASE[3:6])
    for key, _a, _s in PHRASE[3:6]:
        press(eng, log, key)
    assert editor(log) == "бър"
    eng._core.events.clear()
    eng.do_set_capabilities(NATIVE_CAPS)
    assert eng._direct_delivery is False
    assert "reset" in eng._core.events
    assert eng._direct_word == "" and eng._direct_pending == ""


def test_reset_keeps_delivered_text_and_starts_a_new_word():
    steps = PHRASE[3:8] + [("n", [("composing", "н\x00")], UNLOCKED),
                           ("space", [("commit", "н"), ("forward", "")], NO_WORD)]
    eng, log = build(steps, cancel=[("hide", "")])
    for key, _a, _s in steps[:5]:
        press(eng, log, key)
    eng.do_reset()
    press(eng, log, "n")
    press(eng, log, "space")
    assert editor(log) == "бързин "


# --- mode selection ---------------------------------------------------------------------

@pytest.mark.parametrize(
    ("caps", "mode", "direct"),
    [
        (CHROME_CAPS, "auto", True),
        (0x01, "auto", True),
        (NATIVE_CAPS, "auto", False),
        (0x2D, "auto", False),
        (CHROME_CAPS, "off", False),
        (NATIVE_CAPS, "direct", True),
    ],
)
def test_delivery_mode_follows_capabilities_and_config(caps, mode, direct):
    eng, _log = build(caps=NATIVE_CAPS)
    eng._delivery_mode = mode
    eng.do_set_capabilities(caps)
    assert eng._direct_delivery is direct
    expected_rewrite = bool(caps & 0x20) and not direct
    assert eng._core.external_rewrite is expected_rewrite


def test_unknown_capabilities_keep_the_preedit():
    eng, _rec = build_engine([])
    assert getattr(eng, "_direct_delivery", False) is False
    eng._update_delivery_mode()
    assert eng._direct_delivery is False


def test_language_choice_is_unavailable_in_direct_delivery():
    class ChoiceCore(Core):
        def set_language_choice_supported(self, supported):
            self.choice = supported

        def language_choice_offer(self):
            return None

        def dismiss_language_choice(self, _revision):
            return True

        def accept_language_choice(self, *_args):
            return []

    for caps, expected in ((NATIVE_CAPS, True), (CHROME_CAPS, False)):
        eng, _log = build(caps=caps)
        eng._core = ChoiceCore([])
        eng._language_choice_route_available = True
        eng._caps = caps
        assert bool(eng._update_language_choice_support()) is expected


def test_other_clients_keep_the_composing_preedit():
    _eng, log = run(PHRASE, caps=NATIVE_CAPS)
    assert visible_preedits(log), "native clients keep today's composing preedit"
    assert commits(log) == ["по", "бързина"]


# --- optional early delivery and actual shortcut boundaries ----------------------------
#
# A word in its hypothesis phase exists only inside the engine.  A mouse click
# (Reset) or a window switch (focus-out) carries no keystroke and discards it.
# An explicitly enabled pause uses handoff_preedit_for_delivery to retain its
# script for later letters. An actual editing chord uses that same handoff but
# retires the token before forwarding. A pure modifier does not deliver text:
# its eventual chord may never reach the engine (e.g. compositor Alt+Tab).

DO = [  # a two-letter word: the dual buffer never locks before four letters
    ("d", [("composing", "д\x00")], UNLOCKED),
    ("o", [("composing", "до\x00")], UNLOCKED),
]
# What the real core returns once it took a word over: each later letter is
# committed on its own, BackSpace and the boundary go to the client, and nothing
# delivered is typed again (pinned in the core's own tests).
HANDOFF_DO = [("hide", ""), ("commit", "до")]
AFTER_DO = [
    ("m", [("commit", "м"), ("hide", "")], NO_WORD),
    ("space", [("hide", ""), ("forward", "")], NO_WORD),
]


class Timers:
    """Deterministic stand-in for GLib.timeout_add / GLib.source_remove."""

    def __init__(self):
        self.live = {}
        self.removed = []
        self._next = 1

    def add(self, ms, callback):
        source = self._next
        self._next += 1
        self.live[source] = (ms, callback)
        return source

    def remove(self, source):
        assert source in self.live, "only a live source may be removed"
        self.removed.append(source)
        del self.live[source]

    def fire(self, ms):
        """The one live timer of *ms* milliseconds runs once."""
        matches = [source for source, (each, _cb) in self.live.items() if each == ms]
        assert len(matches) == 1, self.live
        _ms, callback = self.live.pop(matches[0])
        assert callback() is False, "a one-shot source"

    def elapse(self):
        """The pause passes: the single live timer runs once."""
        assert len(self.live) == 1, self.live
        _source, (_ms, callback) = self.live.popitem()
        assert callback() is False, "a one-shot source"


class Trace:
    enabled = True
    level = 1

    def __init__(self):
        self.events = []

    def begin_keystroke(self):
        return 0

    def emit(self, event, **fields):
        self.events.append((event, fields))

    def flush(self):
        return None

    def named(self, name):
        return [fields for event, fields in self.events if event == name]


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class HandoffCore(Core):
    """A core with the early-delivery handoff and a readable current word."""

    def __init__(self, scripts, handoff=None, **kw):
        super().__init__(scripts, **kw)
        self._handoff = list(handoff or [("hide", "")])
        self.word = ""

    def handoff_preedit_for_delivery(self):
        self.events.append("handoff")
        return list(self._handoff)

    def current_word(self):
        return self.word


def build_timed(steps=(), idle_ms=800, **kw):
    eng, log = build(steps, core_cls=HandoffCore, **kw)
    timers = Timers()
    eng._direct_idle_schedule = timers.add
    eng._direct_idle_unschedule = timers.remove
    eng._direct_idle_ms = idle_ms
    eng._direct_clock = Clock()
    eng._trace = Trace()
    return eng, log, timers


def test_transferred_prefix_obeys_idle_timeout_without_another_key():
    eng, log, timers = build_timed(
        [("d", [("composing", "d\x00o")], UNLOCKED)],
        caps=NATIVE_CAPS, handoff=[("hide", ""), ("commit", "d")],
    )
    press(eng, log, "d")
    assert not timers.live
    eng.do_set_capabilities(CHROME_CAPS)
    timers.elapse()
    assert commits(log) == ["d"]


def test_a_pause_types_the_undecided_word_and_keeps_it_open():
    eng, log, timers = build_timed([*DO, *AFTER_DO], handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    assert commits(log) == []
    assert [ms for ms, _cb in timers.live.values()] == [800]
    timers.elapse()
    assert eng._core.events == ["handoff"], "the core takes the word over; nothing resets it"
    assert commits(log) == ["до"]
    press(eng, log, "m")
    assert commits(log) == ["до", "м"], "later keys append at once"
    press(eng, log, "space")
    assert editor(log) == "дом "
    assert backspaces(log) == []
    assert eng._trace.named("direct_early") == [{"seq": 0, "trigger": "pause"}]


def test_a_pause_never_types_the_undisplayed_ghost():
    # Defence in depth: even a core that handed the ghost over gets it cut.
    steps = [("d", [("composing", "д\x00ом")], UNLOCKED)]
    eng, log, timers = build_timed(steps, handoff=[("hide", ""), ("commit", "дом")])
    press(eng, log, "d")
    timers.elapse()
    assert commits(log) == ["д"]


def test_after_a_pause_the_word_continues_in_its_fixed_script():
    # The core fixed the script at the pause: a later contrary hypothesis can no
    # longer flip the word, so there is no refusal and no mixed-script word.
    steps = [
        ("m", [("composing", "m\x00")], UNLOCKED),
        ("i", [("composing", "mi\x00")], UNLOCKED),
        ("r", [("commit", "r"), ("hide", "")], NO_WORD),
        ("space", [("hide", ""), ("forward", "")], NO_WORD),
    ]
    eng, log, timers = build_timed(steps, handoff=[("hide", ""), ("commit", "mi")])
    press(eng, log, "m")
    press(eng, log, "i")
    timers.elapse()
    press(eng, log, "r")
    press(eng, log, "space")
    assert editor(log) == "mir "
    assert backspaces(log) == []
    assert eng._trace.named("direct_revision") == []


def test_a_refused_revision_is_traced_without_content():
    steps = [
        ("b", [("composing", "бъ\x00")], LOCKED),
        ("y", [("composing", "by\x00")], LOCKED),
    ]
    eng, log, _timers = build_timed(steps)
    press(eng, log, "b")
    press(eng, log, "y")
    assert eng._trace.named("direct_revision") == [{"seq": 0, "refused": True}]


def test_a_key_release_restarts_the_pause_and_a_phantom_event_does_not():
    eng, log, timers = build_timed(DO)
    eng.do_process_key_event(ord("d"), KEYCODE["d"], 0)
    after_press = set(timers.live)
    eng.do_process_key_event(ord("d"), KEYCODE["d"], RELEASE)
    after_release = set(timers.live)
    assert len(after_release) == 1 and after_press != after_release
    eng.do_process_key_event(0, 240, 0)  # the inert zero-key callback storm
    assert set(timers.live) == after_release, "a phantom event must not postpone the word"


def test_no_pause_timer_once_the_word_is_delivered():
    eng, log, timers = build_timed([("m", [("composing", "м\x00")], LOCKED)])
    press(eng, log, "m")
    assert commits(log) == ["м"]
    assert timers.live == {}


@pytest.mark.parametrize(("idle_ms", "caps"), [(0, CHROME_CAPS), (600, NATIVE_CAPS)])
def test_no_pause_timer_when_disabled_or_with_a_preedit(idle_ms, caps):
    eng, log, timers = build_timed(DO, idle_ms=idle_ms, caps=caps)
    press(eng, log, "d")
    press(eng, log, "o")
    assert timers.live == {}


def test_every_key_event_restarts_the_pause():
    eng, log, timers = build_timed(DO)
    press(eng, log, "d")
    first = set(timers.live)
    press(eng, log, "o")
    assert len(timers.live) == 1
    assert not first & set(timers.live)
    assert first <= set(timers.removed)


@pytest.mark.parametrize(
    ("event", "cause"),
    [("do_reset", "reset"), ("do_focus_out", "focus_out"), ("do_disable", "disable")],
)
def test_a_click_or_window_switch_before_the_pause_drops_the_word_and_counts_it(event, cause):
    eng, log, timers = build_timed(DO, cancel=[("hide", "")])
    press(eng, log, "d")
    press(eng, log, "o")
    getattr(eng, event)()
    assert commits(log) == [], "never typed at a moved caret or into the next window"
    assert timers.live == {}, "the pause can no longer type it"
    assert eng._trace.named("direct_dropped") == [{"seq": 0, "cause": cause}]


def test_a_held_mode_switch_that_lands_counts_the_dropped_word():
    eng, log, timers = build_timed(DO, cancel=[("hide", "")])
    press(eng, log, "d")
    eng.do_set_capabilities(NATIVE_CAPS)
    assert eng._direct_delivery is True, "held while a word is in flight"
    timers.fire(50)
    assert eng._direct_delivery is False
    assert eng._trace.named("direct_dropped") == [{"seq": 0, "cause": "mode"}]
    assert timers.live == {}
    assert commits(log) == []


def test_a_secret_field_counts_the_dropped_word():
    eng, log, timers = build_timed(DO, cancel=[("hide", "")])
    press(eng, log, "d")
    eng._switch_sensitivity(True)
    assert eng._trace.named("direct_dropped") == [{"seq": 0, "cause": "sensitive"}]
    assert timers.live == {}
    assert commits(log) == []


# --- Chrome's new input context announcing SURROUNDING_TEXT for a moment -------------
#
# After a commit into an editor that re-renders its DOM, Chrome may create a new
# input context: capabilities 41 (SURROUNDING_TEXT) and then 9 again.  A switch
# to preedit on that flicker would end the word in flight.

def test_a_capability_flicker_keeps_the_word_in_flight():
    eng, log, timers = build_timed(LOCKED_MI)
    press(eng, log, "m")
    eng.do_set_capabilities(NATIVE_CAPS)
    eng.do_set_capabilities(CHROME_CAPS)
    assert timers.live == {}
    press(eng, log, "i")
    assert editor(log) == "ми"
    assert eng._direct_delivery is True
    assert "reset" not in eng._core.events


def test_a_held_mode_switch_lands_before_the_next_key():
    eng, log, timers = build_timed(LOCKED_MI)
    press(eng, log, "m")
    eng.do_set_capabilities(NATIVE_CAPS)
    press(eng, log, "i")
    assert eng._direct_delivery is False, "the key belongs to the new mode"
    assert "reset" in eng._core.events
    assert timers.live == {}


def test_a_switch_to_direct_is_never_held():
    steps = [("b", [("composing", "б\x00ързина")], UNLOCKED)]
    eng, log, timers = build_timed(steps, caps=NATIVE_CAPS)
    press(eng, log, "b")
    eng.do_set_capabilities(CHROME_CAPS)
    assert eng._direct_delivery is True, "a preedit must never stay up in Chrome"
    assert eng._direct_mode_switch_source is None
    assert set(timers.live) == {eng._direct_idle_source}


def test_a_switch_without_a_word_in_flight_is_immediate():
    eng, log, timers = build_timed(LOCKED_MI)
    eng.do_set_capabilities(NATIVE_CAPS)
    assert eng._direct_delivery is False
    assert timers.live == {}


def test_the_kill_switch_with_a_delivered_word_is_not_a_refused_revision():
    # Super+Escape reaches the core, which hides its state: nothing is revised
    # and the chord does not leak to the client (Escape may close a compose box).
    steps = [("m", [("composing", "м\x00")], LOCKED), ("Escape", [("hide", "")], NO_WORD)]
    eng, log, _timers = build_timed(steps)
    press(eng, log, "m")
    assert eng.do_process_key_event(KEYVAL["Escape"], KEYCODE["Escape"], SUPER) is True
    assert eng._trace.named("direct_revision") == []
    assert editor(log) == "м"


def test_a_click_after_the_pause_keeps_the_word_and_drops_nothing():
    eng, log, timers = build_timed(DO, cancel=[("hide", "")], handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    timers.elapse()
    eng.do_reset()
    assert editor(log) == "до"
    assert eng._trace.named("direct_dropped") == []


@pytest.mark.parametrize(
    "modifier",
    ["Control_L", "Control_R", "Alt_L", "Alt_R", "Super_L", "Super_R", "Meta_L", "Hyper_L"],
)
def test_a_shortcut_modifier_tap_does_not_deliver_or_split_a_word(modifier):
    steps = [
        *DO, (modifier, [("forward", "")], UNLOCKED),
        ("m", [("composing", "дом\x00")], UNLOCKED),
        ("space", [("hide", ""), ("commit", "дом"), ("forward", "")], NO_WORD),
    ]
    eng, log, _timers = build_timed(steps, idle_ms=0, handoff=HANDOFF_DO)
    for key, _a, _s in steps:
        press(eng, log, key)
    assert commits(log) == ["дом"]
    assert editor(log) == "дом "
    assert backspaces(log) == []
    assert "reset" not in eng._core.events
    assert eng._trace.named("direct_early") == []


def test_a_modifier_release_types_nothing():
    steps = [*DO, ("Control_L", [("forward", "")], UNLOCKED)]
    eng, log, _timers = build_timed(steps, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    eng.do_process_key_event(KEYVAL["Control_L"], KEYCODE["Control_L"], RELEASE)
    assert commits(log) == []
    assert "handoff" not in eng._core.events


@pytest.mark.parametrize("modifier", ["Shift_L", "ISO_Level3_Shift"])
def test_shift_and_altgr_leave_the_word_undecided(modifier):
    steps = [*DO, (modifier, [("forward", "")], UNLOCKED)]
    eng, log, _timers = build_timed(steps, handoff=HANDOFF_DO)
    for key, _a, _s in steps:
        press(eng, log, key)
    assert commits(log) == []
    assert "handoff" not in eng._core.events


def test_after_a_pause_the_next_letters_append_at_once():
    steps = [
        *DO,
        ("b", [("commit", "б"), ("hide", "")], NO_WORD),
        ("r", [("commit", "р"), ("hide", "")], NO_WORD),
        ("o", [("commit", "о"), ("hide", "")], NO_WORD),
        ("space", [("hide", ""), ("forward", "")], NO_WORD),
    ]
    eng, log, timers = build_timed(steps, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    timers.elapse()
    press(eng, log, "b")
    assert commits(log) == ["до", "б"]
    press(eng, log, "r")
    press(eng, log, "o")
    press(eng, log, "space")
    assert editor(log) == "добро "
    assert backspaces(log) == []


def test_backspace_after_a_pause_is_left_to_the_client():
    steps = [*DO, ("BackSpace", [("hide", ""), ("forward", "")], NO_WORD)]
    eng, log, timers = build_timed(steps, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    timers.elapse()
    assert press(eng, log, "BackSpace") is False
    assert editor(log) == "д"
    assert backspaces(log) == [], "the deletion is the client's own"


def test_a_core_without_the_handoff_types_nothing_early():
    # An unfixed hypothesis could flip on the next key and leave a mixed-script
    # word, so an older core keeps the word until it is decided, as before.
    eng, log = build([*DO, ("Control_L", [("forward", "")], UNLOCKED)])
    timers = Timers()
    eng._direct_idle_schedule = timers.add
    eng._direct_idle_unschedule = timers.remove
    eng._direct_idle_ms = 800
    for key in ("d", "o", "Control_L"):
        press(eng, log, key)
    assert timers.live == {}
    assert commits(log) == []


def test_a_sensitive_field_cancels_the_pause_and_a_stale_timer_types_nothing():
    eng, log, timers = build_timed(DO, cancel=[("hide", "")], handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    eng._switch_sensitivity(True)
    assert timers.live == {}
    eng._direct_pending = "до"  # even with a stale word, a secret field gets nothing
    assert eng._direct_idle_fire() is False
    assert commits(log) == []
    assert "handoff" not in eng._core.events


# --- a re-rendering editor refocusing after a commit -----------------------------------
#
# Right after a commit made for a key, Chrome may answer an editor that
# re-renders its DOM with FocusOut and an immediate FocusIn on the same field.
# Ending the word there would split it, and the rest would be decided again.

LOCKED_MI = [
    ("m", [("composing", "м\x00")], LOCKED),
    ("i", [("composing", "ми\x00")], LOCKED),
]


def test_a_refocus_right_after_a_commit_keeps_the_word():
    eng, log, timers = build_timed(LOCKED_MI)
    press(eng, log, "m")
    eng.do_focus_out()
    assert [ms for ms, _cb in timers.live.values()] == [50]
    eng.do_focus_in()
    assert timers.live == {}
    press(eng, log, "i")
    assert editor(log) == "ми"
    assert "reset" not in eng._core.events, "the word survived the refocus"


def test_a_focus_out_long_after_the_last_commit_ends_the_word():
    eng, log, timers = build_timed(LOCKED_MI)
    press(eng, log, "m")
    eng._direct_clock.now += 1.0
    eng.do_focus_out()
    assert timers.live == {}
    assert "reset" in eng._core.events


def test_a_refocus_that_never_comes_back_ends_the_word():
    eng, log, timers = build_timed(LOCKED_MI)
    press(eng, log, "m")
    eng.do_focus_out()
    timers.elapse()
    assert "reset" in eng._core.events
    assert eng._direct_word == ""
    assert editor(log) == "м"


def test_a_refocus_keeps_a_word_the_core_took_over():
    steps = [*DO, ("b", [("commit", "б"), ("hide", "")], NO_WORD)]
    eng, log, timers = build_timed(steps, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    timers.elapse()
    press(eng, log, "b")
    eng._core.word = "доб"  # the core still owns the open word
    eng.do_focus_out()
    assert [ms for ms, _cb in timers.live.values()] == [50]
    eng.do_focus_in()
    assert timers.live == {}
    assert "reset" not in eng._core.events


def test_a_refocus_right_after_a_pause_keeps_the_word():
    # Chrome may refocus a re-rendering editor right after the pause's commit.
    eng, log, timers = build_timed(DO, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    timers.elapse()
    eng._core.word = "до"
    eng.do_focus_out()
    assert [ms for ms, _cb in timers.live.values()] == [50]
    eng.do_focus_in()
    assert timers.live == {}
    assert "reset" not in eng._core.events


def test_a_modifier_then_focus_out_drops_an_undelivered_word():
    steps = [*DO, ("Control_L", [("forward", "")], NO_WORD)]
    eng, log, timers = build_timed(steps, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    press(eng, log, "Control_L")
    assert commits(log) == []
    eng.do_focus_out()
    assert timers.live == {}, "Alt+Tab must not carry the word into another window"
    assert "reset" in eng._core.events


@pytest.mark.parametrize("key", ["a", "BackSpace", "v"])
def test_an_actual_editing_chord_delivers_then_retires_before_client_key(key):
    steps = [*DO, (key, [("forward", "")], NO_WORD)]
    eng, log, timers = build_timed(steps, idle_ms=0, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    assert commits(log) == []
    assert press(eng, log, key, CONTROL) is False
    assert log.index(("commit", "до")) < log.index(("client", key, CONTROL))
    assert eng._core.events[:2] == ["handoff", "reset"]
    assert eng._direct_pending == eng._direct_word == ""
    assert timers.live == {}
    assert eng._trace.named("direct_early") == [{"seq": 0, "trigger": "shortcut"}]


@pytest.mark.parametrize("key", ["a", "BackSpace"])
def test_super_editing_chord_is_forwarded_without_core_reinterpretation(key):
    # A core without a generic Super-shortcut path would treat the letter as
    # text or Backspace as an empty-word edit. The adapter must not ask it.
    steps = [*DO, (key, [("commit", "x"), ("hide", "")], NO_WORD)]
    eng, log, _timers = build_timed(steps, idle_ms=0, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    keyval = KEYVAL[key] if key in KEYVAL else ord(key)
    assert eng.do_process_key_event(keyval, KEYCODE[key], SUPER) is False
    log.append(("client", key, SUPER))
    assert commits(log) == ["до"]
    assert log.index(("commit", "до")) < log.index(("client", key, SUPER))


def test_literal_switch_preserves_pending_typed_prefix_once():
    steps = [*DO, ("Escape", [("hide", "")], NO_WORD)]
    eng, log, _timers = build_timed(steps, idle_ms=0, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    assert press(eng, log, "Escape", SUPER) is True
    assert commits(log) == ["do"]
    assert "handoff" not in eng._core.events


@pytest.mark.parametrize("event", ["release", "phantom", "altgr"])
def test_nonchord_events_with_modifier_flags_do_not_trigger_delivery(event):
    steps = [*DO, ("a", [("forward", "")], UNLOCKED)]
    eng, log, _timers = build_timed(steps, idle_ms=0, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    if event == "release":
        eng.do_process_key_event(ord("a"), KEYCODE["a"], CONTROL | RELEASE)
    elif event == "phantom":
        eng.do_process_key_event(0, 240, SUPER)
    else:
        # AltGr can include Ctrl+Alt on some client paths; MOD5 says text input.
        eng._core._scripts[0] = [("composing", "доа\x00")]
        eng.do_process_key_event(ord("a"), KEYCODE["a"], CONTROL | (1 << 3) | (1 << 7))
    assert "handoff" not in eng._core.events
    assert commits(log) == []


def test_an_undelivered_word_is_never_held_through_focus_out():
    steps = [
        ("m", [("composing", "м\x00")], LOCKED),
        ("space", [("hide", ""), ("commit", "м"), ("forward", "")], NO_WORD),
        ("d", [("composing", "д\x00")], UNLOCKED),
    ]
    eng, log, timers = build_timed(steps)
    for key, _a, _s in steps:
        press(eng, log, key)
    eng.do_focus_out()
    assert timers.live == {}
    assert editor(log) == "м "
    assert eng._trace.named("direct_dropped") == [{"seq": 0, "cause": "focus_out"}]


def test_destroy_cancels_the_pause():
    eng, log, timers = build_timed(DO)
    press(eng, log, "d")
    eng.do_destroy()
    assert timers.live == {}


@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        (None, 0),
        ({}, 0),
        ({"mode": "auto"}, 0),
        ({"idle_ms": 350}, 350),
        ({"idle_ms": 0}, 0),
        ({"idle_ms": 1}, 200),
        ({"idle_ms": 199}, 200),
        ({"idle_ms": 200}, 200),
        ({"idle_ms": -1}, 0),
        ({"idle_ms": True}, 0),
        ({"idle_ms": "300"}, 0),
        ({"idle_ms": 99999}, 5000),
    ],
)
def test_the_pause_is_configurable(cfg, expected):
    assert ske._direct_idle_ms_from_config(cfg) == expected


def test_default_config_does_not_type_an_unfinished_word_on_a_pause():
    eng, log, timers = build_timed(DO, idle_ms=ske._direct_idle_ms_from_config({}))
    press(eng, log, "d")
    press(eng, log, "o")
    assert timers.live == {}
    assert commits(log) == []


def test_direct_delivery_disables_completion_display_and_preedit_restores_it():
    eng, _log = build()
    assert eng._core.completion_display is False
    eng.do_set_capabilities(NATIVE_CAPS)
    assert eng._core.completion_display is True
    eng.do_set_capabilities(CHROME_CAPS)
    assert eng._core.completion_display is False


def test_direct_delivery_disables_composing_rewrites_and_preedit_restores_them():
    eng, _log = build()
    assert eng._core.composing_rewrite is False
    eng.do_set_capabilities(NATIVE_CAPS)
    assert eng._core.composing_rewrite is True
    eng.do_set_capabilities(CHROME_CAPS)
    assert eng._core.composing_rewrite is False


@pytest.mark.parametrize("event", ["release", "phantom"])
def test_nonpress_events_do_not_end_a_word_during_capability_flicker(event):
    eng, log, timers = build_timed(LOCKED_MI)
    press(eng, log, "m")
    eng.do_set_capabilities(NATIVE_CAPS)
    if event == "release":
        eng.do_process_key_event(ord("m"), KEYCODE["m"], RELEASE)
    else:
        eng.do_process_key_event(0, 240, 16)
    assert eng._direct_delivery is True
    assert "reset" not in eng._core.events
    eng.do_set_capabilities(CHROME_CAPS)
    assert not any(ms == 50 for ms, _cb in timers.live.values())


@pytest.mark.parametrize("modifier", ["Control_L", "Alt_L", "Super_L"])
def test_modifier_invalidates_refocus_from_an_already_delivered_word(modifier):
    steps = [LOCKED_MI[0], (modifier, [("forward", "")], LOCKED)]
    eng, log, timers = build_timed(steps)
    press(eng, log, "m")
    assert eng._direct_commit_at is not None
    press(eng, log, modifier)
    eng.do_focus_out()
    eng.do_focus_in()
    assert timers.live == {}
    assert "reset" in eng._core.events
    assert eng._direct_word == ""


@pytest.mark.parametrize(("key", "state"), [("a", CONTROL), ("BackSpace", CONTROL), ("c", CONTROL)])
def test_editing_chord_retires_a_core_owned_word_after_handoff(key, state):
    steps = [*DO, (key, [("forward", "")], NO_WORD)]
    eng, log, timers = build_timed(steps, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    timers.elapse()
    eng._core.word = "до"
    assert eng._direct_pending == eng._direct_word == ""
    press(eng, log, key, state)
    assert "reset" in eng._core.events
    assert commits(log) == ["до"], "editing must not redeliver the handed-off token"


def test_plain_backspace_preserves_core_owned_continuation_after_handoff():
    steps = [*DO, ("BackSpace", [("hide", ""), ("forward", "")], NO_WORD)]
    eng, log, timers = build_timed(steps, handoff=HANDOFF_DO)
    press(eng, log, "d")
    press(eng, log, "o")
    timers.elapse()
    eng._core.word = "д"  # the core already removed the last character
    press(eng, log, "BackSpace")
    assert "reset" not in eng._core.events
    assert editor(log) == "д"
