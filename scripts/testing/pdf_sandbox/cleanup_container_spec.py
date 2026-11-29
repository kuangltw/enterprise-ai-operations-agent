"""固定合成容器規格的純資料核對；不提供容器操作或啟動授權。

觀察資料的來源與執行環境仍須由未來獨立的可信 adapter 驗證；此模組不
解析原生 Docker inspect，也不證明監督者接管或核心限制實際生效。
"""

from dataclasses import dataclass, field, fields
import re


class ExperimentSpecError(ValueError):
    """資料驗證或比對失敗；錯誤訊息不包含輸入內容。"""


def _reject():
    raise ExperimentSpecError("invalid container experiment data") from None


def _hex(value, length, prefix=""):
    return (type(value) is str and
            re.fullmatch(re.escape(prefix) + r"[0-9a-f]{" + str(length) + "}", value) is not None)


def _engine_id(value):
    return (type(value) is str and 0 < len(value) <= 128 and
            all(char.isprintable() and not char.isspace() for char in value))


def _immutable(value, depth=0):
    """只接受內建純量與每層最多八項、最多兩層的不可變 tuple。

    有界遍歷避免惡意深層或寬大輸入耗盡資源，並保留固定錯誤語意。
    """
    if type(value) in (str, int, bool):
        return True
    if type(value) is tuple:
        return depth < 2 and len(value) <= 8 and all(
            _immutable(item, depth + 1) for item in value
        )
    return False


def _strict_equal(actual, expected):
    if type(actual) is not type(expected):
        return False
    if type(expected) is tuple:
        return (len(actual) == len(expected) and
                all(_strict_equal(a, b) for a, b in zip(actual, expected)))
    return actual == expected


@dataclass(frozen=True)
class CanaryProfile:
    """合成 canary 的正規化設定；並非原生 Docker inspect 格式。"""

    user: str
    entrypoint: tuple
    cmd: tuple
    working_dir: str
    env: tuple
    healthcheck: tuple
    mounts: tuple
    binds: tuple
    volumes_from: tuple
    image_volumes: tuple
    tmpfs: tuple
    port_bindings: tuple
    extra_networks: tuple
    devices: tuple
    device_requests: tuple
    group_add: tuple
    sysctls: tuple
    privileged: bool
    auto_remove: bool
    read_only_rootfs: bool
    init: bool
    network_mode: str
    pid_mode: str
    ipc_mode: str
    uts_mode: str
    userns_mode: str
    cgroupns_mode: str
    cap_add: tuple
    cap_drop: tuple
    security_opts: tuple
    memory: int
    memory_swap: int
    nano_cpus: int
    pids_limit: int
    shm_size: int
    restart_policy: str
    log_driver: str
    log_options: tuple

    def __post_init__(self):
        if any(not _immutable(getattr(self, item.name)) for item in fields(CanaryProfile)):
            _reject()


def sleep_canary_profile():
    """回傳固定的無宿主掛載合成 sleep profile；不代表目標環境已驗證。"""
    return CanaryProfile(
        user="65534:65534", entrypoint=("/usr/local/bin/python3", "-I", "-B", "-c"),
        cmd=("import time; time.sleep(2)",), working_dir="/tmp",
        env=(("PATH", "/usr/local/bin:/usr/bin:/bin"), ("LANG", "C.UTF-8"), ("LC_ALL", "C.UTF-8")),
        healthcheck=("NONE",), mounts=(), binds=(), volumes_from=(), image_volumes=(),
        tmpfs=(("/tmp", "rw,nosuid,nodev,noexec,size=16777216,mode=1777"),),
        port_bindings=(), extra_networks=(), devices=(), device_requests=(), group_add=(), sysctls=(),
        privileged=False, auto_remove=False, read_only_rootfs=True, init=True, network_mode="none",
        pid_mode="private", ipc_mode="private", uts_mode="private", userns_mode="private",
        cgroupns_mode="private", cap_add=(), cap_drop=("ALL",), security_opts=("no-new-privileges",),
        memory=268435456, memory_swap=268435456, nano_cpus=500000000, pids_limit=32,
        shm_size=8388608, restart_policy="no", log_driver="none", log_options=(),
    )


@dataclass(frozen=True)
class ExperimentSpec:
    """可信呼叫端提供的預期識別；本資料本身不能證明來源或授權。"""

    experiment_id: str
    engine_id: str
    image_id: str
    context: str = "desktop-linux"
    endpoint: str = "npipe:////./pipe/dockerDesktopLinuxEngine"

    def __post_init__(self):
        if (not _hex(self.experiment_id, 32) or not _engine_id(self.engine_id)
                or not _hex(self.image_id, 64, "sha256:")
                or type(self.context) is not str or self.context != "desktop-linux"
                or type(self.endpoint) is not str
                or self.endpoint != "npipe:////./pipe/dockerDesktopLinuxEngine"):
            _reject()


@dataclass(frozen=True)
class CreatedContainerObservation:
    """已正規化的合成觀察，來源可信度須由後續邊界另行確認。"""

    experiment_id: str
    context: str
    endpoint: str
    engine_id: str
    image_id: str
    container_id: str
    status: str
    profile: CanaryProfile

    def __post_init__(self):
        if (not _hex(self.experiment_id, 32) or not _engine_id(self.engine_id)
                or not _hex(self.image_id, 64, "sha256:") or not _hex(self.container_id, 64)
                or type(self.context) is not str or self.context != "desktop-linux"
                or type(self.endpoint) is not str
                or self.endpoint != "npipe:////./pipe/dockerDesktopLinuxEngine"
                or type(self.status) is not str or self.status != "created"
                or type(self.profile) is not CanaryProfile):
            _reject()


@dataclass(frozen=True)
class SpecCheck:
    """有限的資料比對結果；永遠不授權啟動容器。"""

    container_id: str
    result: str = field(default="created_spec_match", init=False)
    start_authorized: bool = field(default=False, init=False)

    def __post_init__(self):
        if not _hex(self.container_id, 64):
            _reject()


def check_created_experiment(spec, observation):
    """核對精確 DTO 與固定設定，只回傳有限的 SpecCheck 資料證據。

    任何資料格式或政策不符均拋 ExperimentSpecError；即使成功也不能
    替代實際 daemon 身分驗證、外部監督接管或啟動授權。
    """
    if type(spec) is not ExperimentSpec or type(observation) is not CreatedContainerObservation:
        _reject()
    if any(not _strict_equal(getattr(spec, name), getattr(observation, name))
           for name in ("experiment_id", "context", "endpoint", "engine_id", "image_id")):
        _reject()
    expected = sleep_canary_profile()
    if any(not _strict_equal(getattr(observation.profile, item.name), getattr(expected, item.name))
           for item in fields(CanaryProfile)):
        _reject()
    return SpecCheck(container_id=observation.container_id)
