import unittest

from catchfree.backend import FakeBackend
from catchfree.errors import Talk2MError


class FakeBackendTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()

    def test_login_returns_a_fleet(self):
        result = self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(result.status, "ok")
        self.assertTrue(result.fleet)
        self.assertTrue(all("status" in row for row in result.fleet))

    def test_any_password_works_but_login_is_still_required(self):
        with self.assertRaises(Talk2MError):
            self.backend.connect(1)

    def test_fleet_requires_login_like_the_real_backend_does(self):
        # Mirrors DirectBackend.fleet()'s own _require_session() call.
        # bridge.py's login-discovery probe (Bridge._probe_logged_in) relies
        # on exactly this: fleet() raising when there is no session is how it
        # tells "a session already exists" from "nobody is logged in" without
        # a dedicated daemon method for the question.
        with self.assertRaises(Talk2MError):
            self.backend.fleet()

    def test_connect_emits_the_same_five_steps_as_the_real_session(self):
        from catchfree.session import STEPS
        seen = []
        self.backend.subscribe(seen.append)
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        self.assertEqual([e.step for e in seen if e.status == "ok"], list(STEPS))

    def test_status_reflects_the_connection(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(self.backend.status()["state"], "idle")
        self.backend.connect(1)
        status = self.backend.status()
        self.assertEqual(status["state"], "connected")
        self.assertEqual(status["device"]["id"], 1)
        self.assertTrue(status["routes"])

    def test_disconnect_returns_to_idle_and_is_idempotent(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        self.backend.disconnect()
        self.backend.disconnect()
        self.assertEqual(self.backend.status()["state"], "idle")

    def test_fleet_status_updates_while_connected(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        row = [r for r in self.backend.fleet() if r["id"] == 1][0]
        self.assertEqual(row["status"], "online")
        self.assertIsNotNone(row["vpnIp"])

    def test_fleet_shows_a_device_held_by_us_right_after_connect_no_relogin(self):
        # The user's actual bug (see this task): connect to a device, then ask
        # for the fleet again in the SAME session, no second login anywhere
        # here. MACHINE-042 (id 1) is canned free (backend.FAKE_DEVICES), so
        # this is the "held by nobody" -> "held by us" transition, not a case
        # that was already covered by a device canned as pre-held.
        from catchfree.backend import FAKE_USER_ID
        self.backend.login("Acme", "bob", "hunter2")
        before = [r for r in self.backend.fleet() if r["id"] == 1][0]
        self.assertEqual(before["connectedUsers"], [])
        self.backend.connect(1)
        after = [r for r in self.backend.fleet() if r["id"] == 1][0]
        holders = {h["id"]: h for h in after["connectedUsers"]}
        self.assertIn(FAKE_USER_ID, holders, "fleet() did not reflect the connection "
                                              "just made without a re-login")
        self.assertTrue(holders[FAKE_USER_ID]["isMe"])

    def test_disconnect_removes_us_from_the_holders_without_relogin(self):
        from catchfree.backend import FAKE_USER_ID
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        self.backend.disconnect()
        row = [r for r in self.backend.fleet() if r["id"] == 1][0]
        self.assertNotIn(FAKE_USER_ID, {h["id"] for h in row["connectedUsers"]})

    def test_connecting_to_a_device_someone_else_already_holds_keeps_both_holders(self):
        # LINE-3 (id 3) is canned held by an unresolvable colleague (93841),
        # and -- unlike PUMP-7 -- is online, so this exercises "someone else
        # already has it open" without also tripping the offline refusal
        # (see test_connect_refuses_an_offline_device below). Connecting to
        # it ourselves (a state Talk2M would actually refuse in real life for
        # most device roles, but nothing in this fake models that refusal) must
        # not silently drop the existing holder -- see fleet()'s own comment.
        from catchfree.backend import FAKE_USER_ID
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(3)
        row = [r for r in self.backend.fleet() if r["id"] == 3][0]
        holder_ids = {h["id"] for h in row["connectedUsers"]}
        self.assertEqual(holder_ids, {FAKE_USER_ID, 93841})

    def test_two_step_can_be_simulated(self):
        backend = FakeBackend(fail_at="login")
        result = backend.login("Acme", "bob", "hunter2")
        self.assertEqual(result.status, "two_step_required")
        self.assertIn("primaryPhoneNumberTail", result.two_step)
        # the code is accepted second time round
        self.assertEqual(backend.login("Acme", "bob", "hunter2", sms_code="123456").status, "ok")

    def test_failure_can_be_injected_at_any_step(self):
        for step in ("endpoint", "tunnel", "registered", "device", "route"):
            backend = FakeBackend(fail_at=step)
            backend.login("Acme", "bob", "hunter2")
            seen = []
            backend.subscribe(seen.append)
            with self.assertRaises(Talk2MError, msg="expected %s to fail" % step):
                backend.connect(1)
            self.assertEqual(seen[-1].step, step)
            self.assertEqual(seen[-1].status, "fail")
            self.assertEqual(backend.status()["state"], "idle")

    def test_connect_refuses_an_offline_device(self):
        # PUMP-7 (id 2) is canned offline. The real backend cannot connect to
        # an offline Ewon -- Talk2M's own connectDevice refuses with
        # EwonOffline/DeviceNotOnline (see errors.FAULTS) -- so the fake must
        # refuse it too, or fake mode shows a tunnel to a row it itself just
        # marked "offline" in the same fleet() answer.
        self.backend.login("Acme", "bob", "hunter2")
        with self.assertRaises(Talk2MError) as ctx:
            self.backend.connect(2)
        self.assertEqual(ctx.exception.fault.name, "EwonOffline")
        self.assertEqual(self.backend.status()["state"], "idle")

    def test_connect_refuses_an_offline_device_by_name(self):
        self.backend.login("Acme", "bob", "hunter2")
        with self.assertRaises(Talk2MError):
            self.backend.connect("PUMP-7")

    def test_an_offline_refusal_emits_a_fail_event_at_the_device_step(self):
        # Mirrors DirectBackend/ConnectSession: endpoint/tunnel/registered
        # still succeed first -- an offline Ewon is only discovered at the
        # connectDevice call, i.e. the "device" step -- not refused up front.
        self.backend.login("Acme", "bob", "hunter2")
        seen = []
        self.backend.subscribe(seen.append)
        with self.assertRaises(Talk2MError):
            self.backend.connect(2)
        ok_steps = [e.step for e in seen if e.status == "ok"]
        self.assertEqual(ok_steps, ["endpoint", "tunnel", "registered"])
        self.assertEqual(seen[-1].step, "device")
        self.assertEqual(seen[-1].status, "fail")

    def test_a_device_whose_lan_collides_uses_host_routes(self):
        self.backend.login("Acme", "bob", "hunter2")
        status = self.backend.connect(5)  # FAKE_DEVICES[4] is the colliding one
        self.assertEqual(status["routeMode"], "hosts")
        self.assertIsNotNone(status["conflict"])

    def test_status_keys_match_the_real_session_in_every_state(self):
        # The GUI is built against this fake. If its status shape drifts from
        # ConnectSession's, the GUI works in development and KeyErrors in the
        # field -- which is the one thing this fake exists to prevent.
        from catchfree.session import ConnectSession
        real_keys = set(ConnectSession(api=None).status())
        self.assertEqual(set(self.backend.status()), real_keys)
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(set(self.backend.status()), real_keys)
        self.backend.connect(1)
        self.assertEqual(set(self.backend.status()), real_keys)
        self.backend.disconnect()
        self.assertEqual(set(self.backend.status()), real_keys)

    def test_the_connecting_state_is_observable(self):
        seen = []
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.subscribe(lambda event: seen.append(self.backend.status()["state"]))
        self.backend.connect(1)
        self.assertIn("connecting", seen)

    def test_connecting_twice_is_refused(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        with self.assertRaises(Talk2MError):
            self.backend.connect(3)

    def test_a_second_connect_during_the_sequence_is_refused(self):
        # The realistic double-click: the first connect is still stepping, the
        # spinner is up, the button was not disabled yet. The real session
        # refuses on state, not on having finished.
        self.backend.login("Acme", "bob", "hunter2")
        refused = []

        def reenter(event):
            if event.step == "tunnel" and event.status == "ok" and not refused:
                try:
                    self.backend.connect(3)
                    refused.append(False)
                except Talk2MError:
                    refused.append(True)

        self.backend.subscribe(reenter)
        self.backend.connect(1)
        self.assertEqual(refused, [True],
                         "a connect during CONNECTING must be refused")

    def test_connect_accepts_a_name_or_an_id_like_the_real_client(self):
        # Talk2M.find_device matches either; the CLI passes whatever the user
        # typed straight through, so the fake has to accept both or the CLI
        # cannot be exercised against it at all.
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(self.backend.connect("MACHINE-042")["device"]["id"], 1)
        self.backend.disconnect()
        self.assertEqual(self.backend.connect("1")["device"]["id"], 1)
        self.backend.disconnect()
        self.assertEqual(self.backend.connect(1)["device"]["id"], 1)

    def test_fleet_rows_carry_the_new_last_seen_and_connected_users_keys(self):
        self.backend.login("Acme", "bob", "hunter2")
        for row in self.backend.fleet():
            self.assertIn("lastSeen", row)
            self.assertIn("connectedUsers", row)
            self.assertIsInstance(row["connectedUsers"], list)

    def test_last_seen_has_a_believable_spread_including_a_none(self):
        # A later "sort by last seen" needs something real to sort: some
        # devices minutes old, some days old, and at least one unknown.
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertIsNotNone(rows["MACHINE-042"]["lastSeen"])
        self.assertIsNotNone(rows["OVEN-12"]["lastSeen"])
        self.assertIsNone(rows["DRYER-2"]["lastSeen"],
                          "at least one canned device must have an unknown lastSeen")
        ages = {name: row["lastSeen"] for name, row in rows.items()}
        self.assertGreater(len({v for v in ages.values() if v is not None}), 1,
                           "the canned lastSeen values are not actually spread out")

    def test_last_seen_is_a_plain_iso_string_not_a_datetime(self):
        import datetime
        self.backend.login("Acme", "bob", "hunter2")
        for row in self.backend.fleet():
            self.assertNotIsInstance(row["lastSeen"], datetime.datetime)
            if row["lastSeen"] is not None:
                self.assertIsInstance(row["lastSeen"], str)
                datetime.datetime.fromisoformat(row["lastSeen"])  # must not raise

    def test_at_least_one_device_shows_someone_else_connected(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = self.backend.fleet()
        self.assertTrue(any(row["connectedUsers"] for row in rows),
                        "no canned device exercises the 'someone else has this open' case")

    def test_every_holder_has_the_id_name_isMe_shape(self):
        self.backend.login("Acme", "bob", "hunter2")
        for row in self.backend.fleet():
            for holder in row["connectedUsers"]:
                self.assertEqual(sorted(holder), ["id", "isMe", "name"])

    def test_one_device_is_held_by_us(self):
        # backend.FAKE_DEVICES: OVEN-12 -- FakeBackend's own login() reports
        # FAKE_USER_ID as "us", and this is the device canned to be held by it.
        from catchfree.backend import FAKE_USER_ID
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        holders = rows["OVEN-12"]["connectedUsers"]
        self.assertEqual(len(holders), 1)
        self.assertTrue(holders[0]["isMe"])
        self.assertEqual(holders[0]["id"], FAKE_USER_ID)
        self.assertIsNotNone(holders[0]["name"])

    def test_one_device_is_held_by_a_named_colleague(self):
        # PUMP-7 -- resolvable via backend.FAKE_USER_DIRECTORY, and not us.
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        holders = rows["PUMP-7"]["connectedUsers"]
        self.assertEqual(len(holders), 1)
        self.assertFalse(holders[0]["isMe"])
        self.assertEqual(holders[0]["name"], "Jan Peeters")

    def test_one_device_is_held_by_an_unresolvable_holder(self):
        # LINE-3 -- an id backend.FAKE_USER_DIRECTORY deliberately does not name.
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        holders = rows["LINE-3"]["connectedUsers"]
        self.assertEqual(len(holders), 1)
        self.assertFalse(holders[0]["isMe"])
        self.assertIsNone(holders[0]["name"])
        self.assertIsNotNone(holders[0]["id"])

    def test_at_least_one_device_is_free(self):
        # MACHINE-042 -- deliberately kept free since most tests connect to it.
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertEqual(rows["MACHINE-042"]["connectedUsers"], [])

    def test_last_seen_is_resolved_against_the_injected_clock(self):
        # backend.FAKE_DEVICES cans MACHINE-042's lastSeenAge as 180 seconds.
        import datetime
        backend = FakeBackend(clock=lambda: 1_000_000.0)
        backend.login("Acme", "bob", "hunter2")
        row = [r for r in backend.fleet() if r["name"] == "MACHINE-042"][0]
        want = datetime.datetime.fromtimestamp(1_000_000.0 - 180, tz=datetime.timezone.utc)
        self.assertEqual(datetime.datetime.fromisoformat(row["lastSeen"]), want)

    def test_repeated_fleet_calls_agree_exactly_on_last_seen(self):
        # bridge.py's snapshot() (and its own login-discovery probe) calls
        # fleet() more than once and compares the results for equality; a
        # value recomputed against the real wall clock on every call would
        # drift by microseconds between two calls a moment apart and break
        # that comparison, even though nothing about the fleet changed.
        self.backend.login("Acme", "bob", "hunter2")
        first = self.backend.fleet()
        second = self.backend.fleet()
        self.assertEqual(first, second)

    def test_every_fleet_row_carries_both_firmware_keys(self):
        self.backend.login("Acme", "bob", "hunter2")
        for row in self.backend.fleet():
            self.assertIn("firmware", row)
            self.assertIn("firmwareStatus", row)
            self.assertIsInstance(row["firmwareStatus"], dict)
            for key in ("status", "statusText", "securityUpgradeAvailable"):
                self.assertIn(key, row["firmwareStatus"])

    def test_at_least_one_device_has_a_pending_security_upgrade(self):
        # backend.FAKE_DEVICES: PUMP-7 -- exercises the path a real account's
        # security-issues device would take.
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertTrue(rows["PUMP-7"]["firmwareStatus"]["securityUpgradeAvailable"])
        self.assertIsNotNone(rows["PUMP-7"]["firmware"])

    def test_at_least_one_device_has_an_unknown_firmware(self):
        # backend.FAKE_DEVICES: OVEN-12 -- exercises the "firmware calls never
        # mentioned this device" / total-failure path without needing a fault
        # injected.
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertIsNone(rows["OVEN-12"]["firmware"])
        self.assertIsNone(rows["OVEN-12"]["firmwareStatus"]["status"])
        self.assertIsNone(rows["OVEN-12"]["firmwareStatus"]["securityUpgradeAvailable"])

    def test_a_device_with_no_security_upgrade_says_so_explicitly_not_unknown(self):
        # MACHINE-042 has a real, known-good firmware status -- False, not None,
        # is the correct answer: this is not the "we never found out" case.
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertFalse(rows["MACHINE-042"]["firmwareStatus"]["securityUpgradeAvailable"])
        self.assertIsNotNone(rows["MACHINE-042"]["firmwareStatus"]["status"])

    def test_status_fills_in_progressively_like_the_real_session(self):
        self.backend.login("Acme", "bob", "hunter2")
        seen = {}

        def record(event):
            if event.status == "ok":
                seen[event.step] = self.backend.status()

        self.backend.subscribe(record)
        self.backend.connect(1)
        self.assertIsNone(seen["endpoint"]["ifname"],
                          "there is no interface before the tunnel is up")
        self.assertEqual(seen["tunnel"]["ifname"], "tap0")
        self.assertIsNone(seen["tunnel"]["gateway"],
                          "there is no gateway before the device connects")
        self.assertEqual(seen["device"]["gateway"], "10.219.12.30")
        self.assertEqual(seen["endpoint"]["routes"], [])
        self.assertTrue(seen["route"]["routes"])


class FakeDeviceLogTests(unittest.TestCase):
    """The canned per-device logbook: enough shape to build a front end against."""

    def setUp(self):
        self.backend = FakeBackend()
        self.backend.login("Acme", "bob", "hunter2")

    def test_reading_needs_a_session_like_every_other_call(self):
        with self.assertRaises(Talk2MError):
            FakeBackend().device_log(1)

    def test_a_device_has_several_entries(self):
        got = self.backend.device_log(1)
        self.assertGreaterEqual(len(got["lines"]), 3)
        self.assertEqual(got["deviceId"], 1)

    def test_the_block_has_the_same_keys_as_the_real_one(self):
        self.assertEqual(sorted(self.backend.device_log(1)),
                         ["code", "deviceId", "endIndex", "lines", "message",
                          "moreData", "rawLines", "startIndex"])

    def test_the_entries_carry_more_than_one_category(self):
        # The lines follow the grammar eCatcher's own parser reads (see
        # src/ecatcher LogToEntries.convertLine): "<ISO timestamp>
        # <CATEGORY>:<ENTITY>:...:<message>".
        categories = {line.split(" ", 1)[1].split(":", 1)[0]
                      for line in self.backend.device_log(1)["lines"]}
        self.assertGreater(len(categories), 1, "every canned line is the same category")

    def test_one_entry_is_long_enough_to_need_wrapping(self):
        longest = max(len(line) for line in self.backend.device_log(1)["lines"])
        self.assertGreater(longest, 100, "nothing here exercises a wrapping renderer")

    def test_another_device_has_its_own_log(self):
        self.assertNotEqual(self.backend.device_log(1)["lines"],
                            self.backend.device_log(2)["lines"])

    def test_a_device_with_nothing_logged_reads_as_empty_not_as_an_error(self):
        # Every device answers; not every device has entries.
        blocks = [self.backend.device_log(row["id"]) for row in self.backend.fleet()]
        self.assertTrue(any(not block["lines"] for block in blocks),
                        "no canned device exercises the empty log")

    def test_an_unknown_device_is_refused(self):
        with self.assertRaises(Talk2MError):
            self.backend.device_log("NO-SUCH-SITE")

    def test_the_one_real_observed_line_decodes_and_keeps_its_raw_form(self):
        # LINE-3 carries the one fixture line that came off a real account
        # (see backend.py's FAKE_DEVICE_LOG comment): a base64-encoded message
        # Talk2M produced for a category-less write, in the shape actually
        # observed -- no LOG> marker, USR before DEV. This exercises
        # log_block()'s decode through the full FakeBackend path, not just the
        # pure function.
        block = self.backend.device_log("LINE-3")
        self.assertIn(
            "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:Test",
            block["lines"])
        self.assertIn(
            "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:VGVzdA==",
            block["rawLines"])

    def test_a_written_note_shows_up_on_the_next_read(self):
        self.backend.add_device_log(1, "replaced the PLC battery", categories=["USERLOG"])
        lines = self.backend.device_log(1)["lines"]
        self.assertTrue(any("replaced the PLC battery" in line for line in lines),
                        "the round trip is not observable in fake mode")

    def test_the_written_note_keeps_the_category_it_was_given(self):
        self.backend.add_device_log(1, "checked the seals", categories=["ADMINLOG"])
        written = [line for line in self.backend.device_log(1)["lines"]
                   if "checked the seals" in line]
        self.assertTrue(written[0].split(" ", 1)[1].startswith("ADMINLOG:"))

    def test_an_empty_note_changes_nothing(self):
        before = self.backend.device_log(1)["lines"]
        for message in ("", "   ", None, 42):
            self.assertFalse(self.backend.add_device_log(1, message)["written"])
        self.assertEqual(self.backend.device_log(1)["lines"], before)

    def test_the_write_result_matches_the_real_backend_shape(self):
        result = self.backend.add_device_log("PUMP-7", " note ")
        self.assertEqual(result, {"written": True, "deviceId": 2,
                                  "message": "note", "categories": ["USERLOG"]})

    def test_no_category_defaults_to_userlog_and_shows_up_in_the_line(self):
        self.backend.add_device_log(1, "one note")
        written = [line for line in self.backend.device_log(1)["lines"]
                   if "one note" in line]
        self.assertTrue(written[0].split(" ", 1)[1].startswith("USERLOG:"))

    def test_writing_needs_a_session_too(self):
        with self.assertRaises(Talk2MError):
            FakeBackend().add_device_log(1, "note")

    def test_the_categories_are_the_ones_the_canned_lines_use(self):
        categories = self.backend.log_categories()
        self.assertIn("USERLOG", categories)
        self.assertGreater(len(categories), 1)

    def test_the_categories_need_a_session(self):
        with self.assertRaises(Talk2MError):
            FakeBackend().log_categories()


if __name__ == "__main__":
    unittest.main()
