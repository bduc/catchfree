import io
import ipaddress
import os
import threading
import time
import unittest
from contextlib import redirect_stderr

from catchfree.errors import Talk2MError, describe_fault
from catchfree.session import ConnectSession, State

DEVICE = {"id": 1, "name": "MACHINE-042", "sn": "1904-0031",
          "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"}
ENDPOINTS = {"name": "vpn12", "EndPoints": [
    {"hostname": "client.vpn12.talk2m.com", "ip": "1.2.3.4", "port": 1194, "protocol": 0}]}


class FakeTunnel:
    """A tunnel that keeps its log pipe open until it is stopped.

    read_line has to block rather than return "" immediately, or the session's
    log pump would see EOF and treat a healthy tunnel as dead.
    """

    def __init__(self, lines=(), die_immediately=False):
        self.ifname = "tap0"
        self.vpn_ip = "10.219.12.44"
        self.stopped = False
        self.alive = not die_immediately
        self._lines = list(lines)
        self._closed = threading.Event()
        if die_immediately:
            self._closed.set()

    def stop(self, timeout=10):
        self.stopped = True
        self.alive = False
        self._closed.set()

    def poll(self):
        return None if self.alive else 0

    def read_line(self):
        if self._lines:
            return self._lines.pop(0)
        self._closed.wait(2)
        return ""


class FakeApi:
    """Just enough Talk2M for the session, recording the order of calls."""

    def __init__(self, online_after=0, connect_error=None):
        self.calls = []
        self.online_after = online_after
        self.connect_error = connect_error
        self.startup = {"accountPublicInfo": {"name": "Acme"}, "deviceInfos": [DEVICE]}
        self._polls = 0

    def find_device(self, name_or_id):
        self.calls.append(("find_device", name_or_id))
        for device in self.startup["deviceInfos"]:
            if str(device["id"]) == str(name_or_id) or device["name"] == name_or_id:
                return device
        raise Talk2MError("no device named %r" % (name_or_id,))

    def vpn_endpoints(self, device_id):
        self.calls.append(("vpn_endpoints", device_id))
        return ENDPOINTS

    def certificate(self):
        self.calls.append(("certificate", None))
        return {"ca": "CA", "cert": "CERT", "pvk": "KEY"}

    def user_connection(self):
        self._polls += 1
        return {"connectionStatus": 3 if self._polls > self.online_after else 2}

    def connect_device(self, device_id):
        self.calls.append(("connect_device", device_id))
        if self.connect_error:
            raise self.connect_error
        return {"vpnIp": "10.219.12.30"}

    def disconnect_device(self, device_id):
        self.calls.append(("disconnect_device", device_id))

    def close_user_tunnel(self):
        self.calls.append(("close_user_tunnel", None))


class SessionTestCase(unittest.TestCase):
    def make_session(self, api, local_nets=None, tunnel=None, **kwargs):
        tunnels = []
        routes = []

        def tunnel_starter(binary, workdir, on_line):
            started = tunnel or FakeTunnel()
            tunnels.append(started)
            return started

        def route_applier(action, net, via, dev):
            routes.append((action, str(net), via, dev))

        events = []
        session = ConnectSession(
            api,
            on_event=events.append,
            tunnel_starter=tunnel_starter,
            route_applier=route_applier,
            local_nets=local_nets if local_nets is not None else [],
            workdir_factory=lambda: "/tmp/catchfree-test",
            openvpn_binary="/usr/sbin/openvpn",
            cert_writer=lambda workdir, cert, endpoint, binary: None,
            cleanup=lambda workdir: None,
            poll_interval=0,
            **kwargs
        )
        self.addCleanup(session.disconnect)
        return session, events, tunnels, routes


class ConnectTests(SessionTestCase):
    def test_happy_path_walks_the_five_steps_in_order(self):
        api = FakeApi()
        session, events, _tunnels, routes = self.make_session(api)
        status = session.connect(1)
        self.assertEqual(session.state, State.CONNECTED)
        self.assertEqual(
            [e.step for e in events if e.status == "ok"],
            ["endpoint", "tunnel", "registered", "device", "route"],
        )
        self.assertEqual(status["device"]["name"], "MACHINE-042")
        self.assertEqual(status["gateway"], "10.219.12.30")
        self.assertEqual(status["ifname"], "tap0")
        self.assertEqual(routes, [("add", "192.168.77.0/24", "10.219.12.30", "tap0")])

    def test_accepts_a_device_name(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = self.make_session(api)
        session.connect("MACHINE-042")
        self.assertIn(("connect_device", 1), api.calls)

    def test_waits_until_catchfree_sees_the_tunnel(self):
        api = FakeApi(online_after=3)
        session, _events, _tunnels, _routes = self.make_session(api)
        session.connect(1)
        self.assertEqual(session.state, State.CONNECTED)

    def test_gives_up_if_catchfree_never_sees_the_tunnel(self):
        api = FakeApi(online_after=10 ** 6)
        session, events, tunnels, _routes = self.make_session(api, poll_timeout=0.01)
        with self.assertRaises(Talk2MError):
            session.connect(1)
        self.assertEqual(session.state, State.IDLE)
        self.assertTrue(tunnels[0].stopped, "the tunnel must not be left running")
        self.assertIn(("registered", "fail"), [(e.step, e.status) for e in events])

    def test_a_failing_connect_device_still_closes_the_tunnel(self):
        # With a fault attached, because that is what a refusal from Talk2M
        # carries and it is what tells us the device is not connected. A
        # faultless failure is a different case and is covered by
        # ConnectDeviceIsRecordedBeforeItHappensTests.
        api = FakeApi(connect_error=Talk2MError(
            "The Ewon is offline.",
            fault=describe_fault(None, "EwonOffline: device is offline")))
        session, _events, tunnels, _routes = self.make_session(api)
        with self.assertRaises(Talk2MError):
            session.connect(1)
        # Talk2M answered and refused, so there is nothing to disconnect --
        # but the tunnel we opened is ours to clean up.
        self.assertNotIn(("disconnect_device", 1), api.calls)
        self.assertTrue(tunnels[0].stopped)
        self.assertEqual(session.state, State.IDLE)

    def test_a_failed_connect_device_still_closes_the_user_tunnel(self):
        # Registration succeeded, so Talk2M has our tunnel; connectDevice failing
        # does not release it. PROTOCOL.md section 3 step 8 lists it separately.
        api = FakeApi(connect_error=Talk2MError("The Ewon is offline."))
        session, _events, _tunnels, _routes = self.make_session(api)
        with self.assertRaises(Talk2MError):
            session.connect(1)
        self.assertIn(("close_user_tunnel", None), api.calls)

    def test_a_keyboard_interrupt_mid_connect_still_tears_down(self):
        # connect() catches Exception, not BaseException -- a Ctrl-C landing
        # between steps must not skip teardown either, or the state is stuck at
        # CONNECTING with openvpn still running and the private key on disk.
        api = FakeApi(connect_error=KeyboardInterrupt())
        session, _events, tunnels, _routes = self.make_session(api)
        with self.assertRaises(KeyboardInterrupt):
            session.connect(1)
        self.assertEqual(session.state, State.IDLE)
        self.assertTrue(tunnels[0].stopped, "the tunnel must not be left running")

    def test_a_failing_route_disconnects_the_device_it_already_connected(self):
        api = FakeApi()
        session, _events, tunnels, _routes = self.make_session(api)

        def exploding_route(action, net, via, dev):
            if action == "add":
                raise Talk2MError("route add failed: RTNETLINK answers: File exists")

        session._route = exploding_route
        with self.assertRaises(Talk2MError):
            session.connect(1)
        self.assertIn(("disconnect_device", 1), api.calls)
        self.assertIn(("close_user_tunnel", None), api.calls)
        self.assertTrue(tunnels[0].stopped)

    def test_overlapping_lan_falls_back_to_host_routes(self):
        api = FakeApi()
        session, events, _tunnels, routes = self.make_session(
            api, local_nets=[ipaddress.IPv4Network("192.168.77.0/24")]
        )
        status = session.connect(1)
        self.assertEqual(routes, [("add", "192.168.77.1/32", "10.219.12.30", "tap0")])
        self.assertEqual(status["routeMode"], "hosts")
        route_event = [e for e in events if e.step == "route" and e.status == "ok"][0]
        self.assertIn("overlaps", route_event.message)

    def test_device_without_a_lan_still_connects(self):
        api = FakeApi()
        api.startup["deviceInfos"] = [dict(DEVICE, lanIp=None, subnetMask=None)]
        session, _events, _tunnels, routes = self.make_session(api)
        status = session.connect(1)
        self.assertEqual(routes, [])
        self.assertEqual(status["routeMode"], "none")

    def test_openvpn_dying_before_registration_is_named_correctly(self):
        api = FakeApi(online_after=10 ** 6)
        tunnel = FakeTunnel()
        session, events, _tunnels, _routes = self.make_session(
            api, tunnel=tunnel, poll_timeout=5)
        tunnel.alive = False  # exited, but read_line has not returned yet
        with self.assertRaises(Talk2MError) as caught:
            session.connect(1)
        self.assertIn("openvpn exited", str(caught.exception))
        self.assertEqual(session.state, State.IDLE)
        self.assertIn(("registered", "fail"), [(e.step, e.status) for e in events])

    def test_a_dead_tunnel_stops_us_before_connect_device(self):
        # Talk2M's view of a tunnel lags reality, so it can still say online
        # after our openvpn has gone. connectDevice acts on real hardware, so
        # the tunnel check has to win. Swap the two checks back and this fails.
        api = FakeApi(online_after=0)      # Talk2M reports online immediately
        tunnel = FakeTunnel()
        session, _events, _tunnels, _routes = self.make_session(api, tunnel=tunnel)
        tunnel.alive = False               # openvpn has already exited
        with self.assertRaises(Talk2MError) as caught:
            session.connect(1)
        self.assertIn("openvpn exited", str(caught.exception))
        self.assertNotIn(("connect_device", 1), api.calls)

    def test_the_device_is_named_from_the_first_event_onward(self):
        # The GUI's connecting card names the device while the tunnel comes up,
        # which is the longest step. Without a publish when the device is
        # resolved, status() reports device=None for that whole window.
        api = FakeApi()
        session, _events, _tunnels, _routes = self.make_session(api)
        names = []
        session._on_event = lambda event: names.append(
            (session.status()["device"] or {}).get("name"))
        session.connect(1)
        self.assertEqual(names[0], "MACHINE-042")


class DisconnectTests(SessionTestCase):
    def test_tears_down_in_the_documented_order(self):
        api = FakeApi()
        session, _events, tunnels, routes = self.make_session(api)
        session.connect(1)
        api.calls.clear()
        session.disconnect()
        self.assertEqual(
            [name for name, _arg in api.calls],
            ["disconnect_device", "close_user_tunnel"],
        )
        self.assertEqual(routes[-1][0], "del")
        self.assertTrue(tunnels[0].stopped)
        self.assertEqual(session.state, State.IDLE)

    def test_is_idempotent(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = self.make_session(api)
        session.connect(1)
        session.disconnect()
        session.disconnect()
        self.assertEqual(session.state, State.IDLE)

    def test_disconnecting_when_never_connected_does_nothing(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = self.make_session(api)
        session.disconnect()
        self.assertEqual(api.calls, [])

    def test_a_transport_error_during_teardown_still_stops_openvpn(self):
        # Talk2M._call only wraps xmlrpc Faults, so an OSError reaches us raw --
        # and teardown is when the link is most likely to be broken.
        api = FakeApi()
        session, _events, tunnels, _routes = self.make_session(api)
        session.connect(1)

        def boom(device_id):
            raise OSError("connection reset by peer")

        api.disconnect_device = boom
        cleaned = []
        session._cleanup = cleaned.append
        session.disconnect()
        self.assertEqual(session.state, State.IDLE)
        self.assertTrue(tunnels[0].stopped, "openvpn must not be left running")
        self.assertEqual(len(cleaned), 1, "the private key must still be removed")

    def test_close_user_tunnel_still_runs_when_disconnect_device_fails(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = self.make_session(api)
        session.connect(1)

        def boom(device_id):
            raise Talk2MError("The Ewon is offline.")

        api.disconnect_device = boom
        session.disconnect()
        self.assertIn(("close_user_tunnel", None), api.calls)

    def test_a_failing_tunnel_stop_still_removes_the_private_key(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = self.make_session(api)
        session.connect(1)

        def boom(timeout=10):
            raise PermissionError("operation not permitted")

        session._tunnel.stop = boom
        cleaned = []
        session._cleanup = cleaned.append
        session.disconnect()
        self.assertEqual(session.state, State.IDLE)
        self.assertEqual(len(cleaned), 1, "the private key must still be removed")


class TunnelDeathTests(SessionTestCase):
    def test_openvpn_exiting_tears_the_connection_down(self):
        # Nothing reads openvpn's stdout after startup unless the session pumps
        # it, and a full pipe buffer would hang openvpn on a long tunnel.
        api = FakeApi()
        session, events, _tunnels, routes = self.make_session(api, tunnel=FakeTunnel())
        session.connect(1)
        session._tunnel.stop()          # openvpn goes away under us
        deadline = time.time() + 2
        while session.state != State.IDLE and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(session.state, State.IDLE)
        self.assertIn(("tunnel", "fail"), [(e.step, e.status) for e in events])
        self.assertIn(("disconnect_device", 1), api.calls)
        self.assertEqual(routes[-1][0], "del")

    def test_log_lines_become_events(self):
        api = FakeApi()
        session, events, _tunnels, _routes = self.make_session(
            api, tunnel=FakeTunnel(lines=["Wed Sep  3 peer info: IV_VER=2.6.9\n"]))
        session.connect(1)
        deadline = time.time() + 2
        while not any(e.step == "log" for e in events) and time.time() < deadline:
            time.sleep(0.01)
        session.disconnect()
        self.assertTrue(any("IV_VER" in e.message for e in events if e.step == "log"))
        self.assertEqual(api.calls.count(("disconnect_device", 1)), 1,
                         "teardown must not run twice when the pump races disconnect()")
        self.assertEqual(api.calls.count(("close_user_tunnel", None)), 1,
                         "teardown must not run twice when the pump races disconnect()")

    def test_a_raising_listener_does_not_kill_the_pump(self):
        api = FakeApi()
        session, _events, _tunnels, routes = self.make_session(
            api, tunnel=FakeTunnel(lines=["first line\n"], die_immediately=False))
        session.connect(1)

        def explode(event):
            raise RuntimeError("listener is broken")

        session._on_event = explode
        captured = io.StringIO()
        with redirect_stderr(captured):
            session._tunnel.stop()          # openvpn goes away
            deadline = time.time() + 2
            while session.state != State.IDLE and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual(session.state, State.IDLE,
                         "the pump must survive a listener that raises")
        self.assertEqual(routes[-1][0], "del")
        self.assertIn("event listener failed", captured.getvalue())


class StatusTests(SessionTestCase):
    def test_idle_status_has_no_device(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = self.make_session(api)
        self.assertEqual(session.status()["state"], State.IDLE)
        self.assertIsNone(session.status()["device"])

    def test_connected_status_reports_the_routes_as_strings(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = self.make_session(api)
        session.connect(1)
        self.assertEqual(session.status()["routes"], ["192.168.77.0/24"])


class DefaultWorkdirTests(unittest.TestCase):
    def test_it_prefers_the_daemon_runtime_directory(self):
        # systemd creates and removes /run/catchfree, so a crash cannot leave the
        # private key behind -- and under ProtectSystem=strict it is the only
        # writable place the daemon has.
        import shutil as shutil_
        import tempfile as tempfile_
        from catchfree import session as session_mod
        runtime = tempfile_.mkdtemp(prefix="catchfree-runtime-")
        self.addCleanup(shutil_.rmtree, runtime, True)
        original = session_mod.RUNTIME_DIR
        session_mod.RUNTIME_DIR = runtime
        try:
            workdir = session_mod._default_workdir()
        finally:
            session_mod.RUNTIME_DIR = original
        self.addCleanup(shutil_.rmtree, workdir, True)
        self.assertTrue(workdir.startswith(runtime), "%s is not under %s" % (workdir, runtime))
        self.assertEqual(os.stat(workdir).st_mode & 0o777, 0o700)

    def test_it_falls_back_when_there_is_no_runtime_directory(self):
        import shutil as shutil_
        from catchfree import session as session_mod
        original = session_mod.RUNTIME_DIR
        session_mod.RUNTIME_DIR = "/nonexistent/catchfree"
        try:
            workdir = session_mod._default_workdir()
        finally:
            session_mod.RUNTIME_DIR = original
        self.addCleanup(shutil_.rmtree, workdir, True)
        self.assertTrue(os.path.isdir(workdir))
        self.assertEqual(os.stat(workdir).st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()


class ConnectDeviceIsRecordedBeforeItHappensTests(SessionTestCase):
    """A device Talk2M has connected must always be disconnectable by us.

    connect_device is a network round trip, and the moment it reaches the
    server the Ewon is connected -- whatever becomes of this process
    afterwards. The device id used to be recorded on the way OUT of that call,
    so anything interrupting it left the device connected at Talk2M with
    nothing here tracking it: teardown skipped disconnect_device, and the next
    person to try that site was told somebody else had it. Nothing in
    catchfree could clear it.

    The rule that replaced it has two halves, and both are pinned below,
    because "disconnect whatever happens" would be the wrong fix: a fault
    means Talk2M answered and refused, so the device is not connected; no
    fault means nobody answered, and a refusal is indistinguishable from a
    reply that got lost.

    Deferred from the phase 1 review and fixed here. Only covers a process
    that survives to run teardown -- a SIGKILL still strands the device.
    """

    class Interrupted(FakeApi):
        """Talk2M connects the device, then the answer never gets back to us.

        A Ctrl-C landing in the call, a timeout on a request the server
        honoured, the daemon being killed: from this side they are the same
        event, and the far end is connected in every one of them.
        """

        def __init__(self, blow_up):
            FakeApi.__init__(self)
            self._blow_up = blow_up

        def connect_device(self, device_id):
            self.calls.append(("connect_device", device_id))
            raise self._blow_up

    def disconnected(self, api):
        return [call for call in api.calls if call[0] == "disconnect_device"]

    def test_an_interrupt_inside_connect_device_still_disconnects(self):
        api = self.Interrupted(KeyboardInterrupt())
        session, _events, _t, _r = self.make_session(api)
        with self.assertRaises(KeyboardInterrupt):
            session.connect(DEVICE["name"])
        session.disconnect()
        self.assertEqual(self.disconnected(api), [("disconnect_device", DEVICE["id"])],
                         "the Ewon was left connected at Talk2M")

    def test_a_failure_with_no_fault_disconnects_because_nobody_answered(self):
        # No fault means the error did not come from Talk2M: a reset socket, a
        # timeout, a proxy in the middle. "Refused" and "succeeded, reply lost"
        # are the same event from here, and only one of the two is safe to
        # assume. The cost of assuming it is one request Talk2M refuses
        # harmlessly, which teardown already swallows.
        api = self.Interrupted(Talk2MError("connection reset"))
        session, _events, _t, _r = self.make_session(api)
        with self.assertRaises(Talk2MError):
            session.connect(DEVICE["name"])
        session.disconnect()
        self.assertEqual(self.disconnected(api), [("disconnect_device", DEVICE["id"])])

    def test_a_refusal_carrying_a_fault_does_not_disconnect(self):
        # The other half of the rule, and the reason this is not just
        # "disconnect whatever happens". A fault means Talk2M itself answered
        # and said no, so the device is definitely not connected and the id is
        # taken back again. Anything else would send a pointless request on
        # every failed connect -- including the common ones, offline and in
        # use.
        refusal = Talk2MError("The Ewon is offline.",
                              fault=describe_fault(None, "EwonOffline: device is offline"))
        api = self.Interrupted(refusal)
        session, _events, _t, _r = self.make_session(api)
        with self.assertRaises(Talk2MError):
            session.connect(DEVICE["name"])
        session.disconnect()
        self.assertEqual(self.disconnected(api), [])

    def test_the_ordinary_path_still_disconnects_exactly_once(self):
        api = FakeApi()
        session, _events, _t, _r = self.make_session(api)
        session.connect(DEVICE["name"])
        session.disconnect()
        self.assertEqual(self.disconnected(api), [("disconnect_device", DEVICE["id"])])
