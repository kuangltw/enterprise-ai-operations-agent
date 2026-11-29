"""四窗口編排契約的純模擬測試；不啟動程序、不載入 launcher。"""

import dataclasses
import unittest
from unittest.mock import Mock

from cleanup_stage_protocol import StageEvidence, _coordinate_stage


class StageProtocolTest(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.handles = (object(), object())
        self.supervisor = Mock(state="running")
        self.supervisor.start.side_effect = lambda *a, **kw: self.step("start", True)
        self.supervisor.request_stop.side_effect = lambda: self.step("stop", True)
        self.supervisor.reap.side_effect = lambda **kw: self.step("reap", True)
        self.await_stage = Mock(side_effect=lambda stage: self.step("await", self.handles))
        self.descendants = Mock(side_effect=lambda handles: self.step("observe", True))
        self.close = Mock(side_effect=lambda: self.step("close", True))

    def step(self, name, result):
        self.events.append(name)
        return result

    def run_stage(self, stage="startup", **overrides):
        args = dict(supervisor=self.supervisor, command=["synthetic"], start_kwargs={},
                    await_stage=self.await_stage, descendants_exited=self.descendants,
                    close_observers=self.close, reap_timeout=1.0)
        args.update(overrides)
        return _coordinate_stage(stage, **args)

    def assert_unknown(self, result):
        self.assertNotEqual(result.outcome, "observed_only")
        self.assertEqual(result.whole_group_cleanup, "unproven")

    def test_four_stages_observe_without_claiming_whole_group_cleanup(self):
        for stage in ("startup", "ready", "parsing", "output"):
            with self.subTest(stage=stage):
                self.setUp()
                result = self.run_stage(stage)
                self.assertEqual(self.events, ["start", "await", "stop", "reap", "observe", "close"])
                self.supervisor.start.assert_called_once_with(["synthetic"])
                self.await_stage.assert_called_once_with(stage)
                self.supervisor.request_stop.assert_called_once_with()
                self.supervisor.reap.assert_called_once_with(timeout=1.0)
                self.descendants.assert_called_once_with(self.handles)
                self.close.assert_called_once_with()
                self.assertEqual(result.stage, stage)
                self.assertTrue(result.stage_observed)
                self.assertTrue(result.direct_child_reaped)
                self.assertIs(result.observed_descendants_exited, True)
                self.assertEqual(result.observation_count, 2)
                self.assertTrue(result.observer_resources_closed)
                self.assertEqual(result.outcome, "observed_only")
                self.assertEqual(result.whole_group_cleanup, "unproven")
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    result.outcome = "changed"

    def test_invalid_inputs_have_no_side_effects(self):
        for stage, overrides in [("unknown", {}), ("startup", {"reap_timeout": True}),
                                 ("startup", {"reap_timeout": -1}),
                                 ("startup", {"reap_timeout": 31}),
                                 ("startup", {"reap_timeout": float("nan")}),
                                 ("startup", {"reap_timeout": float("inf")}),
                                 ("startup", {"start_kwargs": []})]:
            with self.subTest(stage=stage, overrides=overrides):
                self.setUp()
                with self.assertRaises((ValueError, TypeError)):
                    self.run_stage(stage, **overrides)
                self.assertEqual(self.events, [])

    def test_whole_group_proven_cannot_be_constructed(self):
        with self.assertRaises(TypeError):
            StageEvidence(stage="startup", stage_observed=True, direct_child_reaped=True,
                          observed_descendants_exited=True, observation_count=1,
                          observer_resources_closed=True, outcome="observed_only",
                          error_codes=(), whole_group_cleanup="proven")

    def test_start_failure_or_exception_still_reaps_and_closes(self):
        for failure in (False, RuntimeError("private start text"), 1):
            with self.subTest(failure=repr(failure)):
                self.setUp()
                self.supervisor.start.side_effect = None
                if isinstance(failure, Exception):
                    self.supervisor.start.side_effect = failure
                else:
                    self.supervisor.start.return_value = failure
                result = self.run_stage()
                self.assert_unknown(result)
                self.await_stage.assert_not_called()
                self.supervisor.request_stop.assert_not_called()
                self.supervisor.reap.assert_called_once_with(timeout=1.0)
                self.close.assert_called_once_with()

    def test_missing_or_failed_stage_still_stops_verified_running_child(self):
        for failure in ((), RuntimeError("private await text"), None):
            with self.subTest(failure=repr(failure)):
                self.setUp()
                self.await_stage.side_effect = None
                if isinstance(failure, Exception):
                    self.await_stage.side_effect = failure
                else:
                    self.await_stage.return_value = failure
                result = self.run_stage()
                self.assert_unknown(result)
                self.supervisor.request_stop.assert_called_once_with()
                self.supervisor.reap.assert_called_once_with(timeout=1.0)
                self.close.assert_called_once_with()

    def test_nonrunning_child_is_never_signalled(self):
        self.supervisor.state = "unconfirmed"
        result = self.run_stage()
        self.assert_unknown(result)
        self.supervisor.request_stop.assert_not_called()
        self.supervisor.reap.assert_called_once_with(timeout=1.0)
        self.close.assert_called_once_with()

    def test_each_cleanup_failure_stays_unknown_and_is_not_retried(self):
        for name in ("request_stop", "reap", "descendants", "close"):
            for failure in (False, RuntimeError("private exception text"), 1):
                with self.subTest(name=name, failure=repr(failure)):
                    self.setUp()
                    operation = {"request_stop": self.supervisor.request_stop,
                                 "reap": self.supervisor.reap,
                                 "descendants": self.descendants, "close": self.close}[name]
                    operation.side_effect = None
                    if isinstance(failure, Exception):
                        operation.side_effect = failure
                    else:
                        operation.return_value = failure
                    result = self.run_stage()
                    self.assert_unknown(result)
                    self.assertEqual(operation.call_count, 1)
                    self.close.assert_called_once_with()
                    self.assertTrue(result.error_codes)
                    self.assertTrue(all(isinstance(code, str) for code in result.error_codes))
                    self.assertNotIn("private exception text", repr(result))

    def test_multiple_failures_do_not_expose_exception_text(self):
        self.supervisor.request_stop.side_effect = RuntimeError("secret-alpha")
        self.supervisor.reap.side_effect = RuntimeError("secret-beta")
        self.descendants.side_effect = RuntimeError("secret-gamma")
        self.close.side_effect = RuntimeError("secret-delta")
        result = self.run_stage()
        self.assert_unknown(result)
        self.assertGreaterEqual(len(result.error_codes), 2)
        for secret in ("secret-alpha", "secret-beta", "secret-gamma", "secret-delta"):
            self.assertNotIn(secret, repr(result))
        self.close.assert_called_once_with()

    def test_base_exceptions_propagate_after_reap_and_close(self):
        for name in ("await", "stop"):
            for kind in (KeyboardInterrupt, SystemExit):
                with self.subTest(name=name, kind=kind):
                    self.setUp()
                    operation = self.await_stage if name == "await" else self.supervisor.request_stop
                    operation.side_effect = kind("private")
                    with self.assertRaises(kind):
                        self.run_stage()
                    self.supervisor.reap.assert_called_once_with(timeout=1.0)
                    self.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
