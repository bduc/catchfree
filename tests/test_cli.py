import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from catchfree import cli
from catchfree.backend import FakeBackend
from catchfree.errors import Talk2MError, describe_fault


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


if __name__ == "__main__":
    unittest.main()
