"""合成控制訊號解析契約；不使用程序、檔案描述子或 launcher。"""

import dataclasses
import unittest

from cleanup_control_protocol import ControlMarkers, ControlObservation, ControlProtocolError


class ControlProtocolTest(unittest.TestCase):
    def assert_rejected_permanently(self, payload, *, stage="ready"):
        parser = ControlMarkers(stage, 10.0)
        try:
            parser.feed(payload, now=1.0)
            parser.finish(now=2.0)
        except ControlProtocolError as error:
            self.assertNotIn("synthetic-secret", str(error))
        else:
            self.fail("invalid input was accepted")
        with self.assertRaises(ControlProtocolError):
            parser.feed(b"spawn:1\nstage:ready\n", now=3.0)
        with self.assertRaises(ControlProtocolError):
            parser.finish(now=4.0)

    def test_four_stages_accept_every_single_split_and_bytewise(self):
        for stage in ("startup", "ready", "parsing", "output"):
            payload = f"spawn:123\nstage:{stage}\n".encode("ascii")
            sequences = [[payload[:i], payload[i:]] for i in range(len(payload) + 1)]
            sequences.append([bytes([byte]) for byte in payload])
            for chunks in sequences:
                with self.subTest(stage=stage, chunks=len(chunks)):
                    parser = ControlMarkers(stage, 100.0)
                    for chunk in chunks:
                        self.assertIsNone(parser.feed(chunk, now=1.0))
                    result = parser.finish(now=2.0)
                    self.assertIsInstance(result, ControlObservation)
                    self.assertEqual(result.pid_hint, 123)
                    self.assertEqual(result.stage, stage)
                    with self.assertRaises(dataclasses.FrozenInstanceError):
                        result.pid_hint = 456
                    with self.assertRaises(ControlProtocolError):
                        parser.finish(now=3.0)
                    with self.assertRaises(ControlProtocolError):
                        parser.feed(b"", now=3.0)

    def test_maximum_pid_is_valid(self):
        parser = ControlMarkers("output", 10)
        parser.feed(b"spawn:2147483647\nstage:output\n", now=1)
        self.assertEqual(parser.finish(now=2).pid_hint, 2147483647)

    def test_rejects_invalid_marker_bytes_and_incomplete_eof(self):
        payloads = (
            b"", b"spawn:1\n", b"spawn:1\nstage:ready", b"stage:ready\nspawn:1\n",
            b"spawn:0\nstage:ready\n", b"spawn:-1\nstage:ready\n",
            b"spawn:+1\nstage:ready\n", b"spawn:01\nstage:ready\n",
            b"spawn:--1\nstage:ready\n", b"spawn:1\x00\nstage:ready\n",
            b"spawn:2147483648\nstage:ready\n", b"spawn: 1\nstage:ready\n",
            b"spawn:1\nstage:output\n", b"spawn:1\nstage:ready\nextra",
            b"spawn:1\nstage:ready\n\n", b"spawn:1\r\nstage:ready\n",
            b"spawn:1\nstage:ready\n\xff", b"spawn:synthetic-secret\nstage:ready\n",
            b"x" * 129 + b"\n", b"spawn:1\n" + b"x" * 249,
        )
        for payload in payloads:
            with self.subTest(payload=repr(payload[:30])):
                self.assert_rejected_permanently(payload)

    def test_rejects_extra_data_in_later_feed(self):
        parser = ControlMarkers("ready", 10)
        parser.feed(b"spawn:1\nstage:ready\n", now=1)
        with self.assertRaises(ControlProtocolError):
            parser.feed(b"synthetic-secret", now=2)
        with self.assertRaises(ControlProtocolError):
            parser.finish(now=3)

    def test_invalid_constructor_arguments_rejected(self):
        for stage, deadline in (("bad", 10), ("ready", True), ("ready", float("nan")),
                                ("ready", float("inf")), ("ready", float("-inf")),
                                ("ready", "10"), ("ready", 10 ** 1000)):
            with self.subTest(stage=stage, deadline=deadline):
                with self.assertRaises((ValueError, ControlProtocolError)):
                    ControlMarkers(stage, deadline)

    def test_invalid_or_expired_feed_time_rejects_permanently(self):
        for now in (10, 11, True, float("nan"), float("inf"), float("-inf"), "1", 10 ** 1000):
            with self.subTest(now=now):
                parser = ControlMarkers("ready", 10)
                with self.assertRaises(ControlProtocolError):
                    parser.feed(b"spawn:1\n", now=now)
                with self.assertRaises(ControlProtocolError):
                    parser.finish(now=2)

    def test_equal_or_past_deadline_at_finish_rejected(self):
        for now in (10, 11):
            with self.subTest(now=now):
                parser = ControlMarkers("ready", 10)
                parser.feed(b"spawn:1\nstage:ready\n", now=1)
                with self.assertRaises(ControlProtocolError):
                    parser.finish(now=now)
                with self.assertRaises(ControlProtocolError):
                    parser.finish(now=2)

    def test_time_must_not_move_backward_between_calls(self):
        for finishing in (False, True):
            with self.subTest(finishing=finishing):
                parser = ControlMarkers("ready", 10)
                parser.feed(b"spawn:1\nstage:ready\n", now=5)
                with self.assertRaises(ControlProtocolError):
                    if finishing:
                        parser.finish(now=4)
                    else:
                        parser.feed(b"", now=4)
                with self.assertRaises(ControlProtocolError):
                    parser.finish(now=6)

    def test_feed_requires_bytes(self):
        for value in ("spawn:1\n", bytearray(b"spawn:1\n"), None, 123):
            with self.subTest(value=value):
                parser = ControlMarkers("ready", 10)
                with self.assertRaises(ControlProtocolError):
                    parser.feed(value, now=1)
                with self.assertRaises(ControlProtocolError):
                    parser.finish(now=2)

    def test_equal_times_are_allowed_and_empty_feed_checks_deadline(self):
        parser = ControlMarkers("ready", 10)
        parser.feed(b"spawn:1\n", now=1)
        parser.feed(b"stage:ready\n", now=1)
        self.assertEqual(parser.finish(now=1).pid_hint, 1)
        expired = ControlMarkers("ready", 10)
        expired.feed(b"", now=1)
        with self.assertRaises(ControlProtocolError):
            expired.feed(b"", now=10)

    def test_line_and_total_limits_apply_across_chunks(self):
        for chunks in ([b"x" * 64, b"x" * 65],
                       [b"spawn:1\n", b"x" * 120, b"x" * 129]):
            with self.subTest(chunks=tuple(map(len, chunks))):
                parser = ControlMarkers("ready", 10)
                with self.assertRaises(ControlProtocolError):
                    for chunk in chunks:
                        parser.feed(chunk, now=1)
                    parser.finish(now=2)
                with self.assertRaises(ControlProtocolError):
                    parser.finish(now=3)


if __name__ == "__main__":
    unittest.main()
