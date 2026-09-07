import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

from catchfree import daemon, rpc
from catchfree.backend import FakeBackend

CREDS = {"account": "Acme", "user": "bob", "password": "hunter2"}


class SocketTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="catchfree-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "sock")
        self.service = daemon.Service(backend_factory=lambda: FakeBackend())
        self.server = daemon.serve(self.path, self.service)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)

    def client(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(self.path)
        self.addCleanup(sock.close)
        sock.settimeout(5)
        return sock.makefile("rw", buffering=1, encoding="utf-8", newline="\n")

    def send(self, fh, request_id, method, params=None):
        fh.write(rpc.encode(rpc.request(request_id, method, params)))
        fh.flush()
        while True:
            frame = rpc.decode(fh.readline())
            if "event" not in frame:
                return frame


class ProtocolTests(SocketTestCase):
    def test_hello_over_the_socket(self):
        fh = self.client()
        frame = self.send(fh, 1, "hello")
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["id"], 1)
        self.assertIn("version", frame["result"])

    def test_ids_are_echoed(self):
        fh = self.client()
        self.assertEqual(self.send(fh, 42, "status")["id"], 42)

    def test_a_refusal_is_a_frame_not_a_dropped_connection(self):
        fh = self.client()
        frame = self.send(fh, 1, "connect", {"device": "MACHINE-042"})
        self.assertFalse(frame["ok"])
        self.assertIn("message", frame["error"])

    def test_garbage_gets_an_error_frame_and_the_connection_survives(self):
        fh = self.client()
        fh.write("{not json\n")
        fh.flush()
        frame = rpc.decode(fh.readline())
        self.assertFalse(frame["ok"])
        self.assertTrue(self.send(fh, 2, "hello")["ok"], "connection should still work")

    def test_two_clients_share_one_session(self):
        first, second = self.client(), self.client()
        self.assertTrue(self.send(first, 1, "login", CREDS)["ok"])
        self.assertTrue(self.send(second, 1, "fleet")["ok"])

    def test_an_oversized_frame_is_refused_without_buffering_it(self):
        fh = self.client()
        fh.write("x" * (rpc.MAX_LINE + 1000))
        fh.flush()
        frame = rpc.decode(fh.readline())
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["error"]["code"], "BadFrame")


class LifecycleOverSocketTests(SocketTestCase):
    def test_connect_and_disconnect(self):
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        self.assertTrue(self.send(fh, 2, "connect", {"device": "MACHINE-042"})["ok"])
        self.assertEqual(self.send(fh, 3, "status")["result"]["state"], "connected")
        self.assertTrue(self.send(fh, 4, "disconnect")["ok"])

    def test_a_client_disconnecting_does_not_tear_the_tunnel_down(self):
        # This is the whole point of the service.
        first = self.client()
        self.send(first, 1, "login", CREDS)
        self.send(first, 2, "connect", {"device": "MACHINE-042"})
        first.close()
        second = self.client()
        self.assertEqual(self.send(second, 1, "status")["result"]["state"], "connected")


class FleetRowShapeTests(SocketTestCase):
    def test_last_seen_and_connected_users_cross_the_socket_as_plain_json(self):
        # Raw wire check: no datetime object, no JSON-encode failure, both keys
        # present on every row of the raw decoded frame -- not through
        # ServiceBackend's own parsing, which could paper over a shape mismatch.
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        frame = self.send(fh, 2, "fleet")
        self.assertTrue(frame["ok"])
        rows = {row["name"]: row for row in frame["result"]}
        self.assertIn("lastSeen", rows["MACHINE-042"])
        self.assertIn("connectedUsers", rows["MACHINE-042"])
        self.assertIsInstance(rows["MACHINE-042"]["lastSeen"], str)
        self.assertIsInstance(rows["PUMP-7"]["connectedUsers"], list)
        self.assertEqual(rows["PUMP-7"]["connectedUsers"],
                         [{"id": 58204, "name": "Jan Peeters", "isMe": False}])
        self.assertIsNone(rows["DRYER-2"]["lastSeen"])

    def test_firmware_and_firmware_status_cross_the_socket_as_plain_json(self):
        # Same raw-wire check as above, for the two newer keys: a security
        # upgrade flag and a None firmware both have to survive rpc.scrub and
        # a JSON encode/decode pair, not just fleet_rows() in isolation.
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        frame = self.send(fh, 2, "fleet")
        self.assertTrue(frame["ok"])
        rows = {row["name"]: row for row in frame["result"]}
        self.assertIn("firmware", rows["MACHINE-042"])
        self.assertIn("firmwareStatus", rows["MACHINE-042"])
        self.assertIsInstance(rows["MACHINE-042"]["firmwareStatus"], dict)
        self.assertTrue(rows["PUMP-7"]["firmwareStatus"]["securityUpgradeAvailable"])
        self.assertIsNone(rows["OVEN-12"]["firmware"])
        self.assertIsNone(rows["OVEN-12"]["firmwareStatus"]["securityUpgradeAvailable"])


class LiveConnectionStateOverSocketTests(SocketTestCase):
    """The user's actual bug, exercised end to end: connect to a device, then
    ask the daemon for the fleet again over the SAME socket connection -- no
    second login, no new process -- and see it show up as held by us. Backed
    by FakeBackend (see backend.py's fleet(), updated by this task so it can
    demonstrate the fix at all), through the real daemon socket and rpc.scrub,
    not just backend.fleet() called in-process.
    """

    def test_a_connection_made_over_the_socket_shows_up_on_the_next_fleet_call(self):
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        before = {row["name"]: row for row in self.send(fh, 2, "fleet")["result"]}
        self.assertEqual(before["MACHINE-042"]["connectedUsers"], [])
        self.assertTrue(self.send(fh, 3, "connect", {"device": "MACHINE-042"})["ok"])
        after = {row["name"]: row for row in self.send(fh, 4, "fleet")["result"]}
        self.assertTrue(after["MACHINE-042"]["connectedUsers"],
                        "the daemon's own fleet answer still shows the login-time "
                        "snapshot after a connection made over this same socket")
        self.assertTrue(after["MACHINE-042"]["connectedUsers"][0]["isMe"])

    def test_a_second_client_sharing_the_session_also_sees_it(self):
        # Mirrors ProtocolTests.test_two_clients_share_one_session: the daemon
        # holds one session behind both sockets, so a connection one client
        # makes must be visible to fleet() calls from the other -- exactly the
        # "the GUI re-reads the fleet often" case this task's report discusses.
        first, second = self.client(), self.client()
        self.send(first, 1, "login", CREDS)
        self.assertTrue(self.send(first, 2, "connect", {"device": "MACHINE-042"})["ok"])
        rows = {row["name"]: row for row in self.send(second, 1, "fleet")["result"]}
        self.assertTrue(rows["MACHINE-042"]["connectedUsers"])


class SubscribeTests(SocketTestCase):
    def test_events_stream_while_requests_still_work(self):
        from catchfree.session import STEPS
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        fh.write(rpc.encode(rpc.request(2, "subscribe")))
        fh.flush()
        self.assertTrue(rpc.decode(fh.readline())["ok"])
        fh.write(rpc.encode(rpc.request(3, "connect", {"device": "MACHINE-042"})))
        fh.flush()
        # Events and the response share one connection and are produced by two
        # threads, so a response may legitimately arrive before events the same
        # request caused. Read until both have shown up.
        seen, response = set(), None
        deadline = time.time() + 5
        while (response is None or not set(STEPS).issubset(seen)) and time.time() < deadline:
            frame = rpc.decode(fh.readline())
            if "event" in frame:
                seen.add(frame["event"]["step"])
            else:
                response = frame
        self.assertIsNotNone(response, "no response arrived")
        self.assertTrue(response["ok"])
        self.assertTrue(set(STEPS).issubset(seen), "missing steps: %s" % (set(STEPS) - seen))

    def test_a_subscriber_sees_events_caused_by_another_connection(self):
        # This is what the pump thread is for: the watching connection is idle
        # and the events it receives come from another connection's request.
        from catchfree.session import STEPS
        watcher = self.client()
        self.send(watcher, 1, "login", CREDS)
        watcher.write(rpc.encode(rpc.request(2, "subscribe")))
        watcher.flush()
        self.assertTrue(rpc.decode(watcher.readline())["ok"])
        actor = self.client()
        self.assertTrue(self.send(actor, 1, "connect", {"device": "MACHINE-042"})["ok"])
        seen = set()
        deadline = time.time() + 5
        while not set(STEPS).issubset(seen) and time.time() < deadline:
            frame = rpc.decode(watcher.readline())
            if "event" in frame:
                seen.add(frame["event"]["step"])
        self.assertTrue(set(STEPS).issubset(seen), "missing steps: %s" % (set(STEPS) - seen))

    def test_a_non_owner_cannot_subscribe(self):
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        # Pretend the session belongs to somebody else.
        self.service._owner = daemon.Peer(pid=1, uid=os.getuid() + 1, gid=0)
        frame = self.send(fh, 2, "subscribe")
        self.assertFalse(frame["ok"], "a non-owner must not get the event stream")
        self.assertTrue(self.send(fh, 3, "hello")["ok"], "connection should survive")

    def test_a_client_can_subscribe_again_after_the_session_ends(self):
        # Logging out detaches the subscription server-side; the same connection
        # must be able to attach a new one rather than silently receiving nothing.
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        self.assertTrue(self.send(fh, 2, "subscribe")["ok"])
        self.assertTrue(self.send(fh, 3, "logout")["ok"])
        self.send(fh, 4, "login", CREDS)
        self.assertTrue(self.send(fh, 5, "subscribe")["ok"], "could not re-attach")
        fh.write(rpc.encode(rpc.request(6, "connect", {"device": "MACHINE-042"})))
        fh.flush()
        from catchfree.session import STEPS
        seen, response = set(), None
        deadline = time.time() + 5
        while (response is None or not set(STEPS).issubset(seen)) and time.time() < deadline:
            frame = rpc.decode(fh.readline())
            if "event" in frame:
                seen.add(frame["event"]["step"])
            else:
                response = frame
        self.assertTrue(set(STEPS).issubset(seen), "the new subscription received nothing")


class ErrorHandlingTests(SocketTestCase):
    def test_an_unencodable_result_still_answers(self):
        # Never leave a client blocked on an id that gets no reply. A plain
        # object() no longer qualifies since rpc.encode gained default=json_default
        # (needed so a dump's datetime objects cross the wire) -- json_default's
        # own fallback stringifies anything it does not otherwise recognise, so a
        # bare object() now encodes fine. Something whose __str__ itself raises is
        # still genuinely unencodable: json_default's fallback can't rescue it
        # either, and it is not a str/bytes/dict/list/tuple, so rpc.scrub (which
        # only recurses into those) passes it through untouched on the way there.
        class Unstringable:
            def __str__(self):
                raise ValueError("cannot stringify")

        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        original = self.service.do_status
        self.service.do_status = lambda params, peer: {"bad": Unstringable()}
        try:
            frame = self.send(fh, 2, "status")
        finally:
            self.service.do_status = original
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["error"]["code"], "InternalError")


class PermissionTests(SocketTestCase):
    def test_the_socket_is_not_world_writable(self):
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode & 0o007, 0, "mode is %o" % mode)


if __name__ == "__main__":
    unittest.main()
