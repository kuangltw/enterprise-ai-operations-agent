"""Docker 原生 inspect 身分解碼的合成測試。"""

from copy import deepcopy
import json
import unittest

from docker_created_identity import CreatedIdentity, InspectIdentityError, check_created_identity


class DockerCreatedIdentityTest(unittest.TestCase):
    def setUp(self):
        self.cid = "a" * 64
        self.image = "sha256:" + "b" * 64
        self.name = "m2-canary-" + "c" * 32
        self.container = {
            "Id": self.cid,
            "Name": "/" + self.name,
            "Image": self.image,
            "State": {
                "Status": "created", "Pid": 0, "ExitCode": 0, "Running": False,
                "Paused": False, "Restarting": False, "Dead": False, "OOMKilled": False,
            },
        }

    def check(self, raw):
        return check_created_identity(raw, container_id=self.cid, name=self.name, image_id=self.image)

    def test_matches_full_identity_with_no_authorization(self):
        raw = json.dumps([self.container]).encode()
        observation = self.check(raw)
        self.assertEqual(observation, CreatedIdentity(self.cid, self.name, self.image))
        self.assertFalse(observation.start_authorized)
        self.assertFalse(observation.remove_authorized)

    def test_requires_exact_ids_and_consistent_created_state(self):
        for field, value in (("Id", "b" * 64), ("Image", "sha256:" + "c" * 64), ("Name", "/wrong")):
            with self.subTest(field=field), self.assertRaises(InspectIdentityError):
                self.check(json.dumps([{**self.container, field: value}]).encode())
        for field, value in (
            ("Status", "running"), ("Pid", True), ("Pid", 42), ("ExitCode", 1),
            ("Running", True), ("Paused", True), ("Restarting", True), ("Dead", 1), ("OOMKilled", True),
        ):
            with self.subTest(field=field), self.assertRaises(InspectIdentityError):
                record = deepcopy(self.container)
                record["State"][field] = value
                self.check(json.dumps([record]).encode())

    def test_malformed_observations_reject_without_exposing_content(self):
        raw = json.dumps([self.container]).encode()
        duplicate = raw.replace(b'"Id":', b'"Id": "synthetic-sensitive", "Id":', 1)
        for bad in (
            duplicate, b"\xff", b"[]" + b" " * 65536,
            b"[" * 1200 + b"]" * 1200,
            json.dumps([self.container, self.container]).encode(),
        ):
            with self.subTest(size=len(bad)), self.assertRaises(InspectIdentityError) as caught:
                self.check(bad)
            self.assertIsNone(caught.exception.__context__)
            self.assertNotIn("synthetic-sensitive", str(caught.exception))

    def test_extra_fields_remain_bounded_and_cannot_appear_in_observation(self):
        for extra in ([None] * 129, "x" * 4097, float("inf"), 10**33):
            with self.subTest(kind=type(extra)), self.assertRaises(InspectIdentityError):
                self.check(json.dumps([{**self.container, "Config": extra}]).encode())
        nested = None
        for _ in range(20):
            nested = [nested]
        with self.assertRaises(InspectIdentityError):
            self.check(json.dumps([{**self.container, "Extra": nested}]).encode())
        raw = json.dumps([{**self.container, "Config": {"Env": ["KEY=synthetic-sensitive"]}}]).encode()
        self.assertNotIn("synthetic-sensitive", repr(self.check(raw)))
