"""四窗口的模擬編排契約；沒有程序 adapter、CLI 或正式啟動入口。

本模組只接受測試替身。信號權限仍屬直接子程序 supervisor，觀察 handle
不授權終止或回收後代。快照外的程序未知，因此結果永不證明整組清理。
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class StageEvidence:
    """分開保存階段、直接子程序回收與觀察集合退出的有限證據。"""

    stage: str
    stage_observed: bool
    direct_child_reaped: bool
    observed_descendants_exited: bool | None
    observation_count: int
    observer_resources_closed: bool
    outcome: str
    error_codes: tuple[str, ...]
    whole_group_cleanup: str = field(default="unproven", init=False)


def _coordinate_stage(
    stage, *, supervisor, command, start_kwargs, await_stage, descendants_exited,
    close_observers, reap_timeout=5.0,
):
    """僅以測試替身協調一次窗口，回傳 StageEvidence；不接入 run_stage。

    await_stage(stage) 回傳非空 tuple 觀察 handle；descendants_exited(handles)
    僅確認該集合退出。close_observers() 負責包含部分建立資源的 ledger。
    所有成功旗標必須是 True；各步最多一次，例外只轉成固定錯誤碼。
    BaseException 繼續傳出，但後續清理仍執行。無效參數在任何副作用前拒絕。
    """
    if stage not in ("startup", "ready", "parsing", "output"):
        raise ValueError("unsupported stage")
    if (type(reap_timeout) not in (int, float) or not 0 <= reap_timeout <= 30
            or not isinstance(start_kwargs, dict)):
        raise ValueError("invalid coordination options")

    errors = []
    started = stage_observed = stopped = reaped = resources_closed = False
    observed_exited = None
    handles = ()
    try:
        try:
            started = supervisor.start(command, **start_kwargs) is True
            if not started:
                errors.append("start_rejected")
        except Exception:
            errors.append("start_error")
        if started:
            try:
                observed = await_stage(stage)
                if isinstance(observed, tuple) and observed:
                    handles = observed
                    stage_observed = True
                else:
                    errors.append("stage_missing")
            except Exception:
                errors.append("stage_error")
    finally:
        # nested finally 保證中斷清理的 BaseException 也不能略過最後的資源關閉。
        try:
            try:
                if started:
                    if supervisor.state == "running":
                        stopped = supervisor.request_stop() is True
                        if not stopped:
                            errors.append("stop_rejected")
                    else:
                        errors.append("supervisor_not_running")
            except Exception:
                errors.append("stop_error")
        finally:
            try:
                try:
                    reaped = supervisor.reap(timeout=reap_timeout) is True
                    if not reaped:
                        errors.append("reap_unconfirmed")
                except Exception:
                    errors.append("reap_error")
            finally:
                try:
                    try:
                        if handles:
                            exited = descendants_exited(handles)
                            if type(exited) is bool:
                                observed_exited = exited
                            if exited is not True:
                                errors.append("descendants_unconfirmed")
                    except Exception:
                        errors.append("descendants_error")
                finally:
                    try:
                        resources_closed = close_observers() is True
                        if not resources_closed:
                            errors.append("observer_close_unconfirmed")
                    except Exception:
                        errors.append("observer_close_error")

    outcome = ("observed_only" if stage_observed and stopped and reaped
               and observed_exited is True and resources_closed and not errors
               else "unconfirmed")
    return StageEvidence(
        stage=stage, stage_observed=stage_observed, direct_child_reaped=reaped,
        observed_descendants_exited=observed_exited, observation_count=len(handles),
        observer_resources_closed=resources_closed, outcome=outcome, error_codes=tuple(errors),
    )
