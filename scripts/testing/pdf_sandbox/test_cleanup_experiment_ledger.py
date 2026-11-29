"""單筆實驗 ledger 的純記憶體狀態及封閉契約測試。"""

import dataclasses
import unittest

from cleanup_container_spec import (CreatedContainerObservation, ExperimentSpec,
                                    SpecCheck, sleep_canary_profile)
from cleanup_experiment_ledger import ExperimentLedger, LedgerConflict, LedgerError, LedgerSnapshot
import cleanup_experiment_ledger as ledger_module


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

    def test_legacy_ledger_rejects_activation_methods_without_mutating_even_at_expiry(self):
        operations = (
            lambda ledger: ledger.bind_activation(None, expected_version=0, now=10),
            lambda ledger: ledger.record_ready(None, expected_version=0, now=10),
            lambda ledger: ledger.record_revalidation(None, expected_version=0, now=10),
            lambda ledger: ledger.consume_activation("0" * 32, expected_version=0, now=10),
            lambda ledger: ledger.cancel_activation(expected_version=0, now=10),
        )
        for operation in operations:
            with self.subTest(operation=operation):
                ledger = self.ledger_at("intent")
                before = ledger.snapshot()
                with self.assertRaises(LedgerError):
                    operation(ledger)
                self.assertEqual(ledger.snapshot(), before)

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


class ActivationLedgerTest(unittest.TestCase):
    """只測純資料事件順序；eligible 不構成啟動或釋出資料授權。"""

    setUp = LedgerTest.setUp

    def test_wrong_order_is_rejected_before_expiry_without_mutation(self):
        operations = (
            lambda ledger: ledger.begin_create(expected_version=0, now=8),
            lambda ledger: ledger.record_create_reply("c" * 64, expected_version=0, now=8),
            lambda ledger: ledger.record_ready(None, expected_version=0, now=8),
            lambda ledger: ledger.record_revalidation(None, expected_version=0, now=8),
            lambda ledger: ledger.consume_activation("7" * 32, expected_version=0, now=8),
        )
        for operation in operations:
            with self.subTest(operation=operation):
                ledger = ExperimentLedger(self.spec, now=1, expires_at=10, expected_activation=self.context())
                before = ledger.snapshot()
                with self.assertRaises(LedgerError):
                    operation(ledger)
                self.assertEqual(ledger.snapshot(), before)

    def context(self):
        return ledger_module.ActivationContext(
            intent_id="a" * 32, tenant_id="1" * 32, job_id="2" * 32,
            lease_token="3" * 32, generation="4" * 32, binding_id="5" * 32,
            permit_id="6" * 32, stage="parse", auth_epochs=(1, 2, 3, 4, 5),
            lease_deadline=9, permit_deadline=8, challenge_id="7" * 32,
        )

    def bound_ledger(self, context=None):
        context = self.context() if context is None else context
        ledger = ExperimentLedger(self.spec, now=1, expires_at=10, expected_activation=context)
        ledger.bind_activation(context, expected_version=ledger.snapshot().version, now=1.5)
        ledger.begin_create(expected_version=ledger.snapshot().version, now=2)
        ledger.record_create_reply("c" * 64, expected_version=ledger.snapshot().version, now=3)
        ledger.match_observation(self.observation, expected_version=ledger.snapshot().version, now=4)
        return ledger, context

    def ready(self, context, **changes):
        fields = dict(intent_id=context.intent_id, container_id="c" * 64,
                      stage=context.stage, challenge_id=context.challenge_id)
        fields.update(changes)
        return ledger_module.ReadyObservation(**fields)

    def revalidation(self, context, **changes):
        fields = dict(context=context, container_id="c" * 64,
                      challenge_id=context.challenge_id, decision="allow", verified_at=6)
        fields.update(changes)
        return ledger_module.RevalidationObservation(**fields)

    def activation_at(self, state):
        context = self.context()
        ledger = ExperimentLedger(self.spec, now=1, expires_at=10, expected_activation=context)
        if state == "unbound":
            return ledger, context
        ledger.bind_activation(context, expected_version=ledger.snapshot().version, now=1.5)
        if state == "bound":
            return ledger, context
        ledger.begin_create(expected_version=ledger.snapshot().version, now=2)
        if state == "pending":
            return ledger, context
        ledger.record_create_reply("c" * 64, expected_version=ledger.snapshot().version, now=3)
        if state == "created":
            return ledger, context
        ledger.match_observation(self.observation, expected_version=ledger.snapshot().version, now=4)
        if state == "matched":
            return ledger, context
        ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
        if state == "ready":
            return ledger, context
        ledger.record_revalidation(self.revalidation(context), expected_version=ledger.snapshot().version, now=6)
        if state == "checked":
            return ledger, context
        if state == "consumed":
            ledger.consume_activation(context.challenge_id, expected_version=ledger.snapshot().version, now=7)
            return ledger, context
        raise AssertionError("unknown synthetic state")

    def activation_operations(self, ledger, context, version, now):
        return {
            "bind": lambda: ledger.bind_activation(context, expected_version=version, now=now),
            "begin": lambda: ledger.begin_create(expected_version=version, now=now),
            "reply": lambda: ledger.record_create_reply("c" * 64, expected_version=version, now=now),
            "match": lambda: ledger.match_observation(self.observation, expected_version=version, now=now),
            "unknown": lambda: ledger.mark_result_unknown(expected_version=version, now=now),
            "ready": lambda: ledger.record_ready(self.ready(context), expected_version=version, now=now),
            "revalidate": lambda: ledger.record_revalidation(self.revalidation(context), expected_version=version, now=now),
            "consume": lambda: ledger.consume_activation(context.challenge_id, expected_version=version, now=now),
            "cancel": lambda: ledger.cancel_activation(expected_version=version, now=now),
        }

    def test_opted_in_wrong_order_precedes_invalid_time_and_invalid_version_precedes_everything(self):
        allowed = {
            "unbound": {"bind", "cancel"}, "bound": {"begin", "cancel"},
            "pending": {"reply", "unknown", "cancel"},
            "created": {"reply", "match", "unknown", "cancel"},
            "matched": {"reply", "match", "unknown", "ready", "cancel"},
            "ready": {"reply", "match", "unknown", "revalidate", "cancel"},
            "checked": {"reply", "match", "unknown", "consume", "cancel"},
            "consumed": {"cancel"},
        }
        for state, valid_operations in allowed.items():
            for name in self.activation_operations(*self.activation_at(state), version=0, now=8):
                if name not in valid_operations:
                    for invalid_time in (8, float("nan"), 0):
                        with self.subTest(state=state, operation=name, time=invalid_time):
                            ledger, context = self.activation_at(state)
                            before = ledger.snapshot()
                            operation = self.activation_operations(ledger, context, before.version, invalid_time)[name]
                            with self.assertRaises(LedgerError):
                                operation()
                            self.assertEqual(ledger.snapshot(), before)
                for bad_version in (True, -1, 1000):
                    with self.subTest(state=state, operation=name, version=bad_version):
                        ledger, context = self.activation_at(state)
                        before = ledger.snapshot()
                        operation = self.activation_operations(ledger, context, bad_version, 8)[name]
                        with self.assertRaises(LedgerConflict):
                            operation()
                        self.assertEqual(ledger.snapshot(), before)

    def test_valid_opted_in_operations_at_deadline_enter_conservative_terminal_state(self):
        cases = (
            ("unbound", "bind", "intent_expired"), ("unbound", "cancel", "intent_expired"),
            ("bound", "begin", "intent_expired"), ("bound", "cancel", "intent_expired"),
            ("pending", "reply", "create_unknown"), ("pending", "unknown", "create_unknown"),
            ("pending", "cancel", "create_unknown"),
            ("created", "reply", "cleanup_unknown"), ("created", "match", "cleanup_unknown"),
            ("created", "unknown", "cleanup_unknown"), ("created", "cancel", "cleanup_unknown"),
            ("matched", "reply", "cleanup_unknown"), ("matched", "match", "cleanup_unknown"),
            ("matched", "unknown", "cleanup_unknown"), ("matched", "ready", "cleanup_unknown"),
            ("matched", "cancel", "cleanup_unknown"),
            ("ready", "reply", "cleanup_unknown"), ("ready", "match", "cleanup_unknown"),
            ("ready", "unknown", "cleanup_unknown"), ("ready", "revalidate", "cleanup_unknown"),
            ("ready", "cancel", "cleanup_unknown"),
            ("checked", "reply", "cleanup_unknown"), ("checked", "match", "cleanup_unknown"),
            ("checked", "unknown", "cleanup_unknown"), ("checked", "consume", "cleanup_unknown"),
            ("checked", "cancel", "cleanup_unknown"),
            ("consumed", "cancel", "cleanup_unknown"),
        )
        for state, name, expected_state in cases:
            with self.subTest(state=state, operation=name):
                ledger, context = self.activation_at(state)
                before = ledger.snapshot()
                result = self.activation_operations(ledger, context, before.version, 8)[name]()
                self.assertEqual(result.state, expected_state)
                self.assertEqual(result.activation.phase, "blocked")
                self.assertEqual(result.version, before.version + 1)
                self.assertEqual(result.container_id, before.container_id)
                self.assertEqual(result.activation.context, before.activation.context)
                for flag in ("start_authorized", "activate_authorized", "get_authorized", "pdf_authorized"):
                    self.assertIs(getattr(result, flag), False)

    def test_valid_synthetic_activation_never_authorizes_real_start(self):
        ledger, context = self.bound_ledger()
        ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
        checked = ledger.record_revalidation(self.revalidation(context),
                                              expected_version=ledger.snapshot().version, now=6)
        self.assertEqual(checked.activation.phase, "checked")
        self.assertIs(checked.start_authorized, False)
        consumed = ledger.consume_activation(context.challenge_id,
                                              expected_version=checked.version, now=7)
        self.assertEqual(consumed.activation.phase, "consumed")
        self.assertIs(consumed.start_authorized, False)

    def test_ready_mismatch_cannot_advance_to_checked_or_consumed(self):
        for changes in ({"intent_id": "b" * 32}, {"container_id": "d" * 64},
                        {"stage": "fetch"}, {"challenge_id": "8" * 32}):
            with self.subTest(changes=changes):
                ledger, context = self.bound_ledger()
                try:
                    result = ledger.record_ready(self.ready(context, **changes),
                                                 expected_version=ledger.snapshot().version, now=5)
                except LedgerError:
                    result = ledger.snapshot()
                self.assertNotIn(result.activation.phase, ("ready", "checked", "consumed"))
                self.assertIs(result.start_authorized, False)

    def test_denied_or_unknown_authorization_is_absorbing(self):
        for decision in ("deny", "unknown"):
            with self.subTest(decision=decision):
                ledger, context = self.bound_ledger()
                ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
                blocked = ledger.record_revalidation(self.revalidation(context, decision=decision),
                                                       expected_version=ledger.snapshot().version, now=6)
                self.assertEqual(blocked.activation.phase, "blocked")
                with self.assertRaises(LedgerError):
                    ledger.record_revalidation(self.revalidation(context), expected_version=blocked.version, now=7)
                self.assertEqual(ledger.snapshot(), blocked)
                self.assertIs(blocked.start_authorized, False)

    def test_cancel_and_exact_permit_deadline_cannot_consume(self):
        for action in ("cancel", "expired"):
            with self.subTest(action=action):
                ledger, context = self.bound_ledger()
                ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
                checked = ledger.record_revalidation(self.revalidation(context),
                                                       expected_version=ledger.snapshot().version, now=6)
                if action == "cancel":
                    checked = ledger.cancel_activation(expected_version=checked.version, now=7)
                    when = 7.5
                else:
                    when = context.permit_deadline
                try:
                    result = ledger.consume_activation(context.challenge_id,
                                                         expected_version=checked.version, now=when)
                except LedgerError:
                    result = ledger.snapshot()
                self.assertNotEqual(result.activation.phase, "consumed")
                self.assertIs(result.start_authorized, False)

    def test_revalidation_wrong_lease_fields_cannot_authorize(self):
        changes = (
            {"tenant_id": "9" * 32}, {"job_id": "9" * 32},
            {"lease_token": "9" * 32}, {"generation": "9" * 32},
            {"binding_id": "9" * 32}, {"permit_id": "9" * 32},
            {"stage": "fetch"}, {"auth_epochs": (1, 2, 3, 4, 6)},
            {"challenge_id": "9" * 32},
        )
        for fields in changes:
            with self.subTest(fields=tuple(fields)):
                ledger, context = self.bound_ledger()
                ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
                wrong = dataclasses.replace(context, **fields)
                try:
                    result = ledger.record_revalidation(self.revalidation(wrong),
                                                         expected_version=ledger.snapshot().version, now=6)
                except LedgerError:
                    result = ledger.snapshot()
                self.assertNotIn(result.activation.phase, ("checked", "consumed"))
                self.assertIs(result.start_authorized, False)

    def test_late_or_nonmonotonic_revalidation_cannot_authorize(self):
        for now in (4.0, 8.0, float("nan"), float("inf"), True):
            with self.subTest(now=now):
                ledger, context = self.bound_ledger()
                ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
                try:
                    result = ledger.record_revalidation(self.revalidation(context, verified_at=now),
                                                         expected_version=ledger.snapshot().version, now=now)
                except LedgerError:
                    result = ledger.snapshot()
                self.assertNotIn(result.activation.phase, ("checked", "consumed"))
                self.assertIs(result.start_authorized, False)

    def test_consumed_challenge_cannot_be_replayed(self):
        ledger, context = self.bound_ledger()
        ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
        ledger.record_revalidation(self.revalidation(context), expected_version=ledger.snapshot().version, now=6)
        consumed = ledger.consume_activation(context.challenge_id,
                                              expected_version=ledger.snapshot().version, now=7)
        with self.assertRaises(LedgerError):
            ledger.consume_activation(context.challenge_id, expected_version=consumed.version, now=7.5)
        self.assertEqual(ledger.snapshot(), consumed)
        self.assertIs(consumed.start_authorized, False)

    def test_ready_replay_does_not_extend_deadline_or_authorize_start(self):
        ledger, context = self.bound_ledger()
        ready = ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
        try:
            repeated = ledger.record_ready(self.ready(context), expected_version=ready.version, now=7)
        except LedgerError:
            repeated = ledger.snapshot()
        self.assertNotIn(repeated.activation.phase, ("checked", "consumed"))
        self.assertEqual(repeated.expires_at, ready.expires_at)
        self.assertIs(repeated.start_authorized, False)

    def test_cancel_during_create_cannot_be_revived_by_late_reply(self):
        context = self.context()
        ledger = ExperimentLedger(self.spec, now=1, expires_at=10, expected_activation=context)
        ledger.bind_activation(context, expected_version=ledger.snapshot().version, now=1.5)
        ledger.begin_create(expected_version=ledger.snapshot().version, now=2)
        cancelled = ledger.cancel_activation(expected_version=ledger.snapshot().version, now=3)
        self.assertEqual(cancelled.activation.phase, "cancelled")
        try:
            late = ledger.record_create_reply("c" * 64, expected_version=cancelled.version, now=4)
        except LedgerError:
            late = ledger.snapshot()
        self.assertIn(late.activation.phase, ("cancelled", "blocked"))
        self.assertNotEqual(late.activation.phase, "consumed")
        self.assertIs(late.start_authorized, False)

    def test_stale_version_cannot_confirm_authorization(self):
        for invalid in (-1, True, 1.5, "3", 1000):
            with self.subTest(invalid=invalid):
                ledger, context = self.bound_ledger()
                ready = ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
                with self.assertRaises(LedgerConflict):
                    ledger.record_revalidation(self.revalidation(context), expected_version=invalid, now=6)
                self.assertEqual(ledger.snapshot(), ready)
                self.assertIs(ready.start_authorized, False)

    def test_all_explicit_deadlines_are_exclusive(self):
        for which in ("lease_deadline", "permit_deadline", "ledger_deadline"):
            with self.subTest(which=which):
                context = dataclasses.replace(
                    self.context(), lease_deadline=8 if which == "lease_deadline" else 10,
                    permit_deadline=8 if which in ("lease_deadline", "permit_deadline") else 10,
                )
                ledger, context = self.bound_ledger(context)
                ledger.record_ready(self.ready(context), expected_version=ledger.snapshot().version, now=5)
                ledger.record_revalidation(self.revalidation(context), expected_version=ledger.snapshot().version, now=6)
                deadline = 10 if which == "ledger_deadline" else 8
                try:
                    result = ledger.consume_activation(context.challenge_id,
                                                         expected_version=ledger.snapshot().version, now=deadline)
                except LedgerError:
                    result = ledger.snapshot()
                self.assertNotEqual(result.activation.phase, "consumed")
                self.assertIs(result.start_authorized, False)

    def test_invalid_activation_context_is_rejected_before_any_create(self):
        for fields in ({"lease_token": "ABC"}, {"auth_epochs": (1, 2, 3, 4)},
                       {"auth_epochs": (1, 2, 3, 4, True)}, {"stage": "unknown"},
                       {"lease_deadline": float("nan")}, {"permit_deadline": float("inf")},
                       {"lease_deadline": True}, {"permit_deadline": 1}):
            with self.subTest(fields=tuple(fields)):
                invalid = dataclasses.replace(self.context(), **fields)
                with self.assertRaises(LedgerError):
                    ExperimentLedger(self.spec, now=1, expires_at=10, expected_activation=invalid)

    def test_bind_rejects_wrong_expected_lease_identity(self):
        for field in ("intent_id", "tenant_id", "job_id", "lease_token", "generation",
                      "binding_id", "permit_id", "challenge_id"):
            with self.subTest(field=field):
                context = self.context()
                ledger = ExperimentLedger(self.spec, now=1, expires_at=10, expected_activation=context)
                wrong = dataclasses.replace(context, **{field: "9" * 32})
                try:
                    result = ledger.bind_activation(wrong, expected_version=ledger.snapshot().version, now=1.5)
                except LedgerError:
                    result = ledger.snapshot()
                self.assertNotIn(result.activation.phase, ("bound", "ready", "checked", "consumed"))
                self.assertIs(result.start_authorized, False)


if __name__ == "__main__":
    unittest.main()
