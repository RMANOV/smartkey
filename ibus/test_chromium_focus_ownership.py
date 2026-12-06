"""IBus focus can lag browser DOM focus. Exercise the adapter at that boundary."""

import pytest

from ibus.test_space_accept import build_lifecycle_engine, offer


@pytest.mark.parametrize("typed", ["fed", "fedora", "fedorafedora", "здравей"])
def test_blur_does_not_send_the_old_word_to_the_next_chrome_field(typed):
    engine, emitted, new_field = build_lifecycle_engine(
        [[("composing", typed + "\0")]],
        focus_actions=[("commit", typed), ("hide", "")],
    )
    engine.do_focus_in_id("/old", "gtk3-im:chrome")
    assert offer(engine, new_field, ord("f"), 33)
    assert emitted.preedits[-1] == (typed, True)
    # Chrome has closed the old DOM composition, and the destination for any
    # fresh CommitText has already changed before the IBus callback arrives.
    engine.do_focus_out_id("/old")
    assert new_field.text == ""
    assert emitted.commits == []
    assert engine._core.calls.count(("reset",)) == 1
    assert ("focus_lost",) not in engine._core.calls
    assert not engine._preedit_active


def test_display_capability_changes_with_the_focused_client():
    engine, _, _ = build_lifecycle_engine([])
    display = []
    engine._core.set_completion_display_supported = display.append
    engine._caps_known = True
    engine._caps = 41
    engine.do_focus_in_id("/browser", "gtk3-im:chrome")
    assert display[-1] is False
    engine.do_focus_in_id("/editor", "gtk3-im:gedit")
    assert display[-1] is True


def test_anonymous_client_that_withdraws_surrounding_support_stays_protected(monkeypatch):
    engine, _, _ = build_lifecycle_engine([])
    engine._caps_known = True
    engine._caps = 41
    engine._delivery_mode = "off"
    display = []
    engine._core.set_completion_display_supported = display.append
    engine._core.set_external_rewrite_supported = lambda enabled: None
    monkeypatch.setattr("ibus.konsole_focus.probe_konsole", lambda callback: None)
    engine._begin_focus(None, None)
    engine.do_set_capabilities(9)
    engine.do_set_capabilities(41)
    assert display[-2:] == [False, False]
    engine.do_focus_out()
    # A cached anonymous engine can carry 9 over from a previous application.
    # Accept KWrite's own first 41 report before it starts a composition.
    engine._caps = 9
    engine._begin_focus(None, None)
    assert display[-1] is False
    engine.do_set_capabilities(41)
    assert display[-1] is True
    engine.do_focus_in_id("/editor", "gtk3-im:gedit")
    assert display[-1] is True


def test_refused_reset_holds_input_until_stale_browser_state_can_be_cleared():
    engine, emitted, _ = build_lifecycle_engine([])
    engine.do_focus_in_id("/browser", "gtk3-im:chrome")
    def refuse_reset():
        raise RuntimeError("test refusal")

    engine._core.reset = refuse_reset
    engine.do_focus_out_id("/browser")
    assert engine._sensitive
    assert engine._declared_ordinary
    assert emitted.commits == []
