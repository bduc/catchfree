import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from catchfree import cli
from catchfree.backend import FakeBackend
from catchfree.errors import Talk2MError, describe_fault
from catchfree.gui import app as gui_app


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
        self.assertEqual(lines[0],
                         "id     name                         vpn ip           lan                status")
        self.assertTrue(any("MACHINE-042" in line for line in lines))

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
        self.assertTrue(line.rstrip().endswith("?"))


class StatusTests(unittest.TestCase):
    def test_status_reports_idle(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "status"])
        self.assertEqual(code, 0)
        self.assertIn("idle", out.getvalue())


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


class GuiSubcommandTests(unittest.TestCase):
    """`catchfree gui`: dependency check, backend selection, no credentials.

    Every scenario here mocks catchfree.gui.app.check() (and, where the
    dependency check is meant to pass, .run()) rather than relying on this
    machine's actual pywebview/GTK state -- that state is real and confirmed
    missing separately (test_gui_app.py, and the manual `gui --check` run in
    task-11-report.md); these tests are about cmd_gui's own logic once a
    dependency answer exists, not about redetecting that answer.
    """

    def _argv(self, global_args=(), sub_args=()):
        # No --account/--user/--password anywhere, and --credentials points
        # at a file that cannot exist: proves the gui subcommand needs none
        # of that, unlike every other subcommand. global_args (e.g.
        # --backend) belong before the "gui" token, sub_args (e.g. --check)
        # after it -- argparse subparsers do not accept the reverse.
        return ["--credentials", "/nonexistent/catchfree.json", *global_args, "gui", *sub_args]

    def test_gui_is_registered_with_its_flags(self):
        args = cli.build_parser().parse_args(["gui", "--check", "--debug"])
        self.assertEqual(args.cmd, "gui")
        self.assertTrue(args.check)
        self.assertTrue(args.debug)

    def test_check_short_circuits_before_anything_else(self):
        out = io.StringIO()
        with mock.patch.object(gui_app, "format_check", return_value=(True, "all good")), \
             mock.patch.object(cli, "service_probe",
                               side_effect=AssertionError("--check must not probe the service")), \
             redirect_stdout(out):
            code = cli.main(self._argv(sub_args=["--check"]))
        self.assertEqual(code, 0)
        self.assertIn("all good", out.getvalue())

    def test_check_reports_failure_with_nonzero_exit(self):
        out = io.StringIO()
        with mock.patch.object(gui_app, "format_check", return_value=(False, "missing stuff")), \
             redirect_stdout(out):
            code = cli.main(self._argv(sub_args=["--check"]))
        self.assertEqual(code, 1)
        self.assertIn("missing stuff", out.getvalue())

    def test_a_missing_dependency_is_a_short_message_not_a_traceback(self):
        err = io.StringIO()
        with mock.patch.object(gui_app, "check",
                               return_value=[{"name": "pywebview (the Python package)",
                                             "ok": False, "fix": "pip install it"}]), \
             mock.patch.object(gui_app, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("pywebview", err.getvalue())
        self.assertIn("pip install it", err.getvalue())
        run.assert_not_called()

    def test_backend_direct_is_refused_outright(self):
        err = io.StringIO()
        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(gui_app, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(self._argv(global_args=["--backend", "direct"]))
        self.assertEqual(code, 1)
        self.assertIn("privileged", err.getvalue())
        run.assert_not_called()

    def test_service_backend_used_when_reachable(self):
        # An explicit --socket, not the default: CATCHFREE_SOCKET may be set
        # in whoever's environment runs this, and the assertion below has to
        # compare against a value nothing but this test controls.
        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(cli, "service_probe", return_value="up"), \
             mock.patch.object(cli, "ServiceBackend") as service, \
             mock.patch.object(gui_app, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(global_args=["--socket", "/test/catchfree.sock"]))
        self.assertEqual(code, 0)
        service.assert_called_once_with("/test/catchfree.sock")
        run.assert_called_once()
        self.assertIs(run.call_args.args[0], service.return_value)

    def test_service_denied_names_the_group_fix(self):
        err = io.StringIO()
        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(cli, "service_probe", return_value="denied"), \
             mock.patch.object(gui_app, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("catchfree group", err.getvalue())
        run.assert_not_called()

    def test_service_down_names_the_start_fix(self):
        err = io.StringIO()
        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(cli, "service_probe", return_value="down"), \
             mock.patch.object(gui_app, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("start it", err.getvalue())
        self.assertIn("systemctl start catchfreed", err.getvalue())
        run.assert_not_called()

    def test_backend_fake_never_consults_the_socket(self):
        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(cli, "service_probe",
                               side_effect=AssertionError("fake must not probe the socket")), \
             mock.patch.object(gui_app, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(global_args=["--backend", "fake"]))
        self.assertEqual(code, 0)
        self.assertIsInstance(run.call_args.args[0], FakeBackend)

    def test_backend_fake_is_pre_logged_in_so_the_bridge_reports_loggedIn(self):
        # cmd_gui logs the fake backend in itself before the window ever
        # opens (FakeBackend accepts any credentials, so its login screen has
        # no right answer). A Bridge built over the SAME backend -- exactly
        # what gui_app.run does with the object handed to it -- must discover
        # that without having been told: this is the fake-mode half of the
        # bug this task fixes (a Bridge that only ever knew about a login it
        # performed itself).
        #
        # The snapshot has to be taken from INSIDE the mocked run(), while it
        # is still standing in for the window's lifetime: cmd_gui's own
        # `finally: backend.release()` logs the fake backend back out the
        # moment run() returns, same as it would when a real window closes.
        from catchfree.gui.bridge import Bridge

        captured = {}

        def fake_run(backend, **kw):
            captured["snapshot"] = Bridge(backend).snapshot()

        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(gui_app, "run", side_effect=fake_run), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._argv(global_args=["--backend", "fake"]))
        self.assertEqual(code, 0)
        self.assertTrue(captured["snapshot"]["loggedIn"])
        self.assertGreater(captured["snapshot"]["deviceCount"], 0)

    def test_a_gui_unavailable_from_run_is_printed_not_raised(self):
        err = io.StringIO()
        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(gui_app, "run",
                               side_effect=gui_app.GuiUnavailable("no display found")), \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(self._argv(global_args=["--backend", "fake"]))
        self.assertEqual(code, 1)
        self.assertIn("no display found", err.getvalue())

    def test_the_backend_is_released_after_a_successful_run(self):
        tracking = FakeBackend()
        released = []
        tracking.release = lambda: released.append(True)
        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(cli, "FakeBackend", return_value=tracking), \
             mock.patch.object(gui_app, "run") as run, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(self._argv(global_args=["--backend", "fake"]))
        run.assert_called_once()
        self.assertEqual(released, [True])

    def test_the_backend_is_released_even_when_run_raises(self):
        tracking = FakeBackend()
        released = []
        tracking.release = lambda: released.append(True)
        with mock.patch.object(gui_app, "check", return_value=[]), \
             mock.patch.object(cli, "FakeBackend", return_value=tracking), \
             mock.patch.object(gui_app, "run", side_effect=gui_app.GuiUnavailable("boom")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(self._argv(global_args=["--backend", "fake"]))
        self.assertEqual(released, [True])


class ImportBoundaryTests(unittest.TestCase):
    """The CLI must stay importable with no third-party package installed anywhere."""

    def test_cli_imports_without_any_third_party_module(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))
        result = subprocess.run(
            [sys.executable, "-c", "import catchfree.cli"],
            cwd=repo_root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_gui_app_module_itself_imports_without_pywebview(self):
        # gui/app.py's only third-party imports live inside run(), never at
        # module scope -- if that ever regressed, this import would fail on
        # this machine (pywebview is genuinely not installed here) instead of
        # only failing once someone actually runs `catchfree gui`.
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))
        result = subprocess.run(
            [sys.executable, "-c", "import catchfree.gui.app"],
            cwd=repo_root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
