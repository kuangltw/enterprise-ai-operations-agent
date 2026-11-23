"""單筆實驗 ledger 的純記憶體狀態及封閉契約測試。"""

import dataclasses
import unittest

from cleanup_container_spec import (CreatedContainerObservation, ExperimentSpec,
                                    SpecCheck, sleep_canary_profile)
from cleanup_experiment_ledger import ExperimentLedger, LedgerConflict, LedgerError, LedgerSnapshot


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.spec = ExperimentSpec("a" * 32, "engine-local", "sha256:" + "b" * 64)
        self.observation = CreatedContainerObservation(
            experiment_id="a" * 32, context="desktop-linux",
            endpoint="npipe:////./pipe/dockerDesktopLinuxEngine", engine_id="engine-local",
            image_id="sha256:" + "b" * 64, container_id="c" * 64,
            status="created", profile=sleep_canary_profile())

    def ledger_at(self, state):
        ledger = ExperimentLedger(self.spec, now=1, expires_at=10)
        if state != "intent":
            ledger.begin_create(expected_version=0, now=2)
        if state in ("created_bound", "spec_matched"):
            ledger.record_create_reply("c" * 64, expected_version=1, now=3)
        if state == "spec_matched":
            ledger.match_observation(self.observation, expected_version=2, now=4)
        return ledger

    def assert_snapshot(self, snapshot, state, version, last_time, container=None):
        self.assertIsInstance(snapshot, LedgerSnapshot)
        self.assertEqual((snapshot.state, snapshot.version, snapshot.last_event_at), (state, version, last_time))
        self.assertEqual(snapshot.container_id, container)
        self.assertEqual(snapshot.spec, self.spec)
        self.assertEqual(snapshot.expires_at, 10)
        self.assertIs(snapshot.start_authorized, False)

    def test_happy_path_noops_and_frozen_snapshot(self):
        ledger = self.ledger_at("intent")
        self.assert_snapshot(ledger.snapshot(), "intent", 0, 1)
        self.assert_snapshot(ledger.begin_create(expected_version=0, now=2), "create_pending", 1, 2)
        self.assert_snapshot(ledger.record_create_reply("c" * 64, expected_version=1, now=3),
                             "created_bound", 2, 3, "c" * 64)
        self.assert_snapshot(ledger.record_create_reply("c" * 64, expected_version=2, now=3.5),
                             "created_bound", 2, 3, "c" * 64)
        matched = ledger.match_observation(self.observation, expected_version=2, now=4)
        self.assert_snapshot(matched, "spec_matched", 3, 4, "c" * 64)
        self.assertEqual(ledger.match_observation(self.observation, expected_version=3, now=8), matched)
        self.assertEqual(ledger.record_create_reply("c" * 64, expected_version=3, now=9), matched)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            matched.state = "intent"
        with self.assertRaises((ValueError, TypeError)):
            dataclasses.replace(matched, start_authorized=True)

    def test_wrong_versions_are_conflicts_without_mutation(self):
        for version in (-1, 1, True, 0.0, "0"):
            with self.subTest(version=version):
                ledger = self.ledger_at("intent")
                before = ledger.snapshot()
                with self.assertRaises(LedgerConflict):
                    ledger.begin_create(expected_version=version, now=2)
                self.assertEqual(ledger.snapshot(), before)

    def test_wrong_order_is_transition_error_without_mutation(self):
        for state, operation in (
            ("intent", lambda l, v: l.record_create_reply("c" * 64, expected_version=v, now=5)),
            ("intent", lambda l, v: l.match_observation(self.observation, expected_version=v, now=5)),
            ("create_pending", lambda l, v: l.begin_create(expected_version=v, now=5)),
            ("create_pending", lambda l, v: l.match_observation(self.observation, expected_version=v, now=5)),
            ("created_bound", lambda l, v: l.begin_create(expected_version=v, now=5)),
            ("spec_matched", lambda l, v: l.begin_create(expected_version=v, now=5)),
        ):
            with self.subTest(state=state):
                ledger = self.ledger_at(state)
                before = ledger.snapshot()
                with self.assertRaises(LedgerError):
                    operation(ledger, before.version)
                self.assertEqual(ledger.snapshot(), before)

    def test_invalid_reply_and_unknown_are_absorbing(self):
        for value in ("short", "C" * 64, "synthetic-secret", True, object()):
            with self.subTest(value=repr(value)):
                ledger = self.ledger_at("create_pending")
                result = ledger.record_create_reply(value, expected_version=1, now=3)
                self.assert_snapshot(result, "create_unknown", 2, 3)
                self.assertNotIn("synthetic-secret", repr(result))
                with self.assertRaises(LedgerError):
                    ledger.record_create_reply("c" * 64, expected_version=2, now=4)
                self.assertEqual(ledger.snapshot(), result)
        ledger = self.ledger_at("create_pending")
        self.assert_snapshot(ledger.mark_result_unknown(expected_version=1, now=3), "create_unknown", 2, 3)

    def test_bound_or_matched_wrong_id_or_mark_unknown_preserves_binding(self):
        for state in ("created_bound", "spec_matched"):
            for mode in ("different", "bad", "unknown"):
                with self.subTest(state=state, mode=mode):
                    ledger = self.ledger_at(state)
                    version = ledger.snapshot().version
                    if mode == "unknown":
                        result = ledger.mark_result_unknown(expected_version=version, now=5)
                    else:
                        result = ledger.record_create_reply("d" * 64 if mode == "different" else "bad",
                                                            expected_version=version, now=5)
                    self.assert_snapshot(result, "cleanup_unknown", version + 1, 5, "c" * 64)
                    with self.assertRaises(LedgerError):
                        ledger.match_observation(self.observation, expected_version=version + 1, now=6)
                    self.assertEqual(ledger.snapshot(), result)

    def test_untrusted_observations_fail_closed(self):
        class PretendsEqual:
            def __eq__(self, other):
                return True

        class ObservationSubclass(CreatedContainerObservation):
            pass

        subclass = ObservationSubclass(**{f.name: getattr(self.observation, f.name)
                                          for f in dataclasses.fields(self.observation)})
        bad = (True, "created_spec_match", SpecCheck("c" * 64), PretendsEqual(), subclass,
               dataclasses.replace(self.observation, container_id="d" * 64),
               dataclasses.replace(self.observation, engine_id="other"),
               dataclasses.replace(self.observation, experiment_id="d" * 32),
               dataclasses.replace(self.observation, image_id="sha256:" + "d" * 64),
               dataclasses.replace(self.observation, profile=dataclasses.replace(
                   self.observation.profile, privileged=True)))
        for state in ("created_bound", "spec_matched"):
            for observation in bad:
                with self.subTest(state=state, observation=repr(observation)[:100]):
                    ledger = self.ledger_at(state)
                    version = ledger.snapshot().version
                    result = ledger.match_observation(observation, expected_version=version, now=5)
                    self.assert_snapshot(result, "cleanup_unknown", version + 1, 5, "c" * 64)
                    self.assertNotIn("synthetic-secret", repr(result))

    def test_conflict_precedes_expiry_and_unknown_state(self):
        ledger = self.ledger_at("create_pending")
        before = ledger.snapshot()
        with self.assertRaises(LedgerConflict):
            ledger.record_create_reply("c" * 64, expected_version=0, now=10)
        self.assertEqual(ledger.snapshot(), before)
        unknown = ledger.mark_result_unknown(expected_version=1, now=3)
        with self.assertRaises(LedgerConflict):
            ledger.begin_create(expected_version=1, now=10)
        self.assertEqual(ledger.snapshot(), unknown)

    def test_every_write_is_blocked_in_each_absorbing_state(self):
        for state in ("create_unknown", "cleanup_unknown", "intent_expired"):
            for operation in ("begin", "reply", "match", "unknown"):
                with self.subTest(state=state, operation=operation):
                    if state == "create_unknown":
                        ledger = self.ledger_at("create_pending")
                        ledger.mark_result_unknown(expected_version=1, now=3)
                    elif state == "cleanup_unknown":
                        ledger = self.ledger_at("created_bound")
                        ledger.mark_result_unknown(expected_version=2, now=4)
                    else:
                        ledger = self.ledger_at("intent")
                        ledger.begin_create(expected_version=0, now=10)
                    before = ledger.snapshot()
                    actions = {
                        "begin": lambda: ledger.begin_create(expected_version=before.version, now=11),
                        "reply": lambda: ledger.record_create_reply("c" * 64, expected_version=before.version, now=11),
                        "match": lambda: ledger.match_observation(self.observation, expected_version=before.version, now=11),
                        "unknown": lambda: ledger.mark_result_unknown(expected_version=before.version, now=11),
                    }
                    with self.assertRaises(LedgerError):
                        actions[operation]()
                    self.assertEqual(ledger.snapshot(), before)

    def test_every_write_checks_version_before_state_and_expiry(self):
        for state in ("intent", "create_pending", "created_bound", "spec_matched"):
            for operation in ("begin", "reply", "match", "unknown"):
                for version_kind in ("stale", "future", "bool"):
                    with self.subTest(state=state, operation=operation, version=version_kind):
                        ledger = self.ledger_at(state)
                        before = ledger.snapshot()
                        version = {"stale": before.version - 1, "future": before.version + 1,
                                   "bool": True}[version_kind]
                        actions = {
                            "begin": lambda: ledger.begin_create(expected_version=version, now=10),
                            "reply": lambda: ledger.record_create_reply("c" * 64, expected_version=version, now=10),
                            "match": lambda: ledger.match_observation(self.observation, expected_version=version, now=10),
                            "unknown": lambda: ledger.mark_result_unknown(expected_version=version, now=10),
                        }
                        with self.assertRaises(LedgerConflict):
                            actions[operation]()
                        self.assertEqual(ledger.snapshot(), before)

    def test_expiry_precedes_reply_and_noop_at_or_after_deadline(self):
        for state in ("intent", "create_pending", "created_bound", "spec_matched"):
            for now in (10, 11):
                with self.subTest(state=state, now=now):
                    ledger = self.ledger_at(state)
                    before = ledger.snapshot()
                    result = ledger.begin_create(expected_version=before.version, now=now)
                    target = {"intent": "intent_expired", "create_pending": "create_unknown",
                              "created_bound": "cleanup_unknown", "spec_matched": "cleanup_unknown"}[state]
                    self.assert_snapshot(result, target, before.version + 1, now, before.container_id)
                    with self.assertRaises(LedgerError):
                        ledger.begin_create(expected_version=result.version, now=now)
                    self.assertEqual(ledger.snapshot(), result)

    def test_invalid_time_or_clock_reversal_fails_closed(self):
        for state in ("intent", "create_pending", "created_bound", "spec_matched"):
            for now in (True, -1, float("nan"), float("inf"), 10 ** 1000, 0):
                with self.subTest(state=state, value=type(now).__name__):
                    ledger = self.ledger_at(state)
                    before = ledger.snapshot()
                    if state == "intent":
                        with self.assertRaises(LedgerError):
                            ledger.begin_create(expected_version=before.version, now=now)
                        self.assertEqual(ledger.snapshot(), before)
                    else:
                        result = ledger.begin_create(expected_version=before.version, now=now)
                        target = "create_unknown" if state == "create_pending" else "cleanup_unknown"
                        self.assert_snapshot(result, target, before.version + 1, before.last_event_at,
                                             before.container_id)

    def test_bad_constructor_and_no_raw_error(self):
        for now, expires in ((True, 10), (-1, 10), (1, 1), (1, float("inf")), (1, 10 ** 1000)):
            with self.subTest(now=type(now).__name__):
                with self.assertRaises(LedgerError) as raised:
                    ExperimentLedger(self.spec, now=now, expires_at=expires)
                self.assertNotIn("synthetic-secret", str(raised.exception))
        with self.assertRaises(LedgerError):
            ExperimentLedger(object(), now=1, expires_at=10)


if __name__ == "__main__":
    unittest.main()
