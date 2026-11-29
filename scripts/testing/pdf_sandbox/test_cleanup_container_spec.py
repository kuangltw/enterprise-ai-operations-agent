"""固定 canary 容器規格的純資料契約測試；不使用 Docker 或程序。"""

import dataclasses
import unittest

from cleanup_container_spec import (
    CanaryProfile, CreatedContainerObservation, ExperimentSpec,
    ExperimentSpecError, SpecCheck, check_created_experiment, sleep_canary_profile,
)


EXPECTED = {
    "user": "65534:65534", "entrypoint": ("/usr/local/bin/python3", "-I", "-B", "-c"),
    "cmd": ("import time; time.sleep(2)",), "working_dir": "/tmp",
    "env": (("PATH", "/usr/local/bin:/usr/bin:/bin"), ("LANG", "C.UTF-8"), ("LC_ALL", "C.UTF-8")),
    "healthcheck": ("NONE",), "mounts": (), "binds": (), "volumes_from": (), "image_volumes": (),
    "tmpfs": (("/tmp", "rw,nosuid,nodev,noexec,size=16777216,mode=1777"),),
    "port_bindings": (), "extra_networks": (), "devices": (), "device_requests": (),
    "group_add": (), "sysctls": (), "privileged": False, "auto_remove": False,
    "read_only_rootfs": True, "init": True, "network_mode": "none", "pid_mode": "private",
    "ipc_mode": "private", "uts_mode": "private", "userns_mode": "private",
    "cgroupns_mode": "private", "cap_add": (), "cap_drop": ("ALL",),
    "security_opts": ("no-new-privileges",), "memory": 268435456, "memory_swap": 268435456,
    "nano_cpus": 500000000, "pids_limit": 32, "shm_size": 8388608,
    "restart_policy": "no", "log_driver": "none", "log_options": (),
}


class ContainerSpecTest(unittest.TestCase):
    def setUp(self):
        self.spec = ExperimentSpec(experiment_id="a" * 32, engine_id="engine-local",
                                   image_id="sha256:" + "b" * 64)
        self.observation = CreatedContainerObservation(
            experiment_id="a" * 32, context="desktop-linux",
            endpoint="npipe:////./pipe/dockerDesktopLinuxEngine", engine_id="engine-local",
            image_id="sha256:" + "b" * 64, container_id="c" * 64,
            status="created", profile=sleep_canary_profile())

    def assert_invalid(self, make_pair):
        with self.assertRaises(ExperimentSpecError) as raised:
            spec, observation = make_pair()
            check_created_experiment(spec, observation)
        self.assertNotIn("synthetic-secret", str(raised.exception))

    def test_fixed_profile_and_result_are_frozen_and_non_authorizing(self):
        profile = sleep_canary_profile()
        self.assertIsInstance(profile, CanaryProfile)
        self.assertEqual(dataclasses.asdict(profile), EXPECTED)
        result = check_created_experiment(self.spec, self.observation)
        self.assertIsInstance(result, SpecCheck)
        self.assertEqual(result.container_id, "c" * 64)
        self.assertEqual(result.result, "created_spec_match")
        self.assertIs(result.start_authorized, False)
        self.assertEqual(result, check_created_experiment(self.spec, self.observation))
        for obj, name, value in ((profile, "user", "root"), (self.spec, "engine_id", "other"),
                                 (self.observation, "status", "running"), (result, "start_authorized", True)):
            with self.subTest(name=name), self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(obj, name, value)
        for kwargs in ({"start_authorized": True}, {"result": "approved"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(TypeError):
                SpecCheck(container_id="c" * 64, **kwargs)

    def test_every_profile_field_rejects_drift(self):
        for name, original in EXPECTED.items():
            if type(original) is bool:
                changed = not original
            elif type(original) is int:
                changed = original + 1
            elif type(original) is str:
                changed = original + "-synthetic-secret"
            else:
                changed = original + ("synthetic-secret",)
            with self.subTest(field=name):
                self.assert_invalid(lambda: (self.spec, dataclasses.replace(
                    self.observation, profile=dataclasses.replace(self.observation.profile, **{name: changed}))))

    def test_each_metadata_field_rejects_drift_or_invalid_values(self):
        bad = {"experiment_id": ("d" * 32, "a" * 31, "A" * 32),
               "context": ("remote", ""), "endpoint": ("tcp://synthetic-secret", ""),
               "engine_id": ("other", "", "a b", "x\n", "x" * 129,
                             "x\u200b", "x\u202e", "x\x85", "x\x7f"),
               "image_id": ("sha256:" + "d" * 64, "sha256:" + "b" * 12, "b" * 64),
               "container_id": ("c" * 12, "C" * 64, "sha256:" + "c" * 64),
               "status": ("running", "exited", "CREATED")}
        for field, values in bad.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assert_invalid(lambda: (self.spec, dataclasses.replace(self.observation, **{field: value})))

    def test_spec_and_observation_cannot_agree_on_remote_or_bad_identity(self):
        for field, value in (("context", "remote"), ("endpoint", "tcp://synthetic-secret"),
                             ("experiment_id", "short"), ("image_id", "short"),
                             ("engine_id", "bad engine")):
            with self.subTest(field=field):
                self.assert_invalid(lambda: (dataclasses.replace(self.spec, **{field: value}),
                                             dataclasses.replace(self.observation, **{field: value})))

    def test_strict_boolean_and_integer_types(self):
        for field in ("privileged", "auto_remove", "read_only_rootfs", "init"):
            with self.subTest(field=field):
                self.assert_invalid(lambda: (self.spec, dataclasses.replace(
                    self.observation, profile=dataclasses.replace(self.observation.profile,
                                                                 **{field: int(EXPECTED[field])}))))
        for field in ("memory", "memory_swap", "nano_cpus", "pids_limit", "shm_size"):
            for value in (True, float(EXPECTED[field])):
                with self.subTest(field=field, value=value):
                    self.assert_invalid(lambda: (self.spec, dataclasses.replace(
                        self.observation, profile=dataclasses.replace(self.observation.profile, **{field: value}))))

    def test_rejects_nested_mutable_and_unexpected_env_or_image_defaults(self):
        changes = ({"env": [["PATH", "/usr/local/bin:/usr/bin:/bin"]]},
                   {"env": (("PATH", "/usr/local/bin:/usr/bin:/bin"), ["LANG", "C.UTF-8"])},
                   {"env": EXPECTED["env"] + (("LANG", "C.UTF-8"),)},
                   {"env": EXPECTED["env"] + (("EXTRA", "synthetic-secret"),)},
                   {"mounts": []}, {"tmpfs": ({"/tmp": "rw"},)},
                   {"healthcheck": ("CMD", "true")}, {"image_volumes": ("/data",)})
        for change in changes:
            with self.subTest(change=change):
                self.assert_invalid(lambda: (self.spec, dataclasses.replace(
                    self.observation, profile=dataclasses.replace(self.observation.profile, **change))))

    def test_tuple_nesting_and_length_are_bounded_before_recursive_validation(self):
        deeply_nested = "synthetic-secret"
        for _ in range(2000):
            deeply_nested = (deeply_nested,)
        invalid_values = (
            deeply_nested,
            ((("synthetic-secret",),),),
            tuple("x" for _ in range(9)),
            (tuple("x" for _ in range(9)),),
        )
        for index, value in enumerate(invalid_values):
            with self.subTest(case=index):
                with self.assertRaises(ExperimentSpecError):
                    values = dict(EXPECTED)
                    values["env"] = value
                    CanaryProfile(**values)

    def test_missing_extra_and_wrong_object_types_rejected(self):
        with self.assertRaises(TypeError):
            ExperimentSpec(experiment_id="a" * 32)
        with self.assertRaises(TypeError):
            CreatedContainerObservation(experiment_id="a" * 32)
        with self.assertRaises(TypeError):
            ExperimentSpec(experiment_id="a" * 32, engine_id="engine", image_id="sha256:" + "b" * 64,
                           unknown="synthetic-secret")
        for make_pair in (lambda: (object(), self.observation), lambda: (self.spec, object()),
                          lambda: (self.spec, dataclasses.replace(self.observation, profile=object()))):
            with self.subTest(case=make_pair):
                self.assert_invalid(make_pair)

    def test_custom_equality_and_dto_subclasses_cannot_spoof_values(self):
        class AlwaysEqual:
            def __eq__(self, other):
                return True

        class TextSubclass(str):
            pass

        class SpecSubclass(ExperimentSpec):
            pass

        class ObservationSubclass(CreatedContainerObservation):
            pass

        class ProfileSubclass(CanaryProfile):
            pass

        for make_pair in (
            lambda: (self.spec, dataclasses.replace(self.observation, engine_id=AlwaysEqual())),
            lambda: (self.spec, dataclasses.replace(self.observation, engine_id=TextSubclass("engine-local"))),
            lambda: (self.spec, dataclasses.replace(self.observation, profile=dataclasses.replace(
                self.observation.profile, network_mode=AlwaysEqual()))),
            lambda: (SpecSubclass(**dataclasses.asdict(self.spec)), self.observation),
            lambda: (self.spec, ObservationSubclass(**{field.name: getattr(self.observation, field.name)
                                                        for field in dataclasses.fields(self.observation)})),
            lambda: (self.spec, dataclasses.replace(self.observation, profile=ProfileSubclass(**EXPECTED))),
        ):
            with self.subTest(case=make_pair):
                self.assert_invalid(make_pair)


if __name__ == "__main__":
    unittest.main()
