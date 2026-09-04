import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from talk2m import cli
from talk2m.backend import FakeBackend


class DroppingBackend(FakeBackend):
    """A tunnel that goes down the moment it is polled."""

    def status(self):
        if super().status()["state"] == "connected":
            self.disconnect()
        return super().status()


class InterruptingBackend(FakeBackend):
    """Ctrl-C arrives while the connect sequence is still running."""

    def connect(self, device_id):
        raise KeyboardInterrupt()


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
        self.assertEqual(cli.load_credentials("/nonexistent/talk2m.json"), {})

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
        # The parser's defaults read TALK2M_* at parse time, and the developer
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
        with mock.patch.object(cli, "make_backend", lambda name, server: DroppingBackend()):
            code, _out, err = self._run(
                ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p",
                 "connect", "MACHINE-042"])
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_ctrl_c_during_the_connect_sequence_is_not_a_traceback(self):
        with mock.patch.object(cli, "make_backend", lambda name, server: InterruptingBackend()):
            code, _out, err = self._run(
                ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p",
                 "connect", "MACHINE-042"])
        self.assertEqual(code, 0)
        self.assertIn("disconnecting", err)

    def test_the_login_notice_names_the_user(self):
        _code, _out, err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertIn("logged in as user", err)


class StatusTests(unittest.TestCase):
    def test_status_reports_idle(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "status"])
        self.assertEqual(code, 0)
        self.assertIn("idle", out.getvalue())


if __name__ == "__main__":
    unittest.main()
