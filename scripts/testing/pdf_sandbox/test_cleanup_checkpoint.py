"""合成 checkpoint 編解碼與重啟觀察測試。"""

import dataclasses
import json
import unittest

from cleanup_checkpoint import (Checkpoint, CheckpointError, RecoveredObservation,
                                decode_checkpoint, encode_checkpoint, assess_restart)
from cleanup_container_spec import ExperimentSpec
from cleanup_experiment_ledger import LedgerSnapshot


class CheckpointTest(unittest.TestCase):
    def setUp(self):
        self.spec = ExperimentSpec("a" * 32, "engine-local", "sha256:" + "b" * 64)
        self.clock = "d" * 64
        self.identifier = "c" * 64

    def snapshot(self, state="intent", version=0, container=None, reason=None, last=1, expires=10):
        return LedgerSnapshot(self.spec, state, version, expires, last, container, reason)

    def doc(self):
        return json.loads(encode_checkpoint(self.snapshot(), self.clock))

    def rejected(self, data):
        with self.assertRaises(CheckpointError) as caught:
            decode_checkpoint(data)
        self.assertNotIn("synthetic-secret", str(caught.exception))

    def test_activation_state_cannot_be_silently_dropped_by_legacy_checkpoint(self):
        from cleanup_experiment_ledger import ActivationContext, ExperimentLedger

        context = ActivationContext(
            intent_id="a" * 32, tenant_id="1" * 32, job_id="2" * 32,
            lease_token="3" * 32, generation="4" * 32, binding_id="5" * 32,
            permit_id="6" * 32, stage="parse", auth_epochs=(1, 2, 3, 4, 5),
            lease_deadline=9, permit_deadline=8, challenge_id="7" * 32,
        )
        ledger = ExperimentLedger(self.spec, now=1, expires_at=10, expected_activation=context)
        with self.assertRaises(CheckpointError):
            encode_checkpoint(ledger.snapshot(), self.clock)

    def test_rejects_tampered_operation_authorization_flags(self):
        for name in ("start_authorized", "activate_authorized", "get_authorized", "pdf_authorized"):
            with self.subTest(name=name):
                snapshot = self.snapshot()
                object.__setattr__(snapshot, name, True)
                with self.assertRaises(CheckpointError):
                    encode_checkpoint(snapshot, self.clock)

    def test_all_states_roundtrip_and_conservative_restart(self):
        cases = (
            (self.snapshot(), "intent_blocked", "intent_requires_store_proof"),
            (self.snapshot("create_pending", 1), "create_unknown", "pending_result_unknown_after_restart"),
            (self.snapshot("created_bound", 2, self.identifier), "cleanup_unknown", "bound_cleanup_unconfirmed_after_restart"),
            (self.snapshot("spec_matched", 3, self.identifier), "cleanup_unknown", "bound_cleanup_unconfirmed_after_restart"),
            (self.snapshot("intent_expired", 1, reason="expired", last=10), "intent_expired", "terminal_state_preserved"),
        )
        cases += tuple((self.snapshot("create_unknown", 2, reason=reason, last=10 if reason == "expired" else 1),
                        "create_unknown", "terminal_state_preserved")
                       for reason in ("invalid_create_reply", "result_unknown", "invalid_time", "expired"))
        cases += tuple((self.snapshot("cleanup_unknown", version, self.identifier, reason,
                                      last=10 if reason == "expired" else 1),
                        "cleanup_unknown", "terminal_state_preserved")
                       for version in (3, 4) for reason in ("container_id_mismatch", "observation_mismatch",
                                                           "result_unknown", "invalid_time", "expired"))
        for snapshot, state, reason in cases:
            with self.subTest(state=snapshot.state, version=snapshot.version, reason=snapshot.reason_code):
                raw = encode_checkpoint(snapshot, self.clock)
                self.assertIs(type(raw), bytes)
                self.assertEqual(raw, json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":"),
                                                 ensure_ascii=True, allow_nan=False).encode())
                checkpoint = decode_checkpoint(raw)
                self.assertIs(type(checkpoint), Checkpoint)
                self.assertEqual(checkpoint.snapshot, snapshot)
                self.assertEqual(checkpoint.clock_domain_id, self.clock)
                self.assertEqual(checkpoint.schema_version, 1)
                self.assertEqual(checkpoint.profile_id, "sleep-canary-v1")
                result = assess_restart(checkpoint)
                self.assertIs(type(result), RecoveredObservation)
                self.assertEqual(result.recovery_state, state)
                self.assertEqual(result.reason_code, reason)
                self.assertEqual(result.checkpoint, checkpoint)
                self.assertEqual(assess_restart(checkpoint), result)
                self.assertEqual(checkpoint.snapshot, snapshot)
                for field in ("create_authorized", "start_authorized", "resume_authorized"):
                    self.assertIs(getattr(result, field), False)
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    result.recovery_state = "resumed"
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    checkpoint.clock_domain_id = "e" * 64
                for field in ("create_authorized", "start_authorized", "resume_authorized"):
                    with self.assertRaises((TypeError, ValueError)):
                        dataclasses.replace(result, **{field: True})

    def test_fourteen_fields_missing_extra_and_wrong_types_rejected(self):
        base = self.doc()
        self.assertEqual(len(base), 14)
        for key in base:
            with self.subTest(field=key, mode="missing"):
                doc = dict(base)
                del doc[key]
                self.rejected(json.dumps(doc).encode())
            with self.subTest(field=key, mode="wrong-type"):
                doc = dict(base)
                doc[key] = [] if base[key] is None else None
                self.rejected(json.dumps(doc).encode())
        base["synthetic-secret"] = 1
        self.rejected(json.dumps(base).encode())

    def test_scalar_invariants_and_inconsistent_state_are_rejected(self):
        invalid = {
            "schema_version": (True, 2, 1.0), "profile_id": ("other",),
            "clock_domain_id": ("d" * 63, "D" * 64), "experiment_id": ("short",),
            "context": ("remote",), "endpoint": ("tcp://synthetic-secret",),
            "engine_id": ("bad engine",), "image_id": ("b" * 64,),
            "state": ("unknown", "created_bound"), "version": (True, -1, 1),
            "expires_at": (0, -1, True), "last_event_at": (-1, True, 10),
            "container_id": ("c" * 64,), "reason_code": ("expired",),
        }
        for key, values in invalid.items():
            for value in values:
                with self.subTest(key=key, value=repr(value)):
                    doc = self.doc()
                    doc[key] = value
                    self.rejected(json.dumps(doc).encode())

    def test_reason_time_version_and_id_combinations(self):
        for state, version, container, reason, last in (
            ("create_pending", 2, None, None, 1), ("created_bound", 2, None, None, 1),
            ("spec_matched", 3, self.identifier, "expired", 1),
            ("create_unknown", 2, None, "expired", 1),
            ("cleanup_unknown", 3, self.identifier, "result_unknown", 10),
            ("cleanup_unknown", 2, self.identifier, "expired", 10),
            ("intent_expired", 1, None, "expired", 9),
        ):
            with self.subTest(state=state, reason=reason):
                snapshot = self.snapshot(state, version, container, reason, last)
                with self.assertRaises(CheckpointError):
                    encode_checkpoint(snapshot, self.clock)

    def test_json_syntax_limits_duplicates_and_nonfinite(self):
        valid = encode_checkpoint(self.snapshot(), self.clock)
        for data in (b"", b"\xef\xbb\xbf" + valid, b"\xff", valid[:-1], valid + b"x",
                     b"[]", b"{" * 2000 + b"}" * 2000,
                     b'{"schema_version":1,"schema_version":1}',
                     valid.replace(b'"version":0', b'"version":NaN'),
                     valid.replace(b'"version":0', b'"version":Infinity'),
                     valid.replace(b'"version":0', b'"version":' + b"1" * 65),
                     valid.replace(b'"expires_at":10', b'"expires_at":' + b"1" * 63 + b".0"),
                     valid.replace(b'"expires_at":10', b'"expires_at":1e999'),
                     valid[:-1] + b',"schema_version":1}',
                     valid.replace(b'"version":0', b'"version":{}'),
                     valid.replace(b'"version":0', b'"version":[0]'),
                     valid + b" " * 4096):
            with self.subTest(prefix=data[:25]):
                self.rejected(data)
        for value in ("text", bytearray(valid), None):
            with self.subTest(kind=type(value)):
                self.rejected(value)

    def test_decode_error_does_not_retain_internal_exception_or_input(self):
        valid = encode_checkpoint(self.snapshot(), self.clock)
        malformed = valid.replace(b'"profile_id":', b'"synthetic-secret" "profile_id":', 1)
        for data in (b"synthetic-secret\xff", malformed):
            with self.subTest(kind="invalid-utf8" if data.endswith(b"\xff") else "malformed-json"):
                with self.assertRaises(CheckpointError) as caught:
                    decode_checkpoint(data)
                error = caught.exception
                self.assertIsNone(error.__context__)
                self.assertIsNone(error.__cause__)
                self.assertNotIn("synthetic-secret", repr(error.args))

    def test_size_limit_and_escaped_brackets_inside_strings(self):
        valid = encode_checkpoint(self.snapshot(), self.clock)
        self.assertLess(len(valid), 4096)
        self.assertEqual(decode_checkpoint(valid + b" " * (4096 - len(valid))).snapshot, self.snapshot())
        self.rejected(valid + b" " * (4097 - len(valid)))
        spec = ExperimentSpec("a" * 32, 'eng[{}]"\\ine', "sha256:" + "b" * 64)
        snapshot = dataclasses.replace(self.snapshot(), spec=spec)
        self.assertEqual(decode_checkpoint(encode_checkpoint(snapshot, self.clock)).snapshot, snapshot)

    def test_time_number_boundaries_on_encode_and_decode(self):
        for name in ("expires_at", "last_event_at"):
            for value in (float("nan"), float("inf"), float("-inf"), 10 ** 1000):
                with self.subTest(field=name, value=type(value).__name__):
                    with self.assertRaises(CheckpointError):
                        encode_checkpoint(dataclasses.replace(self.snapshot(), **{name: value}), self.clock)
        bounded = dataclasses.replace(self.snapshot(), expires_at=10 ** 63)
        data = encode_checkpoint(bounded, self.clock)
        self.assertIn(str(10 ** 63).encode(), data)
        self.assertEqual(decode_checkpoint(data).snapshot, bounded)

    def test_snapshot_authorization_and_checkpoint_fields_are_revalidated(self):
        for value in (True, 0):
            with self.subTest(start_authorized=value):
                snapshot = self.snapshot()
                object.__setattr__(snapshot, "start_authorized", value)
                with self.assertRaises(CheckpointError):
                    encode_checkpoint(snapshot, self.clock)
        for field, value in (("schema_version", 2), ("schema_version", True),
                             ("profile_id", "synthetic-secret")):
            with self.subTest(field=field, value=value):
                checkpoint = decode_checkpoint(encode_checkpoint(self.snapshot(), self.clock))
                object.__setattr__(checkpoint, field, value)
                with self.assertRaises(CheckpointError) as raised:
                    assess_restart(checkpoint)
                self.assertNotIn("synthetic-secret", str(raised.exception))

    def test_custom_equality_and_spec_subclass_cannot_forge_snapshot(self):
        class AlwaysEqual:
            def __eq__(self, other):
                return True

        class SpecSubclass(ExperimentSpec):
            pass

        for spec in (AlwaysEqual(), SpecSubclass("a" * 32, "engine-local", "sha256:" + "b" * 64)):
            with self.subTest(kind=type(spec)):
                with self.assertRaises(CheckpointError):
                    encode_checkpoint(dataclasses.replace(self.snapshot(), spec=spec), self.clock)
        snapshot = self.snapshot()
        object.__setattr__(snapshot, "state", AlwaysEqual())
        with self.assertRaises(CheckpointError):
            encode_checkpoint(snapshot, self.clock)

    def test_encoded_and_restart_inputs_revalidated(self):
        class FakeSnapshot(LedgerSnapshot):
            pass

        class FakeCheckpoint(Checkpoint):
            pass

        snapshot = self.snapshot()
        for bad in (object(), FakeSnapshot(self.spec, "intent", 0, 10, 1, None, None)):
            with self.subTest(kind=type(bad)), self.assertRaises(CheckpointError):
                encode_checkpoint(bad, self.clock)
        for clock in (True, "short", "D" * 64):
            with self.subTest(clock=clock), self.assertRaises(CheckpointError):
                encode_checkpoint(snapshot, clock)
        checkpoint = decode_checkpoint(encode_checkpoint(snapshot, self.clock))
        for bad in (object(), FakeCheckpoint(snapshot, self.clock)):
            with self.subTest(kind=type(bad)), self.assertRaises(CheckpointError):
                assess_restart(bad)
        object.__setattr__(checkpoint.snapshot, "state", "synthetic-secret")
        with self.assertRaises(CheckpointError) as raised:
            assess_restart(checkpoint)
        self.assertNotIn("synthetic-secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
