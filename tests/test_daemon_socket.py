import json
import os
import shutil
import socket
import tempfile
import threading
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


class SubscribeTests(SocketTestCase):
    def test_events_stream_while_requests_still_work(self):
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        fh.write(rpc.encode(rpc.request(2, "subscribe")))
        fh.flush()
        self.assertTrue(rpc.decode(fh.readline())["ok"])
        fh.write(rpc.encode(rpc.request(3, "connect", {"device": "MACHINE-042"})))
        fh.flush()
        events, response = [], None
        while response is None:
            frame = rpc.decode(fh.readline())
            if "event" in frame:
                events.append(frame["event"]["step"])
            else:
                response = frame
        self.assertTrue(response["ok"], "the request must still be answered")
        from catchfree.session import STEPS
        self.assertTrue(set(STEPS).issubset(set(events)))


class PermissionTests(SocketTestCase):
    def test_the_socket_is_not_world_writable(self):
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode & 0o007, 0, "mode is %o" % mode)


if __name__ == "__main__":
    unittest.main()
