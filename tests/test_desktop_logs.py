"""The two log panes' decisions, tested without Qt.

Everything in here runs on a machine with no PyQt6 at all, which is the point:
`catchfree.desktop.logs` is standard-library only, and what a log pane SAYS --
which line comes first, which of three outcomes a Bridge answer is, which of
two sources an event came from -- is a decision, not a drawing. The half that
genuinely needs a QApplication (that the panes put these answers on screen,
that markup in a line stays literal characters, that selecting rows quickly
does not become a fetch per row) lives in tests/test_desktop_window.py.

The fixtures below are backend.FAKE_DEVICE_LOG's own lines wherever one will
do -- including the single line in that fixture that is not invented but was
actually answered by Talk2M -- so this file and the front ends agree about what
a real log looks like.
"""

import unittest

from catchfree.backend import FAKE_DEVICE_LOG, log_block
from catchfree.desktop import logs


def block(lines=(), **extra):
    """A Bridge.device_log() success envelope over `lines`."""
    payload = {"lines": list(lines), "code": 0, "message": "",
               "startIndex": "0", "endIndex": str(len(lines))}
    payload.update(extra)
    return {"ok": True, "result": log_block(1, payload)}


def refusal(message="Access denied.", hint="", code="AccessDenied"):
    return {"ok": False, "error": {"code": code, "message": message, "hint": hint}}


class SplitLogLineTests(unittest.TestCase):
    def test_a_talk2m_line_gives_up_its_timestamp_and_nothing_else(self):
        stamp, rest = logs.split_log_line(
            "2026-08-19T07:41:02 EWONSTATUS:DEV1:eWON Status ONLINE")
        self.assertEqual(stamp, "2026-08-19T07:41:02")
        self.assertEqual(rest, "EWONSTATUS:DEV1:eWON Status ONLINE")

    def test_the_category_and_entity_are_never_parsed_apart(self):
        # A grammar built on an unconfirmed format would silently mangle the
        # one thing worth reading -- see backend.log_block's own docstring.
        _stamp, rest = logs.split_log_line(FAKE_DEVICE_LOG[1][1])
        self.assertEqual(rest,
                         "USER_EWON_CONNECTION:DEV1:USR77:User [bob] connected to eWON")

    def test_a_line_that_does_not_match_is_returned_whole(self):
        # NEVER dropped, and never half-shown: the whole line, in one piece.
        for odd in ("no timestamp here at all",
                    "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:Test",
                    "", "   "):
            stamp, rest = logs.split_log_line(odd)
            if stamp:
                self.assertEqual("%s %s" % (stamp, rest), odd)
            else:
                self.assertEqual(rest, odd)

    def test_the_one_real_line_in_the_fixture_still_renders(self):
        # Talk2M's own answer to a write this project made, which differs from
        # every other line in the fixture in four ways (see FAKE_DEVICE_LOG).
        # It matches the timestamp and then stops, which is the point.
        stamp, rest = logs.split_log_line(FAKE_DEVICE_LOG[3][2])
        self.assertEqual(stamp, "2026-09-05T14:22:01")
        self.assertTrue(rest.startswith("GMT INFO:"))

    def test_a_newline_inside_somebodys_note_stays_in_the_message(self):
        # Real accounts have these. Without DOTALL the match would stop at the
        # newline and the second half of the note would vanish.
        _stamp, rest = logs.split_log_line(FAKE_DEVICE_LOG[1][3])
        self.assertIn("\n", rest)
        self.assertIn("No alarm on the HMI", rest)

    def test_markup_in_a_line_is_just_characters(self):
        stamp, rest = logs.split_log_line(
            "2026-08-19T07:41:02 USERLOG:DEV1:USR77:LOG><b>x</b><script>y</script>")
        self.assertEqual(stamp, "2026-08-19T07:41:02")
        self.assertTrue(rest.endswith("<b>x</b><script>y</script>"))

    def test_something_that_is_not_a_string_is_shown_rather_than_dropped(self):
        self.assertEqual(logs.split_log_line(42), ("", "42"))
        self.assertEqual(logs.split_log_line(None), ("", "None"))


class DeviceLogOutcomeTests(unittest.TestCase):
    """Three outcomes, and they are three. These calls are role-gated and
    genuinely fault for a non-admin user, so "this device has no entries" and
    "you may not read this device's log" must never come out looking alike."""

    def test_entries(self):
        outcome, lines, note = logs.device_log_state(block(FAKE_DEVICE_LOG[1]))
        self.assertEqual(outcome, logs.DEVICE_LOG_OK)
        self.assertEqual(len(lines), len(FAKE_DEVICE_LOG[1]))
        self.assertEqual(note, "")

    def test_no_entries(self):
        outcome, lines, note = logs.device_log_state(block([]))
        self.assertEqual(outcome, logs.DEVICE_LOG_EMPTY)
        self.assertEqual(lines, [])
        self.assertEqual(note, logs.DEVICE_LOG_EMPTY_TEXT)

    def test_a_refusal_carries_talk2ms_own_words_and_its_hint(self):
        outcome, lines, note = logs.device_log_state(
            refusal("Access denied.", "ask an account administrator"))
        self.assertEqual(outcome, logs.DEVICE_LOG_REFUSED)
        self.assertEqual(lines, [])
        self.assertIn("Access denied.", note)
        self.assertIn("ask an account administrator", note)

    def test_a_refusal_with_nothing_in_it_still_says_something(self):
        outcome, _lines, note = logs.device_log_state({"ok": False})
        self.assertEqual(outcome, logs.DEVICE_LOG_REFUSED)
        self.assertEqual(note, logs.DEVICE_LOG_REFUSED_TEXT)

    def test_an_exception_is_the_service_not_talk2m(self):
        # Worker.done carries whatever the submitted call raised. The two
        # refusals say different things because they send someone to two
        # different places.
        outcome, _lines, note = logs.device_log_state(RuntimeError("boom"))
        self.assertEqual(outcome, logs.DEVICE_LOG_REFUSED)
        self.assertEqual(note, logs.DEVICE_LOG_UNREACHABLE_TEXT)
        self.assertNotEqual(logs.DEVICE_LOG_UNREACHABLE_TEXT,
                            logs.DEVICE_LOG_REFUSED_TEXT)

    def test_a_partial_block_is_a_refusal_not_a_log(self):
        # eCatcher only trusts `lines` when code == 0 (backend.log_block), so a
        # partial answer must not be drawn as if it were the whole logbook.
        answer = block(FAKE_DEVICE_LOG[1], code=7, message="partial")
        outcome, lines, note = logs.device_log_state(answer)
        self.assertEqual(outcome, logs.DEVICE_LOG_REFUSED)
        self.assertEqual(lines, [])
        self.assertEqual(note, "partial")

    def test_older_entries_behind_the_block_are_said_out_loud(self):
        outcome, lines, note = logs.device_log_state(
            block(FAKE_DEVICE_LOG[1], moreData=True))
        self.assertEqual(outcome, logs.DEVICE_LOG_OK)
        self.assertTrue(lines)
        self.assertEqual(note, logs.DEVICE_LOG_MORE_TEXT)

    def test_nothing_at_all_is_a_refusal_rather_than_a_crash(self):
        for junk in (None, [], "", 0, {"ok": True}, {"ok": True, "result": None}):
            outcome, lines, _note = logs.device_log_state(junk)
            self.assertEqual(lines, [])
            self.assertIn(outcome, (logs.DEVICE_LOG_REFUSED, logs.DEVICE_LOG_EMPTY))


class NewestFirstTests(unittest.TestCase):
    def test_talk2m_hands_them_over_oldest_first_and_the_pane_turns_them_round(self):
        answer = block(FAKE_DEVICE_LOG[1])
        _outcome, lines, _note = logs.device_log_state(answer)
        self.assertEqual(lines[0], FAKE_DEVICE_LOG[1][-1])
        self.assertEqual(lines[-1], FAKE_DEVICE_LOG[1][0])

    def test_the_answer_it_was_given_is_left_alone(self):
        # The caller's block is the cached one; reversing it in place would
        # flip the log every time the pane was repainted.
        answer = block(FAKE_DEVICE_LOG[1])
        before = list(answer["result"]["lines"])
        logs.device_log_state(answer)
        logs.device_log_state(answer)
        self.assertEqual(answer["result"]["lines"], before)


class SessionLogSourceTests(unittest.TestCase):
    """Two sources, not three. session.Event has no source field at all: step
    is either "log" -- openvpn's own stdout, forwarded verbatim -- or one of
    the connect steps. A Talk2M API call is not an event, it happens INSIDE a
    step, so an "API" chip would filter a list that can never match it."""

    EVENTS = (
        {"step": "endpoint", "status": "start", "message": "Choosing a VPN endpoint",
         "detail": ""},
        {"step": "endpoint", "status": "ok", "message": "client.vpn12.talk2m.com:1194/udp",
         "detail": "udp"},
        {"step": "log", "status": "ok", "message": "OpenVPN 2.6.9 x86_64", "detail": ""},
        {"step": "log", "status": "ok", "message": "TUN/TAP device tap0 opened", "detail": ""},
        {"step": "tunnel", "status": "ok", "message": "tap0 = 10.219.12.44", "detail": ""},
    )

    def test_there_are_exactly_three_buttons_and_none_of_them_is_api(self):
        self.assertEqual([source for source, _label in logs.SOURCES],
                         [logs.SOURCE_ALL, logs.SOURCE_SESSION, logs.SOURCE_OPENVPN])
        self.assertNotIn("api", [source for source, _label in logs.SOURCES])

    def test_log_is_openvpn_and_everything_else_is_the_session(self):
        self.assertEqual(logs.source_of("log"), logs.SOURCE_OPENVPN)
        for step in ("endpoint", "tunnel", "registered", "device", "route"):
            self.assertEqual(logs.source_of(step), logs.SOURCE_SESSION)
        # A step this front end has never heard of is still the session's.
        self.assertEqual(logs.source_of("something-new"), logs.SOURCE_SESSION)

    def test_a_line_names_its_step_unless_the_step_is_a_bucket(self):
        self.assertEqual(logs.session_log_line(self.EVENTS[0]),
                         "endpoint  Choosing a VPN endpoint")
        self.assertEqual(logs.session_log_line(self.EVENTS[1]),
                         "endpoint  client.vpn12.talk2m.com:1194/udp  (udp)")
        self.assertEqual(logs.session_log_line(self.EVENTS[2]),
                         "OpenVPN 2.6.9 x86_64")

    def test_newest_first(self):
        lines = logs.session_log_lines(self.EVENTS)
        self.assertEqual(lines[0], "tunnel  tap0 = 10.219.12.44")
        self.assertEqual(len(lines), len(self.EVENTS))

    def test_each_filter_keeps_exactly_what_it_promises(self):
        every = logs.session_log_lines(self.EVENTS, logs.SOURCE_ALL)
        session = logs.session_log_lines(self.EVENTS, logs.SOURCE_SESSION)
        openvpn = logs.session_log_lines(self.EVENTS, logs.SOURCE_OPENVPN)
        self.assertEqual(len(every), 5)
        self.assertEqual(len(session), 3)
        self.assertEqual(len(openvpn), 2)
        self.assertEqual(sorted(session + openvpn), sorted(every))
        self.assertEqual(openvpn, ["TUN/TAP device tap0 opened",
                                   "OpenVPN 2.6.9 x86_64"])

    def test_the_limit_caps_what_gets_built_not_what_is_kept(self):
        # openvpn writes about ten lines a second and this is rebuilt on every
        # one of them, so formatting the whole buffer each time is the cost
        # this argument exists to avoid.
        lines = logs.session_log_lines(self.EVENTS, limit=2)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "tunnel  tap0 = 10.219.12.44")

    def test_an_empty_pane_says_which_kind_of_empty_it_is(self):
        self.assertEqual(logs.session_log_note([]), logs.SESSION_LOG_EMPTY_TEXT)
        self.assertEqual(logs.session_log_note(self.EVENTS), "")
        session_only = [event for event in self.EVENTS if event["step"] != "log"]
        self.assertEqual(logs.session_log_note(session_only, logs.SOURCE_OPENVPN),
                         logs.SESSION_LOG_FILTERED_TEXT)
        self.assertNotEqual(logs.SESSION_LOG_FILTERED_TEXT, logs.SESSION_LOG_EMPTY_TEXT)

    def test_junk_in_the_buffer_is_rendered_rather_than_raised_on(self):
        # This runs on the GUI thread, on the path that draws a pane.
        lines = logs.session_log_lines([None, "not a dict", {"step": "log"}])
        self.assertEqual(len(lines), 3)


class FaultTextTests(unittest.TestCase):
    def test_the_hint_is_never_dropped(self):
        self.assertEqual(logs.fault_text({"message": "no", "hint": "try this"}, "x"),
                         "no -- try this")

    def test_a_missing_message_falls_back_and_never_to_an_empty_line(self):
        self.assertEqual(logs.fault_text({}, "fallback"), "fallback")
        self.assertEqual(logs.fault_text(None, "fallback"), "fallback")
        self.assertEqual(logs.fault_text("not a dict", "fallback"), "fallback")


if __name__ == "__main__":
    unittest.main()
