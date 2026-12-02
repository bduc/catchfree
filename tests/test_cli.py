import argparse
import datetime
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from catchfree import cli, daemon
from catchfree.backend import FakeBackend
from catchfree.errors import Talk2MError, describe_fault
from catchfree.web import server as web_server
from catchfree.service import (REINSTALL_CAVEAT, REINSTALL_COMMAND,
                               ServiceBackend)


class DroppingBackend(FakeBackend):
    """A tunnel that comes up, is seen connected once, then goes down.

    Drops on the *second* poll rather than the first so the wait loop body
    actually runs once -- dropping on the first poll would exit the loop
    before it ever executes, which proves nothing about the loop itself.
    """

    def __init__(self):
        super().__init__()
        self._polls = 0

    def status(self):
        result = super().status()
        if result["state"] != "connected":
            return result
        self._polls += 1
        if self._polls < 2:
            return result
        self.disconnect()
        return super().status()


class ImmediatelyIdleBackend(FakeBackend):
    """A tunnel that is already idle by the time anything polls it.

    Unlike DroppingBackend, this is a fast double for tests that only care
    that connect() itself succeeded (e.g. the readiness line), not for
    anything that inspects the wait loop's behaviour.
    """

    def status(self):
        result = super().status()
        if result["state"] == "connected":
            self.disconnect()
        return result


class InterruptingBackend(FakeBackend):
    """Ctrl-C arrives while the connect sequence is still running."""

    def connect(self, device_id):
        raise KeyboardInterrupt()


class FaultyLoginBackend(FakeBackend):
    """Login fails with a translated Talk2M fault, hint and all."""

    def login(self, account, user, password, sms_code=None, send_sms=False):
        raise Talk2MError("Talk2M rejected this client.",
                          fault=describe_fault(1001, "InvalidClient"))


class StoredCredentialsTests(unittest.TestCase):
    """What `catchfree gui` logs in AGAIN with, once a session ends under it."""

    def test_the_file_is_read_afresh_on_every_call(self):
        # Re-read, not captured: the tray never holds the password between
        # logins, and a password changed since startup is the one it uses.
        directory = tempfile.mkdtemp(prefix="catchfree-cli-test-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "creds.json")
        args = argparse.Namespace(credentials=path, account=None, user=None, password=None)
        credentials = cli._stored_credentials(args)
        self.assertEqual(credentials(), (None, None, None))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"account": "acme", "user": "bob", "password": "first"}, fh)
        os.chmod(path, 0o600)
        self.assertEqual(credentials(), ("acme", "bob", "first"))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"account": "acme", "user": "bob", "password": "second"}, fh)
        self.assertEqual(credentials(), ("acme", "bob", "second"))


class ParserTests(unittest.TestCase):
    def test_the_three_original_subcommands_survive(self):
        parser = cli.build_parser()
        for argv in (["list"], ["dump"], ["connect", "MACHINE-042"]):
            self.assertTrue(parser.parse_args(argv).cmd)

    def test_dump_flags_survive(self):
        args = cli.build_parser().parse_args(
            ["dump", "-o", "out.json", "--full", "--include-config", "--language", "fr"])
        self.assertEqual(args.output, "out.json")
        self.assertTrue(args.full)
        self.assertTrue(args.include_config)
        self.assertEqual(args.language, "fr")

    def test_two_factor_flags_survive(self):
        args = cli.build_parser().parse_args(["--send-sms", "--sms-code", "123456", "list"])
        self.assertTrue(args.send_sms)
        self.assertEqual(args.sms_code, "123456")

    def test_a_subcommand_is_required(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args([])


class FormatLanTests(unittest.TestCase):
    """The lan column has to stay inside its 18-wide field.

    It used to print lanIp/subnetMask, which is 27 characters for a /24 and
    pushed every column to its right out of alignment -- invisible while
    status was last, obvious the moment `last seen` was added after it.
    """

    def test_dotted_mask_becomes_a_prefix_length(self):
        self.assertEqual(
            cli.format_lan({"lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"}),
            "192.168.77.0/24")

    def test_it_fits_the_column(self):
        got = cli.format_lan({"lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"})
        self.assertLessEqual(len(got), 18)

    def test_it_matches_what_the_web_shows_for_the_same_row(self):
        # app.js's subnetOf(): network address, prefix length. One column
        # labelled "lan" in two front ends must not mean two things.
        self.assertEqual(
            cli.format_lan({"lanIp": "10.28.70.5", "subnetMask": "255.255.255.0"}),
            "10.28.70.0/24")

    def test_a_missing_lan_is_a_dash(self):
        self.assertEqual(cli.format_lan({"lanIp": None, "subnetMask": None}), "-")

    def test_a_missing_mask_still_shows_the_address(self):
        self.assertEqual(cli.format_lan({"lanIp": "10.0.0.1", "subnetMask": None}),
                         "10.0.0.1")

    def test_nonsense_does_not_raise(self):
        # A display helper must not blow up a whole listing over one odd row.
        self.assertEqual(cli.format_lan({"lanIp": "not-an-ip", "subnetMask": "wat"}),
                         "not-an-ip/wat")


class FormatFirmwareTests(unittest.TestCase):
    def test_a_known_version_with_no_security_upgrade_is_shown_plain(self):
        row = {"firmware": "13.2s0",
               "firmwareStatus": {"status": 1, "statusText": "Up to date",
                                  "securityUpgradeAvailable": False}}
        self.assertEqual(cli.format_firmware(row), "13.2s0")

    def test_a_pending_security_upgrade_gets_a_leading_marker(self):
        row = {"firmware": "10.2s0",
               "firmwareStatus": {"status": 2, "statusText": "Security update available",
                                  "securityUpgradeAvailable": True}}
        self.assertEqual(cli.format_firmware(row), "!10.2s0")

    def test_an_unknown_firmware_is_a_dash(self):
        row = {"firmware": None,
               "firmwareStatus": {"status": None, "statusText": None,
                                  "securityUpgradeAvailable": None}}
        self.assertEqual(cli.format_firmware(row), "-")

    def test_a_row_that_predates_both_keys_does_not_raise(self):
        # A daemon whose fleet_rows() predates the firmware fields entirely --
        # the same tolerance format_last_seen/format_lan already have for a
        # stale service, see warn_stale_service.
        self.assertEqual(cli.format_firmware({"id": 1, "name": "OLD"}), "-")


class FormatHoldersTests(unittest.TestCase):
    """cli.format_holders: connectedUsers (a list of backend._holder() dicts)
    -> one short column: free / ours / someone else's.
    """

    def test_no_holders_is_a_dash(self):
        self.assertEqual(cli.format_holders({"connectedUsers": []}), "-")

    def test_a_row_that_predates_the_key_is_a_dash(self):
        # Same tolerance format_firmware/format_last_seen already have for a
        # daemon whose fleet_rows() predates a field entirely.
        self.assertEqual(cli.format_holders({"id": 1, "name": "OLD"}), "-")

    def test_our_own_holder_reads_you(self):
        row = {"connectedUsers": [{"id": 77, "name": "Ann De Keyser", "isMe": True}]}
        self.assertEqual(cli.format_holders(row), "you")

    def test_a_named_holder_shows_the_name_not_the_id(self):
        row = {"connectedUsers": [{"id": 58204, "name": "Jan Peeters", "isMe": False}]}
        self.assertEqual(cli.format_holders(row), "Jan Peeters")

    def test_an_unresolved_holder_shows_the_id_never_a_blank_or_a_guess(self):
        row = {"connectedUsers": [{"id": 93841, "name": None, "isMe": False}]}
        self.assertEqual(cli.format_holders(row), "user 93841")

    def test_a_second_holder_is_folded_into_a_count(self):
        row = {"connectedUsers": [
            {"id": 58204, "name": "Jan Peeters", "isMe": False},
            {"id": 12, "name": None, "isMe": False},
        ]}
        self.assertEqual(cli.format_holders(row), "Jan Peeters +1")

    def test_is_me_wins_the_headline_over_a_co_holder(self):
        row = {"connectedUsers": [
            {"id": 58204, "name": "Jan Peeters", "isMe": False},
            {"id": 77, "name": "Ann De Keyser", "isMe": True},
        ]}
        self.assertEqual(cli.format_holders(row), "you +1")


class CredentialTests(unittest.TestCase):
    def test_file_is_read(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"account": "Acme", "user": "bob", "password": "hunter2"}, fh)
            path = fh.name
        os.chmod(path, 0o600)
        try:
            self.assertEqual(cli.load_credentials(path)["account"], "Acme")
        finally:
            os.unlink(path)

    def test_a_missing_file_is_not_an_error(self):
        self.assertEqual(cli.load_credentials("/nonexistent/catchfree.json"), {})

    def test_explicit_arguments_beat_the_file(self):
        args = cli.build_parser().parse_args(["--account", "Other", "list"])
        args.user, args.password = None, None
        account, user, password = cli.resolve_credentials(
            args, {"account": "Acme", "user": "bob", "password": "hunter2"})
        self.assertEqual(account, "Other")
        self.assertEqual(user, "bob")


class ListOutputTests(unittest.TestCase):
    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_list_prints_the_documented_columns(self):
        code, out, _err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertEqual(code, 0)
        lines = out.strip().splitlines()
        # The header names and their order are the contract; the widths are
        # not, because the table is laid out to fit whatever the fleet holds.
        self.assertEqual(lines[0].split(),
                         "id name vpn ip lan firmware status last seen held by".split())
        self.assertTrue(any("MACHINE-042" in line for line in lines))

    def test_list_json_prints_the_fleet_rows_and_nothing_else(self):
        code, out, _err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list", "--json"])
        self.assertEqual(code, 0)
        rows = json.loads(out)  # stdout is the JSON and only the JSON
        self.assertEqual([r["name"] for r in rows],
                         ["DRYER-2", "LINE-3", "MACHINE-042", "OVEN-12", "PUMP-7"])
        machine = next(r for r in rows if r["name"] == "MACHINE-042")
        for key in ("id", "status", "lastSeen", "firmware", "connectedUsers", "lanIp"):
            self.assertIn(key, machine)
        self.assertEqual(machine["status"], "online")
        self.assertNotIn("userCertificate", out)

    def test_list_marks_a_pending_security_upgrade_distinctly_from_one_with_none(self):
        # backend.FAKE_DEVICES: PUMP-7 has a security upgrade pending, MACHINE-042
        # does not -- the whole point of showing firmware in `list` is being able
        # to tell those two apart at a glance.
        code, out, _err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertEqual(code, 0)
        pump = [l for l in out.splitlines() if "PUMP-7" in l][0]
        machine = [l for l in out.splitlines() if "MACHINE-042" in l][0]
        self.assertIn("!", pump.split()[4])
        self.assertNotIn("!", machine.split()[4])

    def test_list_shows_a_dash_for_a_device_with_no_firmware_info(self):
        # OVEN-12 is canned with firmware=None -- e.g. the firmware calls faulted,
        # or simply never mentioned this device.
        code, out, _err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertEqual(code, 0)
        line = [l for l in out.splitlines() if "OVEN-12" in l][0]
        self.assertEqual(line.split()[4], "-")

    def test_list_shows_a_relative_last_seen_age(self):
        # FakeBackend's MACHINE-042 is canned a few minutes old (backend.FAKE_DEVICES).
        code, out, _err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertEqual(code, 0)
        line = [l for l in out.splitlines() if "MACHINE-042" in l][0]
        # -1 is now "held by" (MACHINE-042 is free -- see the held-by test
        # below); last seen is the column just before it.
        self.assertRegex(line.split()[-2], r"^\d+m$")

    def test_list_shows_a_dash_for_a_device_with_no_last_seen(self):
        # DRYER-2 is canned with lastSeenAge=None -- Talk2M does not guarantee
        # every device carries a lastStatusDate.
        code, out, _err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertEqual(code, 0)
        line = [l for l in out.splitlines() if "DRYER-2" in l][0]
        # -1 is "held by" (DRYER-2 is free, also "-" -- see the held-by test
        # below); last seen is the column just before it.
        self.assertEqual(line.split()[-2], "-")

    def test_list_held_by_column_distinguishes_free_ours_and_someone_elses(self):
        # backend.FAKE_DEVICES: MACHINE-042 is free, OVEN-12 is held by us,
        # PUMP-7 is held by a named colleague, LINE-3 by an unresolvable id.
        code, out, _err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertEqual(code, 0)
        lines = out.strip().splitlines()[1:]
        by_name = {line.split()[1]: line for line in lines}
        self.assertTrue(by_name["MACHINE-042"].endswith(" -"))
        self.assertTrue(by_name["OVEN-12"].endswith(" you"))
        self.assertTrue(by_name["PUMP-7"].rstrip().endswith("Jan Peeters"))
        self.assertTrue(by_name["LINE-3"].rstrip().endswith("user 93841"))

    def test_login_notice_goes_to_stderr_so_dump_stays_pipeable(self):
        _code, out, err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "dump"])
        self.assertIn("logged in", err)
        json.loads(out)  # must parse: nothing but JSON on stdout

    def test_missing_credentials_exit_two(self):
        # The parser's defaults read CATCHFREE_* at parse time, and the developer
        # running this very likely has them exported -- clear the environment
        # or this passes only on a clean box.
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True):
            with redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(SystemExit) as caught:
                    cli.main(["--backend", "fake", "--credentials", "/nonexistent", "list"])
        self.assertEqual(caught.exception.code, 2)

    def test_a_handled_error_exits_one(self):
        code, _out, err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p",
             "connect", "NO-SUCH-DEVICE"])
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_a_dropped_tunnel_exits_one(self):
        # systemd Restart=on-failure and `until ... do` retry loops key on this.
        with mock.patch.object(cli, "make_backend",
                              lambda name, server, socket_path=None, service_up=None: DroppingBackend()):
            code, _out, err = self._run(
                ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p",
                 "connect", "MACHINE-042"])
        self.assertEqual(code, 1)
        self.assertIn("the tunnel went down", err)

    def test_ctrl_c_during_the_connect_sequence_is_not_a_traceback(self):
        with mock.patch.object(cli, "make_backend",
                              lambda name, server, socket_path=None, service_up=None: InterruptingBackend()):
            code, _out, err = self._run(
                ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p",
                 "connect", "MACHINE-042"])
        self.assertEqual(code, 0)
        self.assertIn("disconnecting", err)

    def test_the_login_notice_names_the_user(self):
        _code, _out, err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertIn("logged in as user", err)

    def test_a_fault_prints_its_hint_and_code(self):
        # errors.py builds a hint for exactly this reason -- InvalidClient's
        # hint names the login trap. Nothing was printing it before this test.
        with mock.patch.object(cli, "make_backend",
                              lambda name, server, socket_path=None, service_up=None: FaultyLoginBackend()):
            code, _out, err = self._run(
                ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertEqual(code, 1)
        self.assertIn("error: Talk2M rejected this client. (code 1001)", err)
        self.assertIn("startAndGetInfoWithSecondStep", err)

    def test_connect_prints_a_readiness_line_on_stdout(self):
        # A script doing `connect X | while read line` blocks forever on a pipe
        # that never produces a line -- this is that line.
        with mock.patch.object(cli, "make_backend",
                              lambda name, server, socket_path=None, service_up=None: ImmediatelyIdleBackend()):
            _code, out, err = self._run(
                ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p",
                 "connect", "MACHINE-042"])
        self.assertEqual(out.strip(), "connected MACHINE-042 10.219.12.30 tap0")
        self.assertIn("connected. Ctrl-C to disconnect.", err)
        self.assertNotIn("connected MACHINE-042", err)

    def test_connect_returns_once_the_daemon_holds_the_tunnel(self):
        # The daemon outlives us, so there is nothing to wait for -- and we must
        # not tear down the tunnel we just made on the way out.
        disconnects = []

        class Detached(FakeBackend):
            owns_tunnel = False

            def disconnect(self):
                disconnects.append(True)
                super().disconnect()

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "make_backend", return_value=Detached()), \
             redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "connect", "MACHINE-042"])
        self.assertEqual(code, 0)
        self.assertEqual(disconnects, [], "it tore down the tunnel it had just made")
        self.assertIn("connected MACHINE-042", out.getvalue())
        self.assertIn("catchfree disconnect", err.getvalue())

    def test_wait_stays_attached_even_when_the_daemon_holds_it(self):
        class DetachedDropping(DroppingBackend):
            owns_tunnel = False

        with mock.patch.object(cli, "make_backend", return_value=DetachedDropping()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "connect", "MACHINE-042", "--wait"])
        self.assertEqual(code, 1, "--wait should have waited and seen the tunnel drop")

    def test_a_backend_that_owns_the_tunnel_still_blocks(self):
        # DroppingBackend owns its tunnel, so connect must wait and report the drop.
        with mock.patch.object(cli, "make_backend", return_value=DroppingBackend()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "connect", "MACHINE-042"])
        self.assertEqual(code, 1)

    def test_a_refused_connect_does_not_tear_down_the_existing_tunnel(self):
        # `catchfree connect PUMP-7` while MACHINE-042 is up must not disconnect
        # MACHINE-042 on its way out.
        disconnects = []

        class Busy(FakeBackend):
            def connect(self, device_id):
                raise Talk2MError("already connected to MACHINE-042")

            def disconnect(self):
                disconnects.append(True)
                super().disconnect()

        with mock.patch.object(cli, "make_backend", return_value=Busy()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "connect", "PUMP-7"])
        self.assertEqual(code, 1)
        self.assertEqual(disconnects, [], "it disconnected a tunnel it never opened")


class ListRenderingTests(unittest.TestCase):
    def test_unknown_status_renders_as_a_question_mark(self):
        class UnknownStatusBackend(FakeBackend):
            def fleet(self):
                return [{"id": 9, "name": "MYSTERY", "vpnIp": None, "lanIp": None,
                         "subnetMask": None, "status": "unknown"}]

        out = io.StringIO()
        with redirect_stdout(out):
            cli.cmd_list(UnknownStatusBackend(), None)
        line = [l for l in out.getvalue().splitlines() if "MYSTERY" in l][0]
        fields = line.split()
        # This row's dict has no "lastSeen"/"connectedUsers" keys at all, not
        # just None values -- cmd_list must tolerate a row that predates both
        # fields, not KeyError.
        self.assertEqual(fields[-3], "?", "an unknown status should render as '?'")
        self.assertEqual(fields[-2], "-", "a row with no lastSeen key must render '-'")
        self.assertEqual(fields[-1], "-", "a row with no connectedUsers key must render '-'")


class StatusTests(unittest.TestCase):
    def test_status_reports_idle(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "status"])
        self.assertEqual(code, 0)
        self.assertIn("idle", out.getvalue())


class WarnStaleServiceTests(unittest.TestCase):
    """`catchfree` against a daemon this checkout has moved past.

    A real daemon.Service, over a real socket, standing in for the installed
    copy at /usr/lib/catchfree/ that a `git pull` here never touches (see
    CLAUDE.md's trap entry and mise.toml's own "deploy" task) -- not a mock
    of ServiceBackend, so this is exercising the actual wire round trip
    warn_stale_service()/check_skew()/describe_skew() were built for, driven
    the same way a person would: `cli.main()` with real argv.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="catchfree-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "sock")
        self.service = daemon.Service(backend_factory=lambda: FakeBackend())
        self.server = daemon.serve(self.path, self.service)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def _run(self, argv, methods=None):
        """cli.main() against this daemon, optionally with methods removed
        from its METHODS first -- the simulated-stale-daemon shape the task
        this implements asks to verify against, rather than a description of
        one.

        The password is NOT the usual one-letter "p" this file uses
        elsewhere: everything here crosses the real daemon socket, which
        means rpc.scrub actually runs on it, and scrub has no minimum
        length -- a single-character secret like "p" is redacted everywhere
        it occurs as a substring, silently turning "dump" into
        "dum[redacted]" and "description"/"lanIp"/"vpnIp" into fragments,
        which reads exactly like a missing method or fleet key and is not
        one. A longer, less common password sidesteps that instead of
        fighting it.
        """
        backend = ServiceBackend(self.path)
        self.addCleanup(backend.close)
        out, err = io.StringIO(), io.StringIO()
        patched = daemon.METHODS if methods is None else tuple(
            m for m in daemon.METHODS if m not in methods)
        with mock.patch.object(daemon, "METHODS", patched), \
             mock.patch.object(cli, "make_backend",
                               lambda name, server, socket_path=None, service_up=None: backend), \
             redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--backend", "service", "--account", "A", "--user", "u",
                             "--password", "hunter2"] + argv)
        return code, out.getvalue(), err.getvalue()

    def test_a_current_daemon_gets_no_warning_at_all(self):
        code, _out, err = self._run(["list"])
        self.assertEqual(code, 0)
        self.assertNotIn("warning:", err)

    def test_a_missing_method_is_named_on_a_command_that_never_touches_fleet(self):
        # The exact bug report this task opens with: `status --stats`
        # against a daemon that predates the stats method.
        code, _out, err = self._run(["status", "--stats"], methods=("stats",))
        self.assertEqual(code, 0, err)
        # Composed from REINSTALL_COMMAND rather than repeating it: this test
        # is about the shape of the warning, and a second hand-typed copy of
        # the command is exactly how the real one drifted out of step with the
        # README. What the command itself must contain is pinned once, in
        # ReinstallCommandTests below.
        self.assertIn(
            "warning: the catchfree service is older than this client and does not\n"
            "         support: stats. Reinstall and restart it:\n"
            "           %s\n"
            "         (%s)" % (REINSTALL_COMMAND, REINSTALL_CAVEAT),
            err)

    def test_a_missing_fleet_key_is_named_on_list(self):
        # The other bug report: `list` showing an empty `last seen` column
        # because the daemon's own fleet_rows() predates the field. Simulated
        # with a private daemon whose backend answers fleet() the way an old
        # build's fleet_rows() would -- one key short -- rather than editing
        # rows after the fact, which would just be asserting on a fixture
        # instead of on a daemon's real reply.
        class LastSeenlessBackend(FakeBackend):
            def fleet(self):
                return [{k: v for k, v in row.items() if k != "lastSeen"}
                        for row in super().fleet()]

        path = os.path.join(self.dir, "old-fleet-sock")
        service = daemon.Service(backend_factory=lambda: LastSeenlessBackend())
        server = daemon.serve(path, service)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        backend = ServiceBackend(path)
        self.addCleanup(backend.close)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "make_backend",
                               lambda name, server, socket_path=None, service_up=None: backend), \
             redirect_stdout(out), redirect_stderr(err):
            # "hunter2", not this file's usual one-letter "p" -- see _run()'s
            # own docstring for why that matters once rpc.scrub is actually
            # in the loop, which it is here.
            code = cli.main(["--backend", "service", "--account", "A", "--user", "u",
                             "--password", "hunter2", "list"])
        out, err = out.getvalue(), err.getvalue()
        self.assertEqual(code, 0, err)
        self.assertIn("MACHINE-042", out)
        self.assertIn(
            "warning: the catchfree service is older than this client and does not\n"
            "         support: lastSeen. Reinstall and restart it:\n"
            "           %s\n"
            "         (%s)" % (REINSTALL_COMMAND, REINSTALL_CAVEAT),
            err)

    def test_the_warning_never_appears_twice_in_one_invocation(self):
        code, _out, err = self._run(["list"], methods=("stats",))
        self.assertEqual(code, 0, err)
        self.assertEqual(err.count("warning: the catchfree service is older"), 1)

    def test_warn_do_not_refuse_a_command_the_skew_does_not_touch(self):
        # connect must still work -- a skew that only costs statistics or a
        # display column must never stop someone opening a tunnel.
        code, out, err = self._run(["connect", "MACHINE-042"], methods=("stats",))
        self.assertEqual(code, 0, err)
        self.assertIn("connected", out)
        self.assertIn("warning:", err)


class DisconnectNamesTheDeviceTests(unittest.TestCase):
    """`disconnect` has to say WHICH site it dropped.

    The fleet this is built for has hundreds of sites, so a bare
    "disconnected" leaves the reader to guess which of them just went away --
    and the name is only available before the teardown, because afterwards
    the session is idle and the device is gone from the status.
    """

    def _disconnect(self, backend):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            cli.cmd_disconnect(backend, argparse.Namespace())
        return err.getvalue()

    def test_names_the_device_it_dropped(self):
        backend = FakeBackend()
        backend.login("test-account", "test-user", "test-password")
        backend.connect("MACHINE-042")
        self.assertIn("disconnected MACHINE-042", self._disconnect(backend))

    def test_it_really_did_disconnect(self):
        # The name must not come at the cost of the actual teardown.
        backend = FakeBackend()
        backend.login("test-account", "test-user", "test-password")
        backend.connect("MACHINE-042")
        self._disconnect(backend)
        self.assertEqual(backend.status()["state"], "idle")

    def test_idle_still_says_nothing_to_disconnect(self):
        backend = FakeBackend()
        backend.login("test-account", "test-user", "test-password")
        got = self._disconnect(backend)
        self.assertIn("nothing to disconnect", got)
        self.assertNotIn("disconnected ", got)

    def test_a_nameless_device_does_not_invent_one(self):
        class Nameless(FakeBackend):
            def status(self):
                return dict(super().status(), state="connected", device=None)

        backend = Nameless()
        backend.login("test-account", "test-user", "test-password")
        got = self._disconnect(backend)
        self.assertIn("disconnected", got)
        self.assertNotIn("None", got)


class FormatBytesTests(unittest.TestCase):
    """Pins format_bytes' unit boundaries.

    The brief's version mislabels values that round up to the next unit at
    one decimal place -- 1048575 bytes is 1023.999... KiB, which displays as
    "1024.0 KiB" if the unit decision is made on the un-rounded value. That
    is a lie: 1024.0 of any unit belongs to the next unit up.
    """

    def test_none_is_a_dash_not_zero(self):
        self.assertEqual(cli.format_bytes(None), "-")

    def test_zero_bytes(self):
        self.assertEqual(cli.format_bytes(0), "0 B")

    def test_just_under_a_kibibyte_stays_in_bytes(self):
        self.assertEqual(cli.format_bytes(1023), "1023 B")

    def test_exactly_a_kibibyte(self):
        self.assertEqual(cli.format_bytes(1024), "1.0 KiB")

    def test_exactly_a_mebibyte(self):
        self.assertEqual(cli.format_bytes(1048576), "1.0 MiB")

    def test_one_byte_short_of_a_mebibyte_does_not_misprint_the_unit(self):
        # 1048575 bytes rounds to "1024.0" at one decimal place; the unit
        # printed alongside it must be the one that magnitude actually
        # belongs to (MiB), not the one it was dividing down from (KiB).
        self.assertEqual(cli.format_bytes(1048575), "1.0 MiB")

    def test_above_a_tebibyte(self):
        self.assertEqual(cli.format_bytes(2 * 1024 ** 4), "2.0 TiB")


class FormatRateTests(unittest.TestCase):
    def test_none_is_a_dash_not_zero(self):
        self.assertEqual(cli.format_rate(None), "-")

    def test_appends_per_second(self):
        self.assertEqual(cli.format_rate(1536), "1.5 KiB/s")


class FormatLastSeenTests(unittest.TestCase):
    """cli.format_last_seen: an ISO-8601 string (or None) -> a short relative age."""

    NOW = datetime.datetime(2026, 9, 7, 12, 0, 0, tzinfo=datetime.timezone.utc)

    def test_none_is_a_dash(self):
        self.assertEqual(cli.format_last_seen(None, now=self.NOW), "-")

    def test_empty_string_is_a_dash(self):
        self.assertEqual(cli.format_last_seen("", now=self.NOW), "-")

    def test_unparsable_value_is_a_dash_not_a_raise(self):
        self.assertEqual(cli.format_last_seen("not-a-date", now=self.NOW), "-")
        self.assertEqual(cli.format_last_seen("2026-13-99T99:99:99", now=self.NOW), "-")

    def test_seconds(self):
        seen = (self.NOW - datetime.timedelta(seconds=45)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "45s")

    def test_just_under_a_minute_stays_in_seconds(self):
        seen = (self.NOW - datetime.timedelta(seconds=59)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "59s")

    def test_exactly_a_minute_rolls_over(self):
        seen = (self.NOW - datetime.timedelta(seconds=60)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "1m")

    def test_minutes(self):
        seen = (self.NOW - datetime.timedelta(minutes=3)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "3m")

    def test_just_under_an_hour_stays_in_minutes(self):
        seen = (self.NOW - datetime.timedelta(minutes=59)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "59m")

    def test_exactly_an_hour_rolls_over(self):
        seen = (self.NOW - datetime.timedelta(hours=1)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "1h")

    def test_hours(self):
        seen = (self.NOW - datetime.timedelta(hours=4)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "4h")

    def test_just_under_a_day_stays_in_hours(self):
        seen = (self.NOW - datetime.timedelta(hours=23)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "23h")

    def test_exactly_a_day_rolls_over(self):
        seen = (self.NOW - datetime.timedelta(days=1)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "1d")

    def test_days(self):
        seen = (self.NOW - datetime.timedelta(days=6)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "6d")

    def test_a_naive_value_is_treated_as_utc(self):
        # Talk2M's dateTime.iso8601 carries no offset; datetime.datetime.isoformat()
        # on a naive datetime (what protocol.py's use_builtin_types=True hands
        # back) omits it too. fromisoformat() must not silently compare that
        # against a timezone-aware "now" and blow up or drift.
        seen = (self.NOW - datetime.timedelta(hours=4)).replace(tzinfo=None).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "4h")

    def test_a_future_value_does_not_go_negative(self):
        # Clock skew between this box and Talk2M is possible; a negative age
        # would be a worse answer than clamping at zero.
        seen = (self.NOW + datetime.timedelta(minutes=5)).isoformat()
        self.assertEqual(cli.format_last_seen(seen, now=self.NOW), "0s")

    def test_defaults_to_the_real_clock_when_now_is_not_given(self):
        seen = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.assertEqual(cli.format_last_seen(seen), "0s")


class ConnectedStatsBackend(FakeBackend):
    """A tunnel that is already up, with a fixed clock so stats() is exact."""

    def __init__(self):
        super().__init__(clock=lambda: 1000.0)

    def status(self):
        return dict(super().status(), state="connected",
                    device={"name": "MACHINE-042", "id": 42},
                    gateway="10.219.12.30", ifname="tap0",
                    routes=["192.168.1.50/32"])


class ConnectedStatsBackendNoRtt(ConnectedStatsBackend):
    """A tunnel that is up, but the ping probe never came back at all --

    no `ping` binary, no permission to raise a raw socket, or the Ewon gateway
    simply not answering ICMP. rtt and loss are both None: not a hypothetical,
    just the common case that the fixed-clock ConnectedStatsBackend never
    exercises because it always fakes a reading.
    """

    def stats(self):
        sample = super().stats()
        sample["rtt"] = None
        sample["loss"] = None
        return sample


class ConnectedStatsBackendTotalLoss(ConnectedStatsBackend):
    """A tunnel that is up and the gateway is reachable, but every echo was

    dropped -- what stats.parse_ping() actually returns for a `ping` run that
    ends "100% packet loss": no rtt line is printed for a probe with zero
    replies, so rtt is None while loss is 100.0. This is arguably the most
    useful thing --stats can report.
    """

    def stats(self):
        sample = super().stats()
        sample["rtt"] = None
        sample["loss"] = 100.0
        return sample


class StatusStatsTests(unittest.TestCase):
    def _run(self, backend, argv_tail):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "make_backend", return_value=backend), \
             redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "status"] + list(argv_tail))
        return code, out.getvalue(), err.getvalue()

    def test_stats_is_off_by_default(self):
        _code, out, _err = self._run(ConnectedStatsBackend(), [])
        self.assertNotIn("traffic", out)
        self.assertNotIn("latency", out)

    def test_stats_adds_nothing_when_idle(self):
        code, out, _err = self._run(FakeBackend(), ["--stats"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "idle")

    def test_stats_prints_the_traffic_line_when_connected(self):
        _code, out, _err = self._run(ConnectedStatsBackend(), ["--stats"])
        lines = out.splitlines()
        self.assertIn("connected to MACHINE-042 via 10.219.12.30 dev tap0", lines)
        self.assertIn("  traffic  in 4.0 KiB (-)  out 1.0 KiB (-)", lines)

    def test_a_fresh_sampler_renders_the_missing_baseline_rate_as_a_dash_not_zero(self):
        # The first stats() call after connecting has totals but no elapsed
        # baseline to difference a rate from -- exactly what a single
        # `status --stats` invocation hits, since it builds a fresh backend.
        _code, out, _err = self._run(ConnectedStatsBackend(), ["--stats"])
        traffic_line = [l for l in out.splitlines() if "traffic" in l][0]
        self.assertIn("(-)", traffic_line)
        self.assertNotIn("0 B/s", traffic_line)
        self.assertNotIn("0.0 B/s", traffic_line)

    def test_stats_prints_latency_when_measured(self):
        _code, out, _err = self._run(ConnectedStatsBackend(), ["--stats"])
        self.assertIn("  latency  38.5 ms  loss 0.0%", out.splitlines())

    def test_stats_with_no_rtt_reading_still_prints_traffic_and_exits_zero(self):
        # No ping binary, no permission, or a gateway that never answers ICMP
        # at all -- rtt and loss both come back None. That must not crash
        # "%.1f" % None, and the traffic line -- which was measured fine --
        # must still be there.
        code, out, _err = self._run(ConnectedStatsBackendNoRtt(), ["--stats"])
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertIn("  traffic  in 4.0 KiB (-)  out 1.0 KiB (-)", lines)
        self.assertFalse(any("latency" in line for line in lines))

    def test_stats_reports_total_loss_even_without_an_rtt_reading(self):
        # A reachable-but-silent gateway: ping's own output has a loss
        # percentage but no rtt line, because zero packets came back to time.
        # "100% loss" is exactly the diagnosis --stats is run to get, so it
        # must survive to the printout even though rtt is None.
        code, out, _err = self._run(ConnectedStatsBackendTotalLoss(), ["--stats"])
        self.assertEqual(code, 0)
        self.assertIn("  latency  - ms  loss 100.0%", out.splitlines())


class DisconnectTests(unittest.TestCase):
    def test_disconnect_exits_zero_and_calls_through(self):
        # This FakeBackend is never connected, so there is nothing to disconnect --
        # the message must say so plainly rather than claiming an action that
        # never happened.
        calls = []

        class RecordingBackend(FakeBackend):
            def disconnect(self):
                calls.append(True)
                super().disconnect()

        with mock.patch.object(cli, "make_backend",
                              lambda name, server, socket_path=None, service_up=None:
                              RecordingBackend()):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                                 "--password", "p", "disconnect"])
        self.assertEqual(code, 0)
        self.assertIn("nothing to disconnect", err.getvalue())
        self.assertTrue(calls, "cmd_disconnect did not call backend.disconnect()")

    def test_disconnect_reports_what_actually_happened(self):
        class ConnectedBackend(FakeBackend):
            def status(self):
                return dict(super().status(), state="connected")

        with mock.patch.object(cli, "make_backend",
                              lambda name, server, socket_path=None, service_up=None:
                              ConnectedBackend()):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                                 "--password", "p", "disconnect"])
        self.assertEqual(code, 0)
        self.assertIn("disconnected", err.getvalue())
        self.assertNotIn("nothing to disconnect", err.getvalue())


class BackendSelectionTests(unittest.TestCase):
    def test_auto_uses_the_service_when_one_is_reachable(self):
        with mock.patch.object(cli, "service_available", return_value=True), \
             mock.patch.object(cli, "ServiceBackend") as service:
            backend = cli.make_backend("auto", None, "/run/catchfree/sock")
        service.assert_called_once_with("/run/catchfree/sock")
        self.assertIs(backend, service.return_value)

    def test_auto_falls_back_to_direct_when_no_service(self):
        from catchfree.backend import DirectBackend
        with mock.patch.object(cli, "service_available", return_value=False):
            self.assertIsInstance(cli.make_backend("auto", None, "/nope"), DirectBackend)

    def test_service_is_not_silently_downgraded(self):
        # Asking for the service and getting root-requiring direct instead would be
        # a surprising escalation.
        with mock.patch.object(cli, "service_available", return_value=False), \
             mock.patch.object(cli, "ServiceBackend") as service:
            cli.make_backend("service", None, "/nope")
        service.assert_called_once_with("/nope")

    def test_forcing_direct_while_a_service_runs_warns(self):
        # Two concurrent Talk2M logins on one account is untested against a live
        # session quota; it must not happen silently.
        err = io.StringIO()
        with mock.patch.object(cli, "service_available", return_value=True), \
             redirect_stderr(err):
            cli.make_backend("direct", None, "/run/catchfree/sock")
        self.assertIn("warning", err.getvalue())
        self.assertIn("second", err.getvalue().lower())

    def test_fake_never_consults_the_socket(self):
        with mock.patch.object(cli, "service_available",
                               side_effect=AssertionError("should not be called")):
            cli.make_backend("fake", None, "/run/catchfree/sock")


class RootRequirementTests(unittest.TestCase):
    def _connect_args(self, backend):
        return ["--backend", backend, "--account", "A", "--user", "u",
                "--password", "p", "connect", "MACHINE-042"]

    def test_connect_through_the_service_does_not_need_root(self):
        with mock.patch.object(cli, "is_admin", return_value=False), \
             mock.patch.object(cli, "make_backend", return_value=DroppingBackend()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._connect_args("service"))
        self.assertEqual(code, 1, "should reach the tunnel, not the root check")

    def test_connect_direct_still_needs_root(self):
        with mock.patch.object(cli, "is_admin", return_value=False), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                cli.main(self._connect_args("direct"))
        self.assertEqual(caught.exception.code, 2)

    def test_auto_needs_no_root_when_a_service_is_reachable(self):
        with mock.patch.object(cli, "is_admin", return_value=False), \
             mock.patch.object(cli, "service_available", return_value=True), \
             mock.patch.object(cli, "make_backend", return_value=DroppingBackend()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._connect_args("auto"))
        self.assertEqual(code, 1, "should reach the tunnel, not the root check")

    def test_auto_needs_root_when_no_service_is_reachable(self):
        with mock.patch.object(cli, "is_admin", return_value=False), \
             mock.patch.object(cli, "service_available", return_value=False), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                cli.main(self._connect_args("auto"))
        self.assertEqual(caught.exception.code, 2)

    def test_auto_names_the_group_fix_when_the_socket_denies_us(self):
        # service_available collapses "denied" (the service is up, this user
        # just is not in the group yet) and "down" (nobody home) to the same
        # False. The gate must tell them apart rather than sending a user who
        # only needs to log back in off to start a service that is already
        # running.
        err = io.StringIO()
        with mock.patch.object(cli, "is_admin", return_value=False), \
             mock.patch.object(cli, "service_available", return_value=False), \
             mock.patch.object(cli, "service_probe", return_value="denied"), \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                cli.main(self._connect_args("auto"))
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("catchfree group", err.getvalue())

    def test_auto_still_says_start_it_when_the_socket_is_simply_down(self):
        err = io.StringIO()
        with mock.patch.object(cli, "is_admin", return_value=False), \
             mock.patch.object(cli, "service_available", return_value=False), \
             mock.patch.object(cli, "service_probe", return_value="down"), \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                cli.main(self._connect_args("auto"))
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("start it", err.getvalue())

    def test_auto_with_root_and_no_service_runs_in_process(self):
        with mock.patch.object(cli, "is_admin", return_value=True), \
             mock.patch.object(cli, "service_available", return_value=False), \
             mock.patch.object(cli, "make_backend", return_value=DroppingBackend()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._connect_args("auto"))
        self.assertEqual(code, 1)

    def test_the_service_is_probed_once_per_invocation(self):
        # Two probes can disagree, and the disagreement puts a non-root user into
        # an in-process tunnel attempt.
        with mock.patch.object(cli, "is_admin", return_value=True), \
             mock.patch.object(cli, "service_available", return_value=True) as probe, \
             mock.patch.object(cli, "make_backend", return_value=DroppingBackend()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(self._connect_args("auto"))
        self.assertLessEqual(probe.call_count, 1,
                             "the service was probed %d times" % probe.call_count)

    def test_make_backend_does_not_probe_when_told(self):
        with mock.patch.object(cli, "service_available") as probe:
            cli.make_backend("auto", None, "/run/catchfree/sock", service_up=True)
        probe.assert_not_called()


class ReleaseVersusLogoutTests(unittest.TestCase):
    def test_a_read_only_command_does_not_end_a_service_session(self):
        # The daemon's session outlives the command; only logout ends it.
        released = []

        class Watcher(FakeBackend):
            def logout(self):
                released.append("logout")
                super().logout()

            def release(self):
                released.append("release")

        with mock.patch.object(cli, "make_backend", return_value=Watcher()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                      "--password", "p", "list"])
        self.assertEqual(released, ["release"], "a read-only command logged out")

    def test_the_logout_subcommand_ends_the_session(self):
        released = []

        class Watcher(FakeBackend):
            def logout(self):
                released.append("logout")
                super().logout()

            def release(self):
                released.append("release")

        with mock.patch.object(cli, "make_backend", return_value=Watcher()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "logout"])
        self.assertEqual(code, 0)
        self.assertIn("logout", released)


class WebSubcommandTests(unittest.TestCase):
    """`catchfree web`: backend selection and no browser. Credential
    resolution and the auto-login it feeds have their own class below
    (WebCredentialTests); every scenario here still runs with none, via
    `_argv`'s `--credentials /nonexistent/catchfree.json` and no
    --account/--user/--password, so a leftover CATCHFREE_* in whoever runs
    this suite cannot change what these particular tests are checking.

    web_server.run() is mocked in every scenario here -- it serves HTTP until
    the last tab closes, which a test suite has no business waiting for, and
    it opens a browser, which a test suite has no business doing at all. What
    is under test is cmd_web's own logic on the way in and on the way out;
    the server itself has its own file (tests/test_web_server.py), where it
    is started for real.

    cmd_web_foreground (which every test here reaches, via --foreground; see
    _argv) genuinely calls urlfile.find_running() -- unmocked -- to refuse a
    second server, so XDG_RUNTIME_DIR is pointed at a fresh, throwaway
    tempdir for the whole class: without it, these tests would read (and,
    depending on timing, race) whatever real `catchfree web` a person running
    this suite happens to have up.
    """

    def setUp(self):
        self._runtime_dir = tempfile.mkdtemp(prefix="catchfree-cli-tests-")
        self.addCleanup(shutil.rmtree, self._runtime_dir, ignore_errors=True)
        patcher = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self._runtime_dir})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _argv(self, global_args=(), sub_args=()):
        # No --account/--user/--password anywhere, and --credentials points
        # at a file that cannot exist: proves the web subcommand needs none
        # of that, unlike every other subcommand. global_args (e.g.
        # --backend) belong before the "web" token, sub_args (e.g.
        # --no-browser) after it -- argparse subparsers do not accept the
        # reverse.
        #
        # --foreground is always included: every test in this class and in
        # WebCredentialTests below is testing cmd_web_foreground's own logic
        # against a mocked web_server.run(), the same way this whole project
        # unit-tests --daemon's refusals without ever forking (see
        # WebDaemonModeTests) -- the real, no-flags-at-all default forks for
        # real and is only exercised end to end, with a real subprocess, in
        # tests/test_web_daemon.py.
        return ["--credentials", "/nonexistent/catchfree.json", *global_args,
               "web", "--foreground", *sub_args]

    def test_web_is_registered_with_its_flag(self):
        args = cli.build_parser().parse_args(["web", "--no-browser"])
        self.assertEqual(args.cmd, "web")
        self.assertTrue(args.no_browser)
        self.assertFalse(cli.build_parser().parse_args(["web"]).no_browser)

    def test_foreground_open_and_stop_are_registered_and_default_to_false(self):
        args = cli.build_parser().parse_args(["web"])
        self.assertFalse(args.foreground)
        self.assertFalse(args.open)
        self.assertFalse(args.stop)

    def test_there_is_no_daemon_flag_any_more(self):
        # Clean break: no alias, no silent acceptance.
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                cli.build_parser().parse_args(["web", "--daemon"])

    def test_backend_direct_is_refused_outright(self):
        err = io.StringIO()
        with mock.patch.object(web_server, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(self._argv(global_args=["--backend", "direct"]))
        self.assertEqual(code, 1)
        self.assertIn("privileged", err.getvalue())
        run.assert_not_called()

    def test_service_backend_used_when_reachable(self):
        # An explicit --socket, not the default: CATCHFREE_SOCKET may be set
        # in whoever's environment runs this, and the assertion below has to
        # compare against a value nothing but this test controls.
        with mock.patch.object(cli, "service_probe", return_value="up"), \
             mock.patch.object(cli, "ServiceBackend") as service, \
             mock.patch.object(web_server, "run", return_value=0) as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(global_args=["--socket", "/test/catchfree.sock"]))
        self.assertEqual(code, 0)
        service.assert_called_once_with("/test/catchfree.sock")
        run.assert_called_once()
        self.assertIs(run.call_args.args[0], service.return_value)

    def test_service_denied_names_the_group_fix(self):
        err = io.StringIO()
        with mock.patch.object(cli, "service_probe", return_value="denied"), \
             mock.patch.object(web_server, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("catchfree group", err.getvalue())
        run.assert_not_called()

    def test_service_down_names_the_start_fix(self):
        err = io.StringIO()
        with mock.patch.object(cli, "service_probe", return_value="down"), \
             mock.patch.object(web_server, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("start it", err.getvalue())
        self.assertIn("systemctl start catchfreed", err.getvalue())
        run.assert_not_called()

    def test_backend_fake_never_consults_the_socket(self):
        with mock.patch.object(cli, "service_probe",
                               side_effect=AssertionError("fake must not probe the socket")), \
             mock.patch.object(web_server, "run", return_value=0) as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(global_args=["--backend", "fake"]))
        self.assertEqual(code, 0)
        self.assertIsInstance(run.call_args.args[0], FakeBackend)

    def test_backend_fake_is_pre_logged_in_so_the_bridge_reports_loggedIn(self):
        # cmd_web logs the fake backend in itself before the page opens
        # (FakeBackend accepts any credentials, so its login screen has no
        # right answer). A Bridge built over the SAME backend -- exactly what
        # the server does with the object handed to it -- must discover that
        # without having been told.
        #
        # The snapshot has to be taken from INSIDE the mocked run(), while it
        # is still standing in for the server's lifetime: cmd_web's own
        # `finally: backend.release()` logs the fake backend back out the
        # moment run() returns, same as it would on a real shutdown.
        from catchfree.bridge import Bridge

        captured = {}

        def fake_run(backend, **kw):
            captured["snapshot"] = Bridge(backend).snapshot()
            return 0

        with mock.patch.object(web_server, "run", side_effect=fake_run), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(global_args=["--backend", "fake"]))
        self.assertEqual(code, 0)
        self.assertTrue(captured["snapshot"]["loggedIn"])
        self.assertGreater(captured["snapshot"]["deviceCount"], 0)

    def test_no_browser_is_passed_through(self):
        with mock.patch.object(web_server, "run", return_value=0) as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(self._argv(global_args=["--backend", "fake"],
                                sub_args=["--no-browser"]))
        self.assertIs(run.call_args.kwargs["open_browser"], False)

        with mock.patch.object(web_server, "run", return_value=0) as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(self._argv(global_args=["--backend", "fake"]))
        self.assertIs(run.call_args.kwargs["open_browser"], True)

    def test_the_backend_is_released_after_a_clean_shutdown(self):
        tracking = FakeBackend()
        released = []
        tracking.release = lambda: released.append(True)
        with mock.patch.object(cli, "FakeBackend", return_value=tracking), \
             mock.patch.object(web_server, "run", return_value=0) as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(self._argv(global_args=["--backend", "fake"]))
        run.assert_called_once()
        self.assertEqual(released, [True])

    def test_the_backend_is_released_even_when_the_server_fails_to_start(self):
        tracking = FakeBackend()
        released = []
        tracking.release = lambda: released.append(True)
        with mock.patch.object(cli, "FakeBackend", return_value=tracking), \
             mock.patch.object(web_server, "run", side_effect=OSError("cannot bind")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(OSError):
                cli.main(self._argv(global_args=["--backend", "fake"]))
        self.assertEqual(released, [True])


class WebCredentialTests(unittest.TestCase):
    """cmd_web's credential resolution: the same load_credentials()/
    resolve_credentials() every other subcommand goes through (CLAUDE.md's
    "why do I need to log in to the GUI if I have a ~/.catchfree.json"),
    wired to web_server.run()'s account/user/password parameters instead of
    to an immediate backend.login() the way main() does for every other
    subcommand.

    web_server.run() is mocked throughout, exactly like WebSubcommandTests
    above: what is under test is what cmd_web resolves and passes on, never
    the auto-login itself. That runs for real, against a real server, in
    tests/test_web_server.py's AutoLoginTests -- including the one that
    greps every HTTP response for a planted password, which is the test
    that actually matters for CLAUDE.md's "never put credentials in the
    transcript" rule; this file only has to prove the right three strings
    reach web_server.run()'s keyword arguments.

    Every argv below carries --foreground, for the same reason
    WebSubcommandTests' _argv does (see its docstring): that is the shape
    whose logic is unit-testable against a mocked web_server.run(). It also
    genuinely calls urlfile.find_running() to refuse a second server, so
    _run_web mocks that too, return_value=None -- a plain env-var isolation
    would not survive the `mock.patch.dict(os.environ, {}, clear=True)`
    several of these tests already use to pin down credential resolution,
    which would strip an XDG_RUNTIME_DIR override right back out.
    """

    def _credentials_file(self, account, user, password, mode=0o600):
        fh = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump({"account": account, "user": user, "password": password}, fh)
        fh.close()
        os.chmod(fh.name, mode)
        self.addCleanup(os.unlink, fh.name)
        return fh.name

    def _run_web(self, argv, backend_up=True):
        """cli.main() with web_server.run() intercepted and the service
        probe stubbed "up" -- ServiceBackend itself is mocked too, so this
        never touches a socket, root, or a daemon. urlfile.find_running() is
        stubbed "nothing running" so cmd_web_foreground's own refusal never
        fires here -- see the class docstring for why that is a mock and not
        an isolated XDG_RUNTIME_DIR.
        """
        with mock.patch.object(cli, "service_probe",
                               return_value="up" if backend_up else "down"), \
             mock.patch.object(cli, "ServiceBackend"), \
             mock.patch("catchfree.web.urlfile.find_running", return_value=None), \
             mock.patch.object(web_server, "run", return_value=0) as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(argv)
        return code, run, err.getvalue()

    def test_a_stored_credentials_file_reaches_web_server_run(self):
        path = self._credentials_file("Acme", "bob", "distinctive-pw-1")
        with mock.patch.dict(os.environ, {}, clear=True):
            code, run, _err = self._run_web(
                ["--credentials", path, "web", "--foreground", "--no-browser"])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["account"], "Acme")
        self.assertEqual(run.call_args.kwargs["user"], "bob")
        self.assertEqual(run.call_args.kwargs["password"], "distinctive-pw-1")

    def test_explicit_flags_beat_the_stored_file_for_the_web_too(self):
        path = self._credentials_file("Stored", "stored-user", "stored-pw")
        with mock.patch.dict(os.environ, {}, clear=True):
            code, run, _err = self._run_web(
                ["--credentials", path, "--account", "Explicit",
                 "web", "--foreground", "--no-browser"])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["account"], "Explicit")
        self.assertEqual(run.call_args.kwargs["user"], "stored-user")
        self.assertEqual(run.call_args.kwargs["password"], "stored-pw")

    def test_env_vars_resolve_for_the_web_too(self):
        with mock.patch.dict(os.environ, {
                "CATCHFREE_ACCOUNT": "EnvAcme", "CATCHFREE_USER": "envbob",
                "CATCHFREE_PASSWORD": "env-pw"}, clear=True):
            code, run, _err = self._run_web(
                ["--credentials", "/nonexistent/catchfree.json",
                 "web", "--foreground", "--no-browser"])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["account"], "EnvAcme")
        self.assertEqual(run.call_args.kwargs["user"], "envbob")
        self.assertEqual(run.call_args.kwargs["password"], "env-pw")

    def test_no_credentials_anywhere_passes_none_through(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            code, run, _err = self._run_web(
                ["--credentials", "/nonexistent/catchfree.json",
                 "web", "--foreground", "--no-browser"])
        self.assertEqual(code, 0)
        self.assertIsNone(run.call_args.kwargs["account"])
        self.assertIsNone(run.call_args.kwargs["user"])
        self.assertIsNone(run.call_args.kwargs["password"])

    def test_the_file_permission_warning_still_fires_for_the_web(self):
        path = self._credentials_file("Acme", "bob", "pw", mode=0o644)
        with mock.patch.dict(os.environ, {}, clear=True):
            _code, _run, err = self._run_web(
                ["--credentials", path, "web", "--foreground", "--no-browser"])
        self.assertIn("readable by other users", err)

    def test_sms_flags_reach_web_server_run(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            code, run, _err = self._run_web([
                "--credentials", "/nonexistent/catchfree.json",
                "--account", "A", "--user", "u", "--password", "p",
                "--sms-code", "123456", "--send-sms", "web", "--foreground", "--no-browser"])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["sms_code"], "123456")
        self.assertTrue(run.call_args.kwargs["send_sms"])

    def test_fake_backend_still_pre_logs_in_regardless_of_stored_credentials(self):
        # --backend fake keeps demoing on its own canned identity even when a
        # credentials file exists (e.g. a developer's own ~/.catchfree.json
        # on the box running the demo) -- see cmd_web's own comment on why
        # passing those resolved credentials through to web_server.run()
        # anyway is still safe: FakeBackend never calls Talk2M, so the only
        # effect is which name ends up on the same canned fleet, and it is
        # what lets AutoLoginTests exercise this exact path without a daemon.
        path = self._credentials_file("Acme", "bob", "distinctive-pw-2")
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch("catchfree.web.urlfile.find_running", return_value=None), \
             mock.patch.object(web_server, "run", return_value=0) as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["--credentials", path, "--backend", "fake",
                             "web", "--foreground", "--no-browser"])
        self.assertEqual(code, 0)
        self.assertIsInstance(run.call_args.args[0], FakeBackend)
        self.assertEqual(run.call_args.kwargs["account"], "Acme")
        self.assertEqual(run.call_args.kwargs["password"], "distinctive-pw-2")


class WebDaemonModeTests(unittest.TestCase):
    """The default (backgrounded)/--foreground/--open/--stop wiring in cli.py.

    Real fork()/setsid()/SIGTERM against a real subprocess is covered end to
    end in tests/test_web_daemon.py; this file mocks catchfree.web.urlfile
    (and os.fork/os.kill/webbrowser.open where a scenario needs them) so it
    can check cmd_web's own logic -- the refusals, the messages, what talks
    to what -- the same way WebSubcommandTests above does for --foreground,
    without ever actually forking, signalling a process or touching a
    filesystem.
    """

    def _argv(self, sub_args):
        return ["--credentials", "/nonexistent/catchfree.json", "web", *sub_args]

    def test_the_three_flags_are_registered_and_default_to_false(self):
        args = cli.build_parser().parse_args(["web"])
        self.assertFalse(args.foreground)
        self.assertFalse(args.open)
        self.assertFalse(args.stop)

    def test_foreground_open_and_stop_are_mutually_exclusive(self):
        parser = cli.build_parser()
        for combo in (["--foreground", "--open"], ["--foreground", "--stop"],
                     ["--open", "--stop"], ["--foreground", "--open", "--stop"]):
            with self.assertRaises(SystemExit):
                with redirect_stderr(io.StringIO()):
                    parser.parse_args(["web", *combo])

    def test_foreground_and_no_browser_may_be_combined(self):
        args = cli.build_parser().parse_args(["web", "--foreground", "--no-browser"])
        self.assertTrue(args.foreground)
        self.assertTrue(args.no_browser)

    # -- the default (no mode flag): refused before anything is forked ------

    def test_background_refuses_when_a_server_is_already_published(self):
        with mock.patch("catchfree.web.urlfile.find_running",
                        return_value={"origin": "http://127.0.0.1:4242",
                                      "token": "t", "pid": 4242}), \
             mock.patch.object(cli.os, "fork",
                               side_effect=AssertionError("must not fork")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(self._argv(["--no-browser"]))
        self.assertEqual(code, 1)
        self.assertIn("already running", err.getvalue())
        self.assertIn("127.0.0.1:4242", err.getvalue())
        self.assertIn("--stop", err.getvalue())

    def test_background_refuses_the_same_way_the_foreground_path_does(self):
        # _resolve_web_backend's refusals (--backend direct here) are shared
        # code; this just proves the background default actually reaches it,
        # and before any fork.
        with mock.patch("catchfree.web.urlfile.find_running", return_value=None), \
             mock.patch.object(cli.os, "fork",
                               side_effect=AssertionError("must not fork")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent/catchfree.json",
                             "--backend", "direct", "web"])
        self.assertEqual(code, 1)
        self.assertIn("privileged", err.getvalue())

    def test_background_refuses_outright_with_no_fork_on_the_platform(self):
        # cmd_web_background's own platform gate (`hasattr(os, "fork")`),
        # forced False without touching the real os.fork -- this process's
        # test runner, and every other test in it, still needs a working one.
        real_hasattr = cli.hasattr if hasattr(cli, "hasattr") else hasattr

        def no_fork(obj, name):
            if obj is cli.os and name == "fork":
                return False
            return real_hasattr(obj, name)

        with mock.patch("catchfree.web.urlfile.find_running", return_value=None), \
             mock.patch.object(cli, "hasattr", no_fork, create=True), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(self._argv(["--no-browser"]))
        self.assertEqual(code, 1)
        self.assertIn("fork", err.getvalue())
        self.assertIn("--foreground", err.getvalue())

    # -- --foreground: refused up front too, same as the background default -

    def test_foreground_refuses_when_a_server_is_already_published(self):
        with mock.patch("catchfree.web.urlfile.find_running",
                        return_value={"origin": "http://127.0.0.1:4242",
                                      "token": "t", "pid": 4242}), \
             mock.patch.object(web_server, "run",
                               side_effect=AssertionError("must not serve")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(self._argv(["--foreground", "--no-browser"]))
        self.assertEqual(code, 1)
        self.assertIn("already running", err.getvalue())
        self.assertIn("127.0.0.1:4242", err.getvalue())
        self.assertIn("--stop", err.getvalue())

    def test_foreground_registers_itself_so_open_and_stop_can_find_it(self):
        # cmd_web_foreground passes _register_running as web_server.run()'s
        # `ready` hook -- exactly what the background child does (see
        # _web_child) -- rather than never publishing at all, which is what
        # made an attached `catchfree web` invisible to another terminal's
        # --open/--stop before this task.
        with mock.patch("catchfree.web.urlfile.find_running", return_value=None), \
             mock.patch.object(web_server, "run", return_value=0) as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(self._argv(["--foreground", "--no-browser"]))
        self.assertIs(run.call_args.kwargs["ready"], cli._register_running)

    # -- --open ---------------------------------------------------------

    def test_open_says_so_and_starts_nothing_when_no_server_is_published(self):
        with mock.patch("catchfree.web.urlfile.find_running", return_value=None), \
             mock.patch.object(cli, "webbrowser") as browser, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(self._argv(["--open"]))
        self.assertEqual(code, 1)
        self.assertIn("no catchfree web is running", err.getvalue())
        self.assertIn("start one: catchfree web", err.getvalue())
        browser.open.assert_not_called()

    def test_open_opens_the_browser_at_the_published_url(self):
        with mock.patch("catchfree.web.urlfile.find_running",
                        return_value={"origin": "http://127.0.0.1:9", "token": "tok9",
                                      "pid": 1}), \
             mock.patch.object(cli, "webbrowser") as browser, \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(["--open"]))
        self.assertEqual(code, 0)
        browser.open.assert_called_once_with("http://127.0.0.1:9/?t=tok9")
        self.assertIn("http://127.0.0.1:9", out.getvalue())

    def test_open_no_browser_prints_the_url_without_opening_one(self):
        with mock.patch("catchfree.web.urlfile.find_running",
                        return_value={"origin": "http://127.0.0.1:9", "token": "tok9",
                                      "pid": 1}), \
             mock.patch.object(cli, "webbrowser") as browser, \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(["--open", "--no-browser"]))
        self.assertEqual(code, 0)
        browser.open.assert_not_called()
        self.assertIn("http://127.0.0.1:9", out.getvalue())

    # -- --stop ---------------------------------------------------------

    def test_stop_says_nothing_running_when_nothing_is_published(self):
        with mock.patch("catchfree.web.urlfile.find_running", return_value=None), \
             mock.patch.object(cli.os, "kill",
                               side_effect=AssertionError("nothing to signal")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(self._argv(["--stop"]))
        self.assertEqual(code, 0)
        self.assertIn("no catchfree web is running", err.getvalue())

    def test_stop_signals_sigterm_and_confirms_once_the_pid_is_gone(self):
        kills = []

        def fake_kill(pid, sig):
            kills.append((pid, sig))
            if sig == 0 and len(kills) > 1:
                raise ProcessLookupError()

        with mock.patch("catchfree.web.urlfile.find_running",
                        return_value={"origin": "http://127.0.0.1:9", "token": "t",
                                      "pid": 4242}), \
             mock.patch("catchfree.web.urlfile.remove") as remove, \
             mock.patch.object(cli.os, "kill", side_effect=fake_kill), \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(["--stop"]))
        self.assertEqual(code, 0)
        self.assertIn("stopped", out.getvalue())
        self.assertEqual(kills[0], (4242, signal.SIGTERM))
        remove.assert_called_once()

    def test_stop_cleans_up_a_file_whose_pid_is_already_gone(self):
        with mock.patch("catchfree.web.urlfile.find_running",
                        return_value={"origin": "http://127.0.0.1:9", "token": "t",
                                      "pid": 4242}), \
             mock.patch("catchfree.web.urlfile.remove") as remove, \
             mock.patch.object(cli.os, "kill", side_effect=ProcessLookupError), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(self._argv(["--stop"]))
        self.assertEqual(code, 0)
        self.assertIn("no catchfree web is running", err.getvalue())
        remove.assert_called_once()


class ImportBoundaryTests(unittest.TestCase):
    """The CLI must stay importable with no third-party package installed anywhere."""

    def test_cli_imports_without_any_third_party_module(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))
        result = subprocess.run(
            [sys.executable, "-c", "import catchfree.cli"],
            cwd=repo_root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_the_web_imports_without_any_third_party_module_either(self):
        # The GUI used to be the one part of this project allowed a
        # third-party import. It is not any more: the whole front end is
        # stdlib, which is what this proves on a machine that has no
        # pywebview, no GTK and no webview of any kind installed.
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))
        result = subprocess.run(
            [sys.executable, "-c",
             "import catchfree.web.server, catchfree.bridge"],
            cwd=repo_root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()


class TableFitsTheTerminalTests(unittest.TestCase):
    """A table wider than the terminal wraps, and a wrapped row looks exactly
    like a misaligned one -- the complaint the measured layout was meant to
    end. Eight columns do not fit 80 characters, so it shrinks what can be
    shrunk and then drops whole columns in a stated order."""

    HEADER = ("id", "name", "vpn ip", "lan", "firmware", "status", "last seen", "held by")
    ROWS = [
        (4211, "VerlinAtelierNord", "10.219.12.148", "10.28.70.0/24",
         "14.6s1", "online", "3 minutes ago", "you"),
        (4098, "Boulangerie Prevot Ostiches", "-", "192.168.111.0/24",
         "!13.2s0", "offline", "6 days ago", "Jan Peeters"),
    ]

    def render(self, width):
        err = io.StringIO()
        with redirect_stderr(err):
            lines = list(cli.format_table(self.HEADER, self.ROWS, right={0},
                                          width=width, elastic=(1, 7),
                                          expendable=(2, 4, 7, 6)))
        return lines, err.getvalue()

    def test_it_fits_every_width(self):
        for width in (120, 100, 90, 80, 70, 60):
            lines, _ = self.render(width)
            self.assertLessEqual(max(len(l) for l in lines), width,
                                 "overflowed at %d columns" % width)

    def test_nothing_is_dropped_while_shrinking_still_fits(self):
        # Dropping a column that a few characters off a long name would have
        # saved throws away data for nothing.
        lines, note = self.render(100)
        self.assertEqual(note, "")
        self.assertIn("held by", lines[0])

    def test_a_hidden_column_is_announced(self):
        _lines, note = self.render(60)
        self.assertIn("hidden", note)
        self.assertIn("vpn ip", note)

    def test_the_note_goes_to_stderr_so_stdout_stays_parseable(self):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            list(cli.format_table(self.HEADER, self.ROWS, right={0}, width=60,
                                  elastic=(1, 7), expendable=(2, 4, 7, 6)))
        self.assertEqual(out.getvalue(), "")
        self.assertIn("hidden", err.getvalue())

    def test_name_and_status_and_lan_are_never_dropped(self):
        lines, _ = self.render(40)
        self.assertIn("name", lines[0])
        self.assertIn("status", lines[0])
        self.assertIn("lan", lines[0])

    def test_a_shortened_value_is_visibly_shortened(self):
        lines, _ = self.render(60)
        self.assertTrue(any("\u2026" in line for line in lines),
                        "a cut value must not look like a short one")

    def test_a_pipe_is_never_truncated(self):
        # width=None is what table_width() returns when stdout is not a tty.
        lines = list(cli.format_table(self.HEADER, self.ROWS, right={0},
                                      width=None, elastic=(1, 7),
                                      expendable=(2, 4, 7, 6)))
        joined = "\n".join(lines)
        self.assertIn("Boulangerie Prevot Ostiches", joined)
        self.assertIn("10.219.12.148", joined)
        self.assertNotIn("\u2026", joined)


class CellFlatteningTests(unittest.TestCase):
    """A cell has to draw at the width it was measured at.

    Device names are free text, often pasted from a spreadsheet, so a tab or
    a newline in one is ordinary. Measuring with len() and then letting the
    terminal expand a tab, or split the row on a newline, undoes the whole
    point of laying the table out to fit.
    """

    def test_a_tab_becomes_a_space(self):
        self.assertEqual(cli._cell("Atelier\tDupont"), "Atelier Dupont")

    def test_a_newline_becomes_a_space(self):
        self.assertEqual(cli._cell("Atelier\nDupont"), "Atelier Dupont")

    def test_a_carriage_return_becomes_a_space(self):
        self.assertEqual(cli._cell("Depot\rX"), "Depot X")

    def test_runs_of_whitespace_collapse_and_ends_are_trimmed(self):
        self.assertEqual(cli._cell("  Garage   Simon  "), "Garage Simon")

    def test_accented_letters_are_left_alone(self):
        # One code point, one terminal cell: nothing to fix, and mangling
        # these would break Belgian and French site names for no reason.
        self.assertEqual(cli._cell("Boulangerie Prevot"), "Boulangerie Prevot")
        self.assertEqual(cli._cell(u"Boulangerie Pr\u00e9v\u00f4t"),
                         u"Boulangerie Pr\u00e9v\u00f4t")

    def test_none_is_still_a_dash(self):
        self.assertEqual(cli._cell(None), "-")

    def test_a_control_character_never_reaches_a_rendered_line(self):
        rows = [(1, "Atelier\tDupont\nSilly", "online"), (2, "Ath", "offline")]
        lines = list(cli.format_table(("id", "name", "status"), rows, right={0}))
        for line in lines:
            self.assertNotIn("\t", line)
            self.assertNotIn("\n", line)
            self.assertNotIn("\r", line)
        # and the layout survives: status starts at the same offset on both rows
        self.assertEqual(lines[1].index("online"), lines[2].index("offline"))


class FormatTableTests(unittest.TestCase):
    """The fleet table is laid out to fit its contents.

    It used to use fixed widths chosen by hand, so a value wider than its
    column -- a six-digit device id, a long site name -- pushed everything to
    its right along, and only on the rows that overflowed. That is what "the
    list is off by one sometimes" was.
    """

    HEADER = ("id", "name", "status")

    def test_every_column_starts_at_the_same_offset_on_every_row(self):
        rows = [(7, "HetAnker", "online"),
                (1288394, "A Very Long Customer Site Name", "offline"),
                (12, "Boulangerie", "online")]
        lines = list(cli.format_table(self.HEADER, rows, right={0}))
        # Column 1 begins one space after the widest id; column 2 one space
        # after the widest name. Derive both, then check every line agrees.
        id_width = len("1288394")
        name_width = len("A Very Long Customer Site Name")
        for line in lines:
            self.assertEqual(line[id_width], " ")
            self.assertEqual(line[id_width + 1 + name_width], " ")
            self.assertNotEqual(line[id_width + 1], " ", line)

    def test_numeric_ids_are_right_aligned(self):
        lines = list(cli.format_table(("id", "name"), [(7, "a"), (1288394, "b")],
                                      right={0}))
        self.assertTrue(lines[1].startswith("      7 "), lines[1])
        self.assertTrue(lines[2].startswith("1288394 "), lines[2])

    def test_the_header_widens_for_a_narrow_column(self):
        # "status" is wider than "on"; the header must not be truncated.
        lines = list(cli.format_table(("status", "x"), [("on", "1")]))
        self.assertTrue(lines[0].startswith("status "))
        self.assertTrue(lines[1].startswith("on     "))

    def test_no_line_has_trailing_whitespace(self):
        # Invisible until it lands in a diff or a paste.
        rows = [(1, "short", "on"), (2, "a much longer name", "off")]
        for line in cli.format_table(self.HEADER, rows, right={0}):
            self.assertEqual(line, line.rstrip(), repr(line))

    def test_none_renders_as_a_dash(self):
        lines = list(cli.format_table(("a", "b"), [(None, None)]))
        self.assertEqual(lines[1].split(), ["-", "-"])


class LogSubcommandTests(unittest.TestCase):
    """`catchfree log <device>` -- the read side, on stdout so it can be piped."""

    def test_the_subcommand_parses(self):
        args = cli.build_parser().parse_args(["log", "MACHINE-042", "--limit", "5"])
        self.assertEqual(args.cmd, "log")
        self.assertEqual(args.device, "MACHINE-042")
        self.assertEqual(args.limit, 5)

    def _run(self, backend, argv):
        out, err = io.StringIO(), io.StringIO()
        args = cli.build_parser().parse_args(["log"] + argv)
        with redirect_stdout(out), redirect_stderr(err):
            cli.cmd_device_log(backend, args)
        return out.getvalue(), err.getvalue()

    def test_it_prints_the_lines_it_was_given(self):
        backend = FakeBackend()
        backend.login("test-account", "test-user", "test-password")
        out, _err = self._run(backend, ["MACHINE-042"])
        # Newest first: Talk2M returns the block oldest-first, and the last
        # thing printed is what stays on screen, so the order is reversed on
        # the way out.
        expected = list(reversed(backend.device_log("MACHINE-042")["lines"]))
        # Compared whole, not line by line: one canned entry carries an embedded
        # newline (Talk2M log text is free-form), and it must print as it is
        # rather than being flattened or escaped on the way out.
        self.assertEqual(out, "".join(line + "\n" for line in expected))

    def test_an_empty_log_says_so_on_stderr_and_prints_nothing(self):
        class Empty(FakeBackend):
            def device_log(self, device_id, limit=50):
                block = super().device_log(device_id, limit=limit)
                return dict(block, lines=[])

        backend = Empty()
        backend.login("test-account", "test-user", "test-password")
        out, err = self._run(backend, ["MACHINE-042"])
        self.assertEqual(out, "")
        self.assertIn("no log entries", err)

    def test_more_data_is_mentioned_without_polluting_stdout(self):
        class Truncated(FakeBackend):
            def device_log(self, device_id, limit=50):
                return dict(super().device_log(device_id, limit=limit), moreData=True)

        backend = Truncated()
        backend.login("test-account", "test-user", "test-password")
        out, err = self._run(backend, ["MACHINE-042", "--limit", "1"])
        self.assertIn("more", err)
        for line in out.splitlines():
            self.assertNotIn("(more", line, "the note about truncation reached stdout")

    def test_the_limit_is_passed_through(self):
        seen = {}

        class Watching(FakeBackend):
            def device_log(self, device_id, limit=50):
                seen["limit"] = limit
                return super().device_log(device_id, limit=limit)

        backend = Watching()
        backend.login("test-account", "test-user", "test-password")
        self._run(backend, ["MACHINE-042", "--limit", "7"])
        self.assertEqual(seen["limit"], 7)


class NoteRecordingBackend(FakeBackend):
    """A connected fake that records every add_device_log the CLI makes."""

    def __init__(self, fail=False):
        super().__init__()
        self.writes = []
        self.fail = fail

    def status(self):
        return dict(super().status(), state="connected",
                    device={"id": 1, "name": "MACHINE-042"})

    def add_device_log(self, device_id, message, categories=()):
        self.writes.append((device_id, message, list(categories)))
        if self.fail:
            raise Talk2MError("Access denied.",
                              fault=describe_fault(1002, "AccessDenied"))
        return super().add_device_log(device_id, message, categories=categories)


class DisconnectNoteTests(unittest.TestCase):
    """`catchfree disconnect --note` -- the write, and every way it must not fire."""

    def _run(self, backend, argv=()):
        args = cli.build_parser().parse_args(["disconnect"] + list(argv))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            cli.cmd_disconnect(backend, args)
        return err.getvalue()

    def test_the_flags_parse(self):
        args = cli.build_parser().parse_args(
            ["disconnect", "--note", "replaced the PLC battery",
             "--category", "USERLOG", "--category", "ADMINLOG"])
        self.assertEqual(args.note, "replaced the PLC battery")
        self.assertEqual(args.category, ["USERLOG", "ADMINLOG"])

    def test_without_a_note_nothing_is_ever_written(self):
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        err = self._run(backend)
        self.assertIn("disconnected MACHINE-042", err)
        self.assertEqual(backend.writes, [],
                         "a plain disconnect wrote to the account's log")

    def test_a_note_is_written_exactly_once_after_the_teardown(self):
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        backend.connect("MACHINE-042")
        err = self._run(backend, ["--note", "replaced the PLC battery"])
        self.assertEqual(backend.writes, [(1, "replaced the PLC battery", [])])
        self.assertIn("disconnected MACHINE-042", err)
        self.assertIn("noted", err)

    def test_the_note_goes_to_the_device_the_status_named_before_the_teardown(self):
        # The status is read before disconnect() for the name; the same reading
        # is the only thing that still knows which device the note belongs to.
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        self._run(backend, ["--note", "note"])
        self.assertEqual(backend.writes[0][0], 1)

    def test_categories_are_forwarded(self):
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        self._run(backend, ["--note", "note", "--category", "USERLOG"])
        self.assertEqual(backend.writes[0][2], ["USERLOG"])

    def test_a_whitespace_only_note_writes_nothing(self):
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        self._run(backend, ["--note", "   \n "])
        self.assertEqual(backend.writes, [])

    def test_a_failed_note_still_reports_the_disconnect_as_done(self):
        backend = NoteRecordingBackend(fail=True)
        backend.login("test-account", "test-user", "test-password")
        err = self._run(backend, ["--note", "replaced the PLC battery"])
        self.assertIn("disconnected MACHINE-042", err)
        self.assertIn("could not be saved", err)
        self.assertIn("replaced the PLC battery", err,
                      "the note text was lost with nowhere to read it back from")

    def test_a_failed_note_never_reads_as_a_failed_disconnect(self):
        backend = NoteRecordingBackend(fail=True)
        backend.login("test-account", "test-user", "test-password")
        backend.connect("MACHINE-042")
        err = self._run(backend, ["--note", "note"])
        self.assertNotIn("nothing to disconnect", err)
        # Both facts, in that order: the tunnel is down, the note is not saved.
        self.assertLess(err.index("disconnected MACHINE-042"), err.index("could not be saved"))

    def test_a_note_with_nothing_connected_is_reported_not_silently_dropped(self):
        backend = FakeBackend()
        backend.login("test-account", "test-user", "test-password")
        err = self._run(backend, ["--note", "replaced the PLC battery"])
        self.assertIn("nothing to disconnect", err)
        self.assertIn("could not be saved", err)
        self.assertIn("replaced the PLC battery", err)

    def test_a_note_failure_does_not_take_the_command_down(self):
        # main() must exit 0: the disconnect -- the thing the command is for --
        # happened. A non-zero exit here would read as a failed teardown.
        class Failing(NoteRecordingBackend):
            def __init__(self):
                super().__init__(fail=True)

        with mock.patch.object(cli, "make_backend",
                              lambda name, server, socket_path=None, service_up=None:
                              Failing()):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                                 "--password", "p", "disconnect", "--note", "a note"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("could not be saved", err.getvalue())


class DeviceLogNoteTests(unittest.TestCase):
    """`catchfree log <device> --note` -- the standalone way to leave a note,
    without opening or dropping a tunnel first (see cmd_device_log).
    """

    def _run(self, backend, argv):
        out, err = io.StringIO(), io.StringIO()
        args = cli.build_parser().parse_args(["log"] + argv)
        with redirect_stdout(out), redirect_stderr(err):
            cli.cmd_device_log(backend, args)
        return out.getvalue(), err.getvalue()

    def test_the_flags_parse(self):
        args = cli.build_parser().parse_args(
            ["log", "MACHINE-042", "--note", "replaced the PLC battery",
             "--category", "USERLOG", "--category", "ADMINLOG"])
        self.assertEqual(args.note, "replaced the PLC battery")
        self.assertEqual(args.category, ["USERLOG", "ADMINLOG"])

    def test_a_note_is_written_exactly_once_without_touching_the_tunnel(self):
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        out, err = self._run(backend, ["MACHINE-042", "--note", "replaced the PLC battery"])
        self.assertEqual(backend.writes, [("MACHINE-042", "replaced the PLC battery", [])])
        self.assertIn("noted on MACHINE-042", err)
        # This is the write path, not the read path: it must not also dump
        # the device's log to stdout.
        self.assertEqual(out, "")

    def test_no_category_is_passed_through_as_empty_the_backend_decides_the_default(self):
        # cli.py never invents USERLOG itself -- see backend.default_log_category,
        # which only runs once this reaches a real backend.
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        self._run(backend, ["MACHINE-042", "--note", "note"])
        self.assertEqual(backend.writes[0][2], [])

    def test_categories_are_forwarded(self):
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        self._run(backend, ["MACHINE-042", "--note", "note", "--category", "ADMINLOG"])
        self.assertEqual(backend.writes[0][2], ["ADMINLOG"])

    def test_a_whitespace_only_note_writes_nothing_and_reads_instead(self):
        # log_message() already refuses this before add_device_log is even
        # reached -- the same guard `disconnect --note` relies on -- and the
        # command falls through to its normal read behaviour, same as no
        # --note at all.
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        out, _err = self._run(backend, ["MACHINE-042", "--note", "   \n "])
        self.assertEqual(backend.writes, [])
        self.assertTrue(out, "an all-whitespace --note should have fallen through to a read")

    def test_a_failed_write_exits_non_zero_instead_of_being_swallowed(self):
        # Unlike disconnect --note, nothing has already succeeded here -- there
        # is no teardown outcome to protect the report of -- so this is not
        # caught: it propagates like any other failed command.
        backend = NoteRecordingBackend(fail=True)
        backend.login("test-account", "test-user", "test-password")
        args = cli.build_parser().parse_args(["log", "MACHINE-042", "--note", "note"])
        with self.assertRaises(Talk2MError):
            cli.cmd_device_log(backend, args)
        self.assertEqual(len(backend.writes), 1, "a failed write must not retry")

    def test_a_note_needs_a_device(self):
        backend = NoteRecordingBackend()
        backend.login("test-account", "test-user", "test-password")
        args = cli.build_parser().parse_args(["log", "--note", "note"])
        with self.assertRaises(Talk2MError):
            cli.cmd_device_log(backend, args)
        self.assertEqual(backend.writes, [])
