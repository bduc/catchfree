import unittest

from catchfree import rpc


class EncodeTests(unittest.TestCase):
    def test_a_frame_is_one_line(self):
        line = rpc.encode({"a": 1, "b": "two"})
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(line.count("\n"), 1)

    def test_embedded_newlines_do_not_split_a_frame(self):
        # openvpn log lines reach the wire; one containing \n must not become two frames.
        line = rpc.encode({"message": "first\nsecond"})
        self.assertEqual(line.count("\n"), 1)
        self.assertEqual(rpc.decode(line)["message"], "first\nsecond")

    def test_non_ascii_survives(self):
        line = rpc.encode({"name": "Brasserie Star d'Algérie"})
        self.assertEqual(rpc.decode(line)["name"], "Brasserie Star d'Algérie")

    def test_a_datetime_encodes(self):
        # Dumps carry datetimes; without a default= the daemon answers InternalError.
        import datetime
        line = rpc.encode({"generated": datetime.datetime(2026, 9, 4, 12, 0, 0)})
        self.assertIn("2026-09-04", line)

    def test_the_frame_cap_fits_a_real_dump(self):
        # A few hundred devices dump to roughly 2 MB. This is the outbound cap --
        # what the daemon may send back -- not the inbound one, which bounds what
        # an unprivileged client may make the daemon buffer.
        self.assertGreater(rpc.MAX_FRAME, 4 << 20)


class DecodeTests(unittest.TestCase):
    def test_round_trip(self):
        self.assertEqual(rpc.decode(rpc.encode({"id": 7})), {"id": 7})

    def test_not_json(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode("{not json")

    def test_not_an_object(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode("[1, 2, 3]\n")

    def test_oversized_frame_is_refused(self):
        # An unprivileged client is on the other end; it must not be able to make
        # the daemon buffer without limit.
        with self.assertRaises(rpc.FrameError):
            rpc.decode("x" * (rpc.MAX_LINE + 1))


class RequestTests(unittest.TestCase):
    def test_decodes_id_method_params(self):
        line = rpc.encode(rpc.request(3, "connect", {"device": "PUMP-7"}))
        self.assertEqual(rpc.decode_request(line), (3, "connect", {"device": "PUMP-7"}))

    def test_params_default_to_empty(self):
        self.assertEqual(rpc.decode_request(rpc.encode({"id": 1, "method": "status"})),
                         (1, "status", {}))

    def test_missing_method_is_refused(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode_request(rpc.encode({"id": 1}))

    def test_method_must_be_a_string(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode_request(rpc.encode({"id": 1, "method": 42}))

    def test_params_must_be_an_object(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode_request(rpc.encode({"id": 1, "method": "status", "params": [1]}))

    def test_a_request_id_must_be_a_scalar(self):
        # A deeply nested id is echoed into the response and walked by scrub.
        nested = {"id": [[[[["deep"]]]]], "method": "status"}
        with self.assertRaises(rpc.FrameError):
            rpc.decode_request(rpc.encode(nested))

    def test_the_inbound_cap_is_smaller_than_the_outbound_one(self):
        # One bounds what an unprivileged client can make us buffer; the other has
        # to fit a real dump.
        self.assertLess(rpc.MAX_LINE, rpc.MAX_FRAME)


class ResponseTests(unittest.TestCase):
    def test_ok_shape(self):
        self.assertEqual(rpc.ok(1, {"state": "idle"}),
                         {"id": 1, "ok": True, "result": {"state": "idle"}})

    def test_fail_carries_a_hint(self):
        frame = rpc.fail(1, "NotLoggedIn", "not logged in", "run catchfree list first")
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["error"]["hint"], "run catchfree list first")

    def test_event_shape(self):
        self.assertEqual(rpc.event({"step": "tunnel"}), {"event": {"step": "tunnel"}})


class ScrubTests(unittest.TestCase):
    def test_a_password_is_removed_from_a_string(self):
        self.assertEqual(rpc.scrub("user=bob pass=hunter2", ["hunter2"]),
                         "user=bob pass=%s" % rpc.REDACTED)

    def test_key_material_is_removed_even_when_it_is_not_a_known_secret(self):
        # Defence in depth: openvpn at verb 3 does not print keys, but "does not
        # today" is not worth betting a private key on.
        blob = "-----BEGIN PRIVATE KEY-----\nMIIE...\n-----END PRIVATE KEY-----"
        self.assertEqual(rpc.scrub(blob, []), rpc.REDACTED)

    def test_it_walks_nested_structures(self):
        payload = {"a": ["hunter2", {"b": "x hunter2 y"}], "c": 3}
        cleaned = rpc.scrub(payload, ["hunter2"])
        self.assertEqual(cleaned["a"][0], rpc.REDACTED)
        self.assertEqual(cleaned["a"][1]["b"], "x %s y" % rpc.REDACTED)
        self.assertEqual(cleaned["c"], 3)

    def test_empty_and_none_secrets_are_ignored(self):
        # A falsy secret would otherwise match everywhere and redact the world.
        self.assertEqual(rpc.scrub("nothing to hide", ["", None]), "nothing to hide")

    def test_it_does_not_mutate_its_input(self):
        payload = {"a": "hunter2"}
        rpc.scrub(payload, ["hunter2"])
        self.assertEqual(payload["a"], "hunter2")

    def test_key_material_in_bytes_does_not_slip_through(self):
        # bytes is how key material arrives from a subprocess read without text=True.
        blob = b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
        self.assertEqual(rpc.scrub({"pvk": blob}, [])["pvk"], rpc.REDACTED)

    def test_a_secret_inside_bytes_is_removed(self):
        self.assertEqual(rpc.scrub(b"pass=hunter2", ["hunter2"]),
                         "pass=%s" % rpc.REDACTED)

    def test_overlapping_secrets_leak_nothing_in_either_order(self):
        # Replacing the shorter first would leave the tail of the longer one.
        for order in (["hunter2", "hunter2x"], ["hunter2x", "hunter2"]):
            self.assertEqual(rpc.scrub("token=hunter2x", order),
                             "token=%s" % rpc.REDACTED, "order %r leaked" % (order,))

    def test_a_secret_used_as_a_dict_key_is_removed(self):
        self.assertEqual(list(rpc.scrub({"hunter2": "value"}, ["hunter2"])),
                         [rpc.REDACTED])

    def test_a_non_string_secret_does_not_raise(self):
        self.assertEqual(rpc.scrub("pin=1234", [1234]), "pin=%s" % rpc.REDACTED)

    def test_a_bytes_secret_is_decoded_before_matching(self):
        # str(b"hunter2") is "b'hunter2'", which never matches the plaintext.
        self.assertEqual(rpc.scrub("pass=hunter2", [b"hunter2"]),
                         "pass=%s" % rpc.REDACTED)

    def test_a_contained_secret_is_redacted_whole_in_either_order(self):
        # Guards the longest-first sort in the current implementation, not a defect in the previous one.
        for order in (["abc", "abcd"], ["abcd", "abc"]):
            self.assertEqual(rpc.scrub("x=abcd", order), "x=%s" % rpc.REDACTED,
                             "order %r left a fragment" % (order,))

    def test_a_regex_metacharacter_in_a_secret_is_matched_literally(self):
        # A password of "a.c" must not match "abc". Guards the hazard the re.sub switch introduced.
        self.assertEqual(rpc.scrub("p=abc", ["a.c"]), "p=abc")
        self.assertEqual(rpc.scrub("p=a.c", ["a.c"]), "p=%s" % rpc.REDACTED)

    def test_a_non_native_value_is_scrubbed_rather_than_passed_through(self):
        class Wrapper:
            def __str__(self):
                return "pw is hunter2"

        self.assertNotIn("hunter2", rpc.scrub({"note": Wrapper()}, ["hunter2"])["note"])


if __name__ == "__main__":
    unittest.main()
