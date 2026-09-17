"""The fleet window's decisions, tested without a toolkit.

`catchfree/desktop/fleet.py`, `catchfree/desktop/graph.py` and
`catchfree/display.py` are standard-library only, and nothing in this file
imports PyQt6 -- which is the point. The columns, the search, the four filter
chips, the sort orders, the holder wording, the security marker, the checklist,
the recent-device codec and every rule the traffic graph draws by are
decisions, and a decision that needs a display, an account or a toolkit to be
checked is a decision that stops being checked.

The Qt half -- that a QTableView and a QPainter actually show this -- is
tests/test_desktop_window.py.
"""

import datetime
import unittest

from catchfree import display
from catchfree.desktop import fleet, graph
from catchfree.session import STEPS, State

NOW = datetime.datetime(2026, 9, 8, 12, 0, 0, tzinfo=datetime.timezone.utc)


def row(**overrides):
    """One fleet row, in backend.fleet_rows()' exact shape."""
    base = {
        "id": 1,
        "name": "MACHINE-042",
        "sn": "1904-0031",
        "description": "Filling line 1",
        "lanIp": "192.168.77.1",
        "subnetMask": "255.255.255.0",
        "vpnIp": None,
        "status": "online",
        "lastSeen": "2026-09-08T11:57:00+00:00",
        "connectedUsers": [],
        "firmware": "13.2s0",
        "firmwareStatus": {"status": 1, "statusText": "Up to date",
                           "securityUpgradeAvailable": False},
    }
    base.update(overrides)
    return base


def holder(user_id=58204, name="Jan Peeters", is_me=False):
    return {"id": user_id, "name": name, "isMe": is_me}


class ColumnSetTests(unittest.TestCase):
    def test_the_eight_columns_and_their_order(self):
        self.assertEqual(fleet.COLUMNS,
                         ("Status", "Name", "Serial", "Description", "LAN",
                          "Last seen", "In use by", "Firmware"))

    def test_serial_is_present(self):
        # The number written on the box, and the only field that tells two
        # sites with the same name apart. Required, and pinned here.
        self.assertIn("Serial", fleet.COLUMNS)
        self.assertEqual(fleet.cell_text(row(), fleet.COL_SERIAL), "1904-0031")

    def test_the_indices_line_up_with_the_titles(self):
        for index, title in enumerate(fleet.COLUMNS):
            self.assertEqual(fleet.COLUMNS[index], title)
        self.assertEqual(len(fleet.COLUMNS), 8)
        self.assertEqual(fleet.COL_FIRMWARE, len(fleet.COLUMNS) - 1)

    def test_only_the_prose_columns_are_elastic(self):
        self.assertEqual(fleet.ELASTIC_COLUMNS,
                         (fleet.COL_NAME, fleet.COL_DESCRIPTION, fleet.COL_HOLDER))


class CellTextTests(unittest.TestCase):
    def test_a_null_is_a_dash_never_a_blank_and_never_a_zero(self):
        blank = row(name=None, sn=None, description=None, lanIp=None,
                    lastSeen=None, firmware=None, connectedUsers=[])
        for column in range(len(fleet.COLUMNS)):
            text = fleet.cell_text(blank, column)
            self.assertNotEqual(text, "", fleet.COLUMNS[column])
            self.assertNotEqual(text, "0", fleet.COLUMNS[column])
        self.assertEqual(fleet.cell_text(blank, fleet.COL_NAME), "-")
        self.assertEqual(fleet.cell_text(blank, fleet.COL_LAST_SEEN), "-")
        self.assertEqual(fleet.cell_text(blank, fleet.COL_HOLDER), "-")
        self.assertEqual(fleet.cell_text(blank, fleet.COL_FIRMWARE), "-")

    def test_the_lan_column_is_the_network_not_the_ewons_own_address(self):
        # The thing that actually gets routed, and the same string
        # `catchfree list` prints in its own column of the same name.
        self.assertEqual(fleet.cell_text(row(), fleet.COL_LAN), "192.168.77.0/24")

    def test_status_reads_as_a_word_not_as_the_wire_enum(self):
        self.assertEqual(fleet.cell_text(row(status="approval"), fleet.COL_STATUS),
                         "awaiting approval")
        self.assertEqual(fleet.cell_text(row(status="waking"), fleet.COL_STATUS),
                         "waking up")

    def test_a_row_from_a_daemon_that_predates_a_key_still_renders(self):
        stale = {"id": 7, "name": "OLD", "status": "online"}
        for column in range(len(fleet.COLUMNS)):
            fleet.cell_text(stale, column)         # must not raise
        self.assertEqual(fleet.cell_text(stale, fleet.COL_FIRMWARE), "-")
        self.assertFalse(display.security_flag(stale))


class HolderTests(unittest.TestCase):
    """`isMe` means YOUR OTHER SESSION. Getting this wrong shipped a lie once."""

    def test_is_me_is_your_other_session_not_another_user(self):
        held = row(connectedUsers=[holder(77, "Ann De Keyser", is_me=True)])
        self.assertEqual(fleet.holder_label(held), "your other session")
        self.assertNotIn("Ann", fleet.holder_label(held))
        self.assertIn("Your own Talk2M user", fleet.holder_note(held))
        self.assertIn("disconnect it", fleet.holder_note(held))

    def test_somebody_else_is_named_and_the_note_says_so(self):
        held = row(connectedUsers=[holder()])
        self.assertEqual(fleet.holder_label(held), "Jan Peeters")
        self.assertIn("Jan Peeters is connected", fleet.holder_note(held))
        self.assertIn("disconnect them", fleet.holder_note(held))

    def test_a_holder_with_no_name_keeps_its_id(self):
        # User.getInfos is role-gated. An unresolved holder is never blank and
        # never a guessed name.
        held = row(connectedUsers=[holder(93841, None)])
        self.assertEqual(fleet.holder_label(held), "user 93841")

    def test_a_holder_with_no_name_and_no_id_still_says_something(self):
        held = row(connectedUsers=[{"id": None, "name": None, "isMe": False}])
        self.assertEqual(fleet.holder_label(held), "another Talk2M user")

    def test_ours_wins_the_headline_even_when_it_is_not_first(self):
        held = row(connectedUsers=[holder(), holder(77, "Ann", is_me=True)])
        self.assertEqual(fleet.holder_label(held), "your other session +1")

    def test_a_bare_user_id_from_an_older_daemon_reads_as_an_unnamed_holder(self):
        held = row(connectedUsers=[93841])
        self.assertEqual(fleet.holder_label(held), "user 93841")

    def test_nobody_holding_it_is_none_not_an_empty_string(self):
        self.assertIsNone(fleet.holder_label(row()))
        self.assertEqual(fleet.holder_note(row()), "")

    def test_the_device_this_window_holds_is_this_session_not_another_one(self):
        # Once a fleet is refreshed while connected, Talk2M reports this
        # session's own user as a holder of the device it is connected to --
        # so isMe is true, and "your other session" would be exactly wrong
        # about the one device that is not another session.
        mine = row(id=4, connectedUsers=[holder(77, "Ann", is_me=True)])
        self.assertEqual(fleet.holder_label(mine, connected_id=4), "this session")
        self.assertEqual(fleet.holder_label(mine, connected_id="4"), "this session")
        self.assertEqual(fleet.holder_label(mine, connected_id=9), "your other session")
        # And there is nothing to warn about: connecting to what you are
        # already connected to does not disconnect anything.
        self.assertEqual(fleet.holder_note(mine, connected_id=4), "")
        self.assertIn("another session", fleet.holder_note(mine, connected_id=9))

    def test_the_cell_carries_it_and_the_haystack_deliberately_does_not(self):
        mine = row(id=4, connectedUsers=[holder(77, "Ann", is_me=True)])
        self.assertEqual(fleet.cell_text(mine, fleet.COL_HOLDER, connected_id=4),
                         "this session")
        # search_text is precomputed once per fleet; rebuilding 280 haystacks
        # every time a tunnel comes up would be churn for one row.
        self.assertNotIn("this session", fleet.search_text(mine))

    def test_the_cli_and_the_window_word_the_same_holder_differently(self):
        # Deliberate: "you" is right for a fixed-width terminal column, and
        # ambiguous next to a device this window is not connected to. Both
        # come out of the same headline_holder(), so they can differ in
        # wording and never in who they name.
        held = row(connectedUsers=[holder(77, "Ann", is_me=True)])
        self.assertEqual(display.format_holders(held), "you")
        self.assertEqual(fleet.holder_label(held), "your other session")
        self.assertTrue(display.headline_holder(held)["isMe"])


class SecurityFlagTests(unittest.TestCase):
    def test_only_an_explicit_true_raises_the_marker(self):
        self.assertTrue(display.security_flag(row(firmwareStatus={
            "status": 2, "statusText": "Security update available",
            "securityUpgradeAvailable": True})))

    def test_unknown_is_not_no(self):
        # backend._unknown_firmware_status: every field None. "We do not know"
        # is not the same claim as "no update needed".
        self.assertFalse(display.security_flag(row(firmwareStatus={
            "status": None, "statusText": None, "securityUpgradeAvailable": None})))
        self.assertFalse(display.security_flag(row(firmwareStatus=None)))
        self.assertFalse(display.security_flag({"id": 1}))

    def test_the_note_is_hmss_own_wording_never_a_sentence_of_ours(self):
        flagged = row(firmwareStatus={"status": 2,
                                      "statusText": "Security update available",
                                      "securityUpgradeAvailable": True})
        self.assertEqual(fleet.firmware_note(flagged), "Security update available")
        self.assertEqual(fleet.firmware_note(row(firmwareStatus=None)), "")

    def test_the_flagged_row_sorts_to_the_top_of_the_firmware_column(self):
        flagged = row(firmware="10.2s0", firmwareStatus={
            "status": 2, "statusText": "x", "securityUpgradeAvailable": True})
        rows = sorted([row(), flagged], key=lambda r: fleet.sort_key(r, fleet.COL_FIRMWARE))
        self.assertIs(rows[0], flagged)


class ConnectRulesTests(unittest.TestCase):
    def test_offline_and_disabled_are_the_two_that_block(self):
        self.assertTrue(fleet.connect_blocked("offline"))
        self.assertTrue(fleet.connect_blocked("disabled"))

    def test_mid_transition_and_unknown_do_not_block(self):
        # "waking" and "approval" are in transit, not unreachable, and
        # "unknown" is "we were not told" -- none of the three is a claim this
        # rule can honestly make.
        for status in ("online", "waking", "approval", "unknown"):
            self.assertFalse(fleet.connect_blocked(status), status)

    def test_the_refusal_is_never_silent(self):
        self.assertIn("offline", fleet.connect_reason(row(status="offline")))
        self.assertIn("MACHINE-042", fleet.connect_reason(row(status="offline")))
        self.assertIn("disabled in Talk2M", fleet.connect_reason(row(status="disabled")))
        self.assertEqual(fleet.connect_reason(row()), "")


class SearchTests(unittest.TestCase):
    def test_it_matches_name_description_serial_and_lan(self):
        for needle in ("machine", "filling", "1904", "192.168.77.1"):
            self.assertTrue(fleet.matches(row(), needle), needle)

    def test_the_lan_as_it_is_displayed_is_searchable_too(self):
        # What is on screen can be searched for: the column shows the network.
        self.assertTrue(fleet.matches(row(), "192.168.77.0/24"))

    def test_the_holder_is_searchable_because_it_is_a_column(self):
        held = row(connectedUsers=[holder()])
        self.assertTrue(fleet.matches(held, "jan peeters"))

    def test_status_and_vpn_ip_are_not_searchable(self):
        # status has its own column AND its own chip; vpnIp is empty for 279
        # rows out of 280.
        self.assertFalse(fleet.matches(row(vpnIp="10.219.12.30"), "10.219.12.30"))
        self.assertFalse(fleet.matches(row(), "online"))

    def test_an_empty_search_keeps_everything(self):
        self.assertTrue(fleet.matches(row(), ""))
        self.assertTrue(fleet.matches(row(), None))

    def test_a_precomputed_haystack_gives_the_same_answer(self):
        hay = fleet.search_text(row())
        self.assertTrue(fleet.matches(row(), "filling", hay))
        self.assertFalse(fleet.matches(row(), "nonsense", hay))


class ChipTests(unittest.TestCase):
    def test_the_four_chips_and_their_order(self):
        self.assertEqual([mode for mode, _label in fleet.FILTERS],
                         ["all", "online", "offline", "connected"])

    def test_all_includes_everything_including_the_odd_states(self):
        for status in ("online", "offline", "disabled", "waking", "approval", "unknown"):
            self.assertTrue(fleet.chip_matches(row(status=status), "all"), status)

    def test_offline_means_cannot_be_reached_now(self):
        # The chip promises exactly what the Connect action refuses on.
        self.assertTrue(fleet.chip_matches(row(status="offline"), "offline"))
        self.assertTrue(fleet.chip_matches(row(status="disabled"), "offline"))
        for status in ("waking", "approval", "unknown"):
            self.assertFalse(fleet.chip_matches(row(status=status), "offline"), status)

    def test_connected_is_this_session_plus_whoever_talk2m_named(self):
        self.assertTrue(fleet.chip_matches(row(id=9), "connected", connected_id=9))
        self.assertTrue(fleet.chip_matches(row(connectedUsers=[holder()]), "connected"))
        self.assertFalse(fleet.chip_matches(row(), "connected"))

    def test_the_connected_id_is_compared_as_a_string(self):
        # An id crosses the daemon socket as JSON and comes back an int; the
        # same id out of the settings file is text.
        self.assertTrue(fleet.chip_matches(row(id=9), "connected", connected_id="9"))


class ConnectedDeviceIdTests(unittest.TestCase):
    def test_only_a_connected_state_counts(self):
        snapshot = {"state": State.CONNECTED, "status": {"device": {"id": 3}}}
        self.assertEqual(fleet.connected_device_id(snapshot), 3)

    def test_a_status_left_over_from_an_unwinding_connect_does_not(self):
        snapshot = {"state": State.DISCONNECTING, "status": {"device": {"id": 3}}}
        self.assertIsNone(fleet.connected_device_id(snapshot))
        self.assertIsNone(fleet.connected_device_id(None))


class SortTests(unittest.TestCase):
    def test_last_seen_sorts_by_the_instant_not_by_the_displayed_age(self):
        # "45s", "6d" and "3m" sorted as text is alphabetical and meaningless.
        recent = row(lastSeen="2026-09-08T11:59:15+00:00")     # 45s
        older = row(lastSeen="2026-09-02T12:00:00+00:00")      # 6d
        middle = row(lastSeen="2026-09-08T11:57:00+00:00")     # 3m
        ordered = sorted([recent, older, middle],
                         key=lambda r: fleet.sort_key(r, fleet.COL_LAST_SEEN))
        self.assertEqual([r["lastSeen"] for r in ordered],
                         [older["lastSeen"], middle["lastSeen"], recent["lastSeen"]])

    def test_an_unknown_last_seen_lands_at_one_end_never_in_the_middle(self):
        unknown = row(lastSeen=None)
        ordered = sorted([row(), unknown, row(lastSeen="2026-01-01T00:00:00+00:00")],
                         key=lambda r: fleet.sort_key(r, fleet.COL_LAST_SEEN))
        self.assertIs(ordered[0], unknown)

    def test_status_sorts_by_reachability_not_alphabetically(self):
        statuses = ["disabled", "unknown", "online", "offline", "approval", "waking"]
        ordered = sorted([row(status=s) for s in statuses],
                         key=lambda r: fleet.sort_key(r, fleet.COL_STATUS))
        self.assertEqual([r["status"] for r in ordered],
                         ["online", "waking", "approval", "unknown", "offline", "disabled"])

    def test_held_rows_sort_together_and_free_ones_at_one_end(self):
        free = row()
        held = row(connectedUsers=[holder()])
        ordered = sorted([held, free], key=lambda r: fleet.sort_key(r, fleet.COL_HOLDER))
        self.assertIs(ordered[0], free)

    def test_name_sorts_case_insensitively(self):
        rows = [row(name="zebra"), row(name="Apple")]
        ordered = sorted(rows, key=lambda r: fleet.sort_key(r, fleet.COL_NAME))
        self.assertEqual([r["name"] for r in ordered], ["Apple", "zebra"])


class ChecklistTests(unittest.TestCase):
    def test_the_labels_cover_every_step_the_session_machine_has(self):
        for step in STEPS:
            self.assertIn(step, fleet.STEP_LABELS)
            self.assertNotEqual(fleet.step_label(step), step)

    def test_a_step_with_no_label_renders_under_its_own_id(self):
        # A step added in Python shows up the day it is added, unnamed but
        # never missing.
        self.assertEqual(fleet.step_label("brand-new"), "brand-new")

    def test_progress_is_derived_from_the_events_of_the_current_attempt(self):
        events = [
            {"step": "device", "status": "fail", "message": "an older attempt"},
            {"step": "endpoint", "status": "start", "message": "choosing"},
            {"step": "endpoint", "status": "ok", "message": "vpn12:1194/udp"},
            {"step": "log", "status": "start", "message": "openvpn chatter"},
            {"step": "tunnel", "status": "start", "message": "bringing it up"},
        ]
        progress = fleet.step_progress(events, list(STEPS))
        self.assertEqual(progress["endpoint"], (fleet.STEP_DONE, "vpn12:1194/udp"))
        self.assertEqual(progress["tunnel"], (fleet.STEP_ACTIVE, "bringing it up"))
        # The previous attempt's failure is behind the slice and gone.
        self.assertNotIn("device", progress)
        # openvpn's own stdout belongs in a log pane, not the checklist.
        self.assertNotIn("log", progress)
        self.assertEqual(fleet.step_count(progress, list(STEPS)), "1 / 5")

    def test_no_events_at_all_is_no_count_rather_than_zero_of_five(self):
        self.assertIsNone(fleet.step_count({}, list(STEPS)))

    def test_the_route_message_is_the_backends_own_sentence(self):
        events = [
            {"step": "endpoint", "status": "start", "message": ""},
            {"step": "route", "status": "ok",
             "message": "192.168.1.0/24 overlaps a network you are already on"},
        ]
        self.assertIn("overlaps", fleet.route_message(events, list(STEPS)))
        self.assertEqual(fleet.route_message([], list(STEPS)), "")

    def test_every_step_state_has_a_glyph_and_a_word(self):
        for state in (fleet.STEP_PENDING, fleet.STEP_ACTIVE,
                      fleet.STEP_DONE, fleet.STEP_FAILED):
            self.assertIn(state, fleet.STEP_GLYPHS)
            self.assertIn(state, fleet.STEP_WORDS)


class ReadoutTests(unittest.TestCase):
    def test_a_first_sample_with_no_rate_yet_is_a_dash_never_a_zero(self):
        stats = {"rxBytes": 4096, "txBytes": 1024, "rxRate": None, "txRate": None,
                 "rtt": None, "loss": None}
        pairs = dict(fleet.statistics_rows(stats))
        self.assertEqual(pairs["Throughput"], "in -   out -")
        self.assertEqual(pairs["Traffic"], "4.0 KiB in / 1.0 KiB out")
        self.assertEqual(pairs["Latency"], "-")
        self.assertEqual(pairs["Packet loss"], "-")

    def test_a_conflict_adds_two_rows_and_nothing_else_does(self):
        plain = dict(fleet.connection_rows(
            {"gateway": "10.0.0.1", "ifname": "tap0", "vpnIp": "10.0.0.9",
             "routes": ["192.168.3.0/24"], "routeMode": "subnet", "conflict": None}))
        self.assertNotIn("Overlaps", plain)
        conflicted = dict(fleet.connection_rows(
            {"gateway": "10.0.0.1", "ifname": "tap0", "vpnIp": "10.0.0.9",
             "routes": ["192.168.1.1/32"], "routeMode": "hosts",
             "conflict": "192.168.1.0/24"}))
        self.assertEqual(conflicted["Overlaps"], "192.168.1.0/24")
        self.assertEqual(conflicted["Route mode"], "hosts")

    def test_an_empty_status_is_all_dashes_rather_than_a_crash(self):
        pairs = dict(fleet.connection_rows({}))
        self.assertEqual(pairs["Gateway"], "-")
        self.assertEqual(pairs["Routes"], "-")


class GatewayUrlTests(unittest.TestCase):
    """What the Gateway row links to, and -- mostly -- when it does not.

    The answer is handed to a browser, and in the Qt window to the rich-text
    engine, so "no link" is the correct outcome for everything that is not
    unmistakably an address. Port 80 is implicit, which is eCatcher's own
    default (ActiveConnectionTreeModel.rootHttpPort = 80).
    """

    def test_a_connected_gateway_becomes_an_http_url(self):
        self.assertEqual(fleet.gateway_url({"gateway": "10.219.12.30"}),
                         "http://10.219.12.30")

    def test_nothing_connected_means_nothing_to_open(self):
        self.assertIsNone(fleet.gateway_url({}))
        self.assertIsNone(fleet.gateway_url(None))
        self.assertIsNone(fleet.gateway_url({"gateway": None}))

    def test_only_a_bare_ipv4_literal_ever_becomes_a_link(self):
        for value in ("ewon.example.com", "fd00::1", "javascript:alert(1)",
                      "10.0.0.1 ; rm -rf /", "10.0.0.1/24", "http://10.0.0.1",
                      "10.0.0.256", "010.0.0.1", " 10.0.0.1", "", 10, True):
            self.assertIsNone(fleet.gateway_url({"gateway": value}),
                              "%r must not become a link" % (value,))

    def test_the_link_map_names_the_row_it_belongs_to(self):
        self.assertEqual(fleet.connection_links({"gateway": "10.219.12.30"}),
                         {"Gateway": "http://10.219.12.30"})
        # And the label really is the one connection_rows() produces, so the
        # two cannot drift apart into a link nothing renders.
        rows = dict(fleet.connection_rows({"gateway": "10.219.12.30"}))
        self.assertIn(fleet.GATEWAY_LABEL, rows)

    def test_a_session_with_no_link_gets_an_empty_map_not_a_none(self):
        # set_pairs()' caller does `links or {}`, but an empty dict here is
        # the honest answer and keeps that a belt rather than the braces.
        self.assertEqual(fleet.connection_links({}), {})
        self.assertEqual(fleet.connection_links({"gateway": "nope"}), {})


class FakeDataMarkTests(unittest.TestCase):
    def test_only_the_two_real_backends_count_as_real(self):
        self.assertTrue(fleet.is_real_data({"backendKind": "ServiceBackend"}))
        self.assertTrue(fleet.is_real_data({"backendKind": "DirectBackend"}))
        self.assertFalse(fleet.is_real_data({"backendKind": "FakeBackend"}))
        self.assertFalse(fleet.is_real_data({}))
        self.assertFalse(fleet.is_real_data(None))


class RecentCodecTests(unittest.TestCase):
    def test_it_round_trips(self):
        self.assertEqual(fleet.recent_ids(fleet.recent_setting([3, 1, 42])),
                         ["3", "1", "42"])

    def test_nothing_saved_is_an_empty_list(self):
        self.assertEqual(fleet.recent_ids(""), [])
        self.assertEqual(fleet.recent_ids(None), [])
        self.assertEqual(fleet.recent_setting([]), "")

    def test_a_hand_edited_file_never_raises_and_never_grows_the_menu(self):
        self.assertEqual(fleet.recent_ids(" 3 , ,1,,  "), ["3", "1"])
        self.assertEqual(fleet.recent_ids(",".join(str(n) for n in range(100))),
                         [str(n) for n in range(fleet.RECENT_MEMORY)])
        self.assertEqual(fleet.recent_ids(12345), [])

    def test_duplicates_collapse_to_their_first_appearance(self):
        self.assertEqual(fleet.recent_ids("3,1,3,1"), ["3", "1"])
        self.assertEqual(fleet.recent_setting([3, 1, 3]), "3,1")

    def test_an_id_with_a_comma_in_it_is_dropped_rather_than_escaped(self):
        # It would corrupt the encoding on the way back in, and a codec with
        # an escape rule is a codec with a bug in its escape rule. Talk2M
        # device ids are integers, so this can only fire for a non-id.
        self.assertEqual(fleet.recent_setting(["3", "1,2", "4"]), "3,4")

    def test_the_settings_schema_actually_has_somewhere_to_put_it(self):
        from catchfree.bridge import SETTINGS_DEFAULTS
        self.assertIn("recentDevices", SETTINGS_DEFAULTS)
        self.assertEqual(SETTINGS_DEFAULTS["recentDevices"], "")
        # Still a closed schema of plain strings, and still nothing
        # credential-shaped in it.
        for key, value in SETTINGS_DEFAULTS.items():
            self.assertIsInstance(value, str, key)


class SharedFormatterTests(unittest.TestCase):
    """The six that moved out of cli.py, and the one arrow that may exist."""

    def test_the_cli_still_exposes_them_under_their_old_names(self):
        from catchfree import cli
        self.assertIs(cli.format_bytes, display.format_bytes)
        self.assertIs(cli.format_lan, display.format_lan)
        self.assertIs(cli.format_holders, display.format_holders)

    def test_no_front_end_imports_from_the_cli(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        offenders = []
        for relative in ("catchfree/desktop/menu.py", "catchfree/desktop/fleet.py",
                         "catchfree/desktop/tray.py", "catchfree/desktop/window.py",
                         "catchfree/desktop/model.py", "catchfree/web/server.py",
                         "catchfree/bridge.py"):
            path = os.path.join(root, relative)
            with open(path, "r", encoding="utf-8") as handle:
                for number, line in enumerate(handle, 1):
                    stripped = line.strip()
                    if stripped.startswith(("from ..cli import", "from .cli import",
                                            "from catchfree.cli import",
                                            "import catchfree.cli")):
                        offenders.append("%s:%d" % (relative, number))
        self.assertEqual(offenders, [])

    def test_the_shared_module_needs_nothing_but_the_standard_library(self):
        # Parsed rather than grepped: this file is mostly prose, and half its
        # sentences begin with a word that a line-based check reads as an
        # import. It is imported by cli.py (a zipapp) and reachable from
        # catchfreed (root), so a dependency here is a dependency in both.
        import ast
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "catchfree", "display.py"), "r",
                  encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        self.assertEqual(imported, {"datetime", "ipaddress"})

    def test_last_seen_is_the_same_value_in_both_front_ends(self):
        # The CLI and this window share the compact wording; the web UI words
        # it as a sentence. They may differ in wording, never in value.
        self.assertEqual(display.format_last_seen("2026-09-08T11:57:00+00:00", now=NOW),
                         "3m")
        self.assertEqual(fleet.cell_text(row(), fleet.COL_LAST_SEEN),
                         display.format_last_seen(row()["lastSeen"]))


# -- the traffic graph -----------------------------------------------------
#
# Everything below is graph.py: what is held, how it ages, what a missing
# reading means, where the axis stops, what the label says and where each
# point lands. None of it needs a QApplication, which is the whole reason the
# module exists separately from the widget that paints it.


def stats(rx=None, tx=None):
    """One Bridge.stats() reading, in its exact shape. Every value may be null."""
    return {"ifname": "tap0", "rxBytes": 4096, "txBytes": 1024,
            "rxPackets": 8, "txPackets": 4, "rxDropped": 0, "txDropped": 0,
            "rxRate": rx, "txRate": tx, "rtt": 38.5, "loss": 0.0}


def history(readings, start=0.0, step=1.0):
    """A buffer fed `readings` (rx values) one `step` apart, on a fake clock."""
    buffer = graph.TrafficHistory()
    for index, value in enumerate(readings):
        buffer.record(stats(rx=value, tx=value), now=start + index * step)
    return buffer


class TrafficBufferTests(unittest.TestCase):
    def test_it_holds_a_minute_at_the_poll_rate_and_no_more(self):
        buffer = history([1000.0] * 200)
        self.assertEqual(len(buffer), graph.expected_samples())
        self.assertEqual(len(buffer), 61)

    def test_the_oldest_reading_kept_is_exactly_a_window_old(self):
        buffer = history([1000.0] * 200)
        oldest = buffer.series(graph.RX)[0][0]
        newest = buffer.series(graph.RX)[-1][0]
        self.assertEqual(newest - oldest, graph.WINDOW_SECONDS)

    def test_it_ages_by_the_clock_and_not_by_a_count(self):
        # Ten readings ten seconds apart: a ring of the last N would keep all
        # ten and draw a hundred seconds as if it were sixty.
        buffer = history([1000.0] * 10, step=10.0)
        self.assertEqual(len(buffer), 7)          # t=30..90, inclusive
        self.assertEqual(buffer.series(graph.RX)[0][0], 30.0)

    def test_both_directions_come_out_of_the_one_buffer(self):
        buffer = graph.TrafficHistory()
        buffer.record({"rxRate": 10.0, "txRate": 20.0}, now=0.0)
        self.assertEqual(buffer.series(graph.RX), [(0.0, 10.0)])
        self.assertEqual(buffer.series(graph.TX), [(0.0, 20.0)])

    def test_emptying_it_is_free_when_it_is_already_empty(self):
        buffer = history([1000.0, 2000.0])
        self.assertTrue(buffer.clear())
        self.assertEqual(len(buffer), 0)
        # The second call is what an idle window makes once a second forever.
        self.assertFalse(buffer.clear())

    def test_a_reconnect_starts_from_nothing(self):
        buffer = history([1000.0] * 30)
        buffer.clear()
        buffer.record(stats(rx=None, tx=None), now=100.0)
        segments, peak = buffer.plot(graph.RX, now=100.0)
        self.assertEqual(segments, [])
        self.assertIsNone(peak)

    def test_a_clock_that_went_backwards_starts_again_rather_than_pinning(self):
        buffer = history([1000.0] * 10)
        buffer.record(stats(rx=500.0, tx=500.0), now=0.0)
        self.assertEqual(len(buffer), 1)
        self.assertEqual(buffer.series(graph.RX), [(0.0, 500.0)])

    def test_the_buffer_is_bounded_even_for_a_caller_that_never_stops(self):
        buffer = graph.TrafficHistory()
        for index in range(5000):
            buffer.record(stats(rx=1.0, tx=1.0), now=0.0 + index * 0.001)
        self.assertLessEqual(len(buffer), graph.MAX_SAMPLES)


class GapTests(unittest.TestCase):
    """A null is a gap in the line. Never a zero, in any of its shapes."""

    def test_an_unmeasured_rate_breaks_the_line_and_is_never_plotted(self):
        segments, _peak = graph.plot([(0.0, 1000.0), (1.0, None), (2.0, 1000.0)],
                                     now=2.0)
        self.assertEqual(len(segments), 2)
        for segment in segments:
            for _x, y in segment:
                self.assertNotEqual(y, 0.0)

    def test_the_first_sample_after_a_connect_draws_nothing_at_all(self):
        # stats.py has totals but no rate until it has two counter reads.
        buffer = graph.TrafficHistory()
        buffer.record(stats(rx=None, tx=None), now=0.0)
        segments, peak = buffer.plot(graph.RX, now=0.0)
        self.assertEqual(segments, [])
        self.assertIsNone(peak)
        self.assertEqual(graph.peak_text(peak), display.DASH)

    def test_a_first_null_then_readings_starts_the_line_at_the_reading(self):
        buffer = history([None, 500.0, 700.0])
        segments, _peak = buffer.plot(graph.RX, now=2.0)
        self.assertEqual(len(segments), 1)
        self.assertEqual(len(segments[0]), 2)

    def test_a_pause_in_polling_is_a_gap_too_and_not_a_straight_line(self):
        # The window was hidden, or the daemon was inside a connect. Two
        # readings twenty seconds apart are not a twenty-second trend.
        series = [(0.0, 1000.0), (1.0, 1100.0), (21.0, 900.0), (22.0, 950.0)]
        segments, _peak = graph.plot(series, now=22.0)
        self.assertEqual([len(segment) for segment in segments], [2, 2])

    def test_a_poll_that_merely_slipped_is_still_one_line(self):
        series = [(0.0, 1000.0), (1.0, 1100.0), (3.0, 900.0)]
        segments, _peak = graph.plot(series, now=3.0)
        self.assertEqual(len(segments), 1)
        self.assertEqual(len(segments[0]), 3)

    def test_a_lone_reading_between_two_gaps_survives_as_its_own_run(self):
        series = [(0.0, None), (1.0, 2048.0), (2.0, None)]
        segments, peak = graph.plot(series, now=2.0)
        self.assertEqual([len(segment) for segment in segments], [1])
        self.assertEqual(peak, 2048.0)

    def test_a_null_is_not_the_same_thing_as_a_zero(self):
        nulls, null_peak = graph.plot([(0.0, None), (1.0, None)], now=1.0)
        zeros, zero_peak = graph.plot([(0.0, 0.0), (1.0, 0.0)], now=1.0)
        self.assertEqual(nulls, [])
        self.assertIsNone(null_peak)
        self.assertEqual([len(segment) for segment in zeros], [2])
        self.assertEqual(zero_peak, 0.0)
        # And they read differently, which is the whole point.
        self.assertEqual(graph.peak_text(null_peak), display.DASH)
        self.assertEqual(graph.peak_text(zero_peak), "peak 0 B/s")


class RateReadingTests(unittest.TestCase):
    def test_a_missing_key_a_null_and_a_wrong_type_are_all_not_measured(self):
        for reading in ({}, {"rxRate": None}, {"rxRate": "1200"},
                        {"rxRate": True}, {"rxRate": float("nan")},
                        {"rxRate": float("inf")}, None):
            self.assertIsNone(graph.rate_of(reading, graph.RX), reading)

    def test_zero_is_a_measurement_and_is_kept(self):
        self.assertEqual(graph.rate_of({"rxRate": 0}, graph.RX), 0.0)

    def test_a_counter_that_went_backwards_is_not_plotted(self):
        # stats.py refuses to report one; this refuses to draw one anyway.
        self.assertIsNone(graph.rate_of({"txRate": -5.0}, graph.TX))

    def test_each_direction_reads_its_own_key(self):
        reading = {"rxRate": 10.0, "txRate": 20.0, "rxBytes": 99999}
        self.assertEqual(graph.rate_of(reading, graph.RX), 10.0)
        self.assertEqual(graph.rate_of(reading, graph.TX), 20.0)


class ScaleAndPeakTests(unittest.TestCase):
    def test_the_axis_stops_at_the_peak_so_the_top_point_is_the_top(self):
        segments, peak = graph.plot([(0.0, 500.0), (1.0, 2000.0), (2.0, 1000.0)],
                                    now=2.0)
        self.assertEqual(peak, 2000.0)
        heights = [y for segment in segments for _x, y in segment]
        self.assertEqual(max(heights), 1.0)
        self.assertAlmostEqual(heights[0], 0.25)

    def test_a_flat_two_kib_and_a_flat_two_mib_draw_the_same_shape(self):
        small, small_peak = graph.plot([(0.0, 2048.0), (1.0, 2048.0)], now=1.0)
        big, big_peak = graph.plot([(0.0, 2097152.0), (1.0, 2097152.0)], now=1.0)
        self.assertEqual(small, big)
        # ... and are told apart by the label, which is the honest way round.
        self.assertNotEqual(graph.peak_text(small_peak),
                            graph.peak_text(big_peak))
        self.assertEqual(graph.peak_text(small_peak), "peak 2.0 KiB/s")
        self.assertEqual(graph.peak_text(big_peak), "peak 2.0 MiB/s")

    def test_the_peak_is_the_peak_of_what_is_on_screen_not_of_the_buffer(self):
        # The burst happened seventy seconds ago: off the left edge, so it is
        # neither drawn nor labelled.
        series = [(0.0, 900000.0)] + [(60.0 + n, 1000.0) for n in range(5)]
        _segments, peak = graph.plot(series, now=64.0)
        self.assertEqual(peak, 1000.0)

    def test_a_peak_that_ages_out_stops_being_the_label(self):
        buffer = history([900000.0] + [1000.0] * 90)
        _segments, peak = buffer.plot(graph.RX, now=90.0)
        self.assertEqual(peak, 1000.0)

    def test_every_reading_zero_is_a_flat_line_on_the_baseline(self):
        segments, peak = graph.plot([(0.0, 0.0), (1.0, 0.0)], now=1.0)
        self.assertEqual(peak, 0.0)
        self.assertEqual([y for _x, y in segments[0]], [0.0, 0.0])

    def test_nothing_measured_yet_is_a_blank_graph_and_a_dash(self):
        segments, peak = graph.plot([], now=0.0)
        self.assertEqual(segments, [])
        self.assertIsNone(peak)
        self.assertEqual(graph.peak_text(None), display.DASH)

    def test_the_newest_reading_sits_on_the_right_hand_edge(self):
        buffer = history([1000.0] * 10)
        segments, _peak = buffer.plot(graph.RX, now=9.0)
        self.assertEqual(segments[-1][-1][0], 1.0)

    def test_a_buffer_nobody_has_fed_slides_left_rather_than_lying(self):
        # Twenty seconds after the last reading -- a window that was hidden.
        # The trace must not still be pinned to "now".
        segments, _peak = graph.plot([(0.0, 1000.0), (1.0, 1000.0)], now=21.0)
        self.assertAlmostEqual(segments[-1][-1][0], 1.0 - 20.0 / 60.0)

    def test_everything_older_than_the_window_is_off_the_graph(self):
        segments, _peak = graph.plot([(0.0, 1000.0), (61.0, 2000.0)], now=61.0)
        self.assertEqual([len(segment) for segment in segments], [1])


class GraphFormattingTests(unittest.TestCase):
    """The peak reads exactly as the CLI would print the same number.

    Imported from `catchfree.cli` itself rather than from display.py, so this
    fails if the CLI ever stops sharing the formatter rather than only if the
    formatter changes. Three front ends already agree on what 1258291 bytes a
    second is called; the graph is not the exception.
    """

    NUMBERS = (0.0, 1.0, 999.0, 1024.0, 1536.0, 1048575.0, 1048576.0,
               1258291.0, 2600.0, 935480.0, 1099511627776.0)

    def test_the_peak_label_is_the_clis_own_rate_formatter(self):
        from catchfree.cli import format_rate as cli_format_rate
        for value in self.NUMBERS:
            self.assertEqual(graph.peak_text(value),
                             "peak %s" % cli_format_rate(value), value)

    def test_a_rate_is_a_byte_count_with_a_per_second_on_it(self):
        from catchfree.cli import format_bytes as cli_format_bytes
        for value in self.NUMBERS:
            self.assertEqual(graph.peak_text(value),
                             "peak %s/s" % cli_format_bytes(value), value)

    def test_an_unmeasured_peak_is_the_same_dash_everywhere(self):
        from catchfree.cli import format_rate as cli_format_rate
        self.assertEqual(graph.peak_text(None), cli_format_rate(None))
        self.assertEqual(graph.peak_text(None), display.DASH)

    def test_the_eyebrow_names_the_direction_and_the_span(self):
        self.assertEqual(graph.label(graph.RX), "↓ 60s")
        self.assertEqual(graph.label(graph.TX), "↑ 60s")

    def test_a_screen_reader_is_told_the_peak_in_words(self):
        said = graph.accessible_text(graph.RX, 1258291.0)
        self.assertIn("Traffic in", said)
        self.assertIn("60 seconds", said)
        self.assertIn("1.2 MiB/s", said)
        self.assertIn("out", graph.accessible_text(graph.TX, None))


class GraphGeometryTests(unittest.TestCase):
    def test_unit_coordinates_become_widget_ones_with_y_the_other_way_up(self):
        pixels = graph.to_pixels([[(0.0, 0.0), (1.0, 1.0)]], 102, 40, pad=2.0)
        self.assertEqual(pixels, [[(2.0, 38.0), (100.0, 2.0)]])

    def test_the_padding_keeps_a_line_at_the_peak_inside_the_widget(self):
        (points,) = graph.to_pixels([[(0.0, 1.0)]], 100, 36)
        self.assertGreaterEqual(points[0][1], 0.0)
        self.assertEqual(points[0][1], graph.PADDING)

    def test_a_widget_squeezed_to_nothing_still_gets_a_line_not_an_inside_out_one(self):
        (points,) = graph.to_pixels([[(0.0, 0.0), (1.0, 1.0)]], 1, 1)
        for x, y in points:
            self.assertGreaterEqual(x, 0.0)
            self.assertGreaterEqual(y, 0.0)

    def test_a_hairline_lands_in_the_middle_of_a_device_pixel(self):
        self.assertEqual(graph.device_aligned(34.0, 1.0), 34.5)
        self.assertEqual(graph.device_aligned(34.0, 2.0), 34.25)
        self.assertEqual(graph.device_aligned(34.3, 2.0), 34.25)

    def test_a_nonsense_ratio_falls_back_to_one_rather_than_dividing_by_it(self):
        for ratio in (0, -2.0, None, "two", float("nan"), float("inf")):
            self.assertEqual(graph.device_aligned(10.0, ratio), 10.5, ratio)


if __name__ == "__main__":
    unittest.main()
