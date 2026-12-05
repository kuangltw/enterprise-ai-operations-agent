# M2-04-C P3 待辦追蹤

- 狀態：已結案（2026-12-06）。四項 P3 均已處置並有證據；非阻斷。
- 來源：2026-12-06 第 3 輪同模型獨立審查（備援）與主代理自評。
- 已驗收的程式快照：`5747cec`（`APPS_TREE=75813e6`），證據見 [TEST_EVIDENCE](../TEST_EVIDENCE.md#2026-12-06-m2-04-c-真實環境完整重驗第-3-輪綁定程式快照)。
- 第 1、2、4 項會改到 `apps/api/`，修正後必須以新快照重跑 C 的完整真實驗收。沒有重跑，不得沿用 `75813e6` 的證據。

## 1. 期限監看「到期」與 `finally`「關閉」之間有競態

- 位置：`apps/api/src/ollama_adapter.py` 的 `_DeadlineWatchdog`（`cancel()`、`run()`），以及 `OllamaChatClient._request` 的 `finally`。
- 現象：`cancel()` 只設旗標，沒有和 `_on_expire` 互斥。監看執行緒剛通過檢查時，可能在 `sock.close()` 之後才呼叫 `shutdown`。
- 影響：
  - 通常只會得到 `EBADF`，例外被吞掉。
  - 在微秒級時間窗內，若原本的 fd 號碼已被其他連線重用，`shutdown` 會打到別的連線。
  - 舊版 `threading.Timer` 也有同樣的時間窗，不是 `5747cec` 引入的。
- 修正方向（二擇一）：
  - 以鎖保護 cancel 與 expire；cancel 之後保證不再呼叫 `_on_expire`。
  - 或在 `sock.close()` 前，以 `_sleep_until(lambda: not watchdog.is_alive(), …)` 等監看執行緒結束（最多約 20ms）。
- 驗收條件：
  - 新增單元測試，在 cancel 與 expire 交錯時，確認關閉後不會呼叫 `shutdown`。
  - C 的完整真實驗收以新快照重跑通過。
- 處置與證據：以鎖統一 `cancel()` 與到期回呼（`ed31550`）；run7（`dc7a121`）p0 全過；修正前監看實作搭配目前測試（p0f-neg）如預期失敗（`cancel()` 在回呼執行中提前返回）。

## 2. 時鐘倒退回歸測試的判定偏寬鬆

- 位置：`apps/api/tests/test_m2_04_c_ask_unit.py` 的 `test_deadlines_hold_across_real_clock_steps`。
- 現象：
  - 以 `abs(off1 - off0) > 0.05` 計算跳動次數，往前跳也會計入。在只會往前跳的環境，可能沒有任何倒退也滿足 `jumps >= 2`，造成偽通過。
  - 倒退幅度小於約 0.3 秒時，門檻 1.3／0.6 秒分辨不出來。這是已知限制。
- 修正方向：改為只計倒退（`off1 - off0 < -0.05`），斷言訊息註明偵測下限。
- 驗收條件：
  - WSL2 上修正後的程式通過。
  - 以修正前快照（`27c9e22`）做負向對照，仍然失敗。
  - 負向對照的日誌封存。
- 處置與證據：改為只計倒退，且要求至少 2 次倒退、每次幅度 ≥ 0.35 秒（`ed31550`）；run7 p0b 通過（3 次倒退，`chat_max` 1.002 s）；負向對照 p0b-neg（`27c9e22`＋目前測試）如預期失敗（`assert 2.94 < 1.3`），證據見 run7。

## 3. C 單元測試未在 Python 3.12 實跑

- 現象：
  - 正式映像是 `python:3.12-slim`（`apps/api/Dockerfile`），但 C 的所有實跑都在 WSL Python 3.14.7。
  - Python 3.12 只做過 `compile()` 檢查，因為 Windows 的 Python 3.12 沒有安裝 pytest。
- 影響評估：3.11 起，`time.sleep` 改用 `clock_nanosleep(CLOCK_MONOTONIC)`，語意研判相同，但沒有實測。
- 修正方向：在 `python:3.12-slim` 容器內安裝 `requirements-dev.txt`，執行 `tests/test_m2_04_c_ask_unit.py`；若環境會發生實際時鐘倒退，也一併執行 `RUN_CLOCK_STEP_TESTS=1`。
- 驗收條件：3.12 實跑通過，證據綁定當時的程式快照。
- 處置與證據：p0d 於 `python:3.12-slim`（Python 3.12.16）實跑 C 單元 116 passed／1 skipped，時鐘倒退測試 1 passed（run7，快照 `dc7a121`）。

## 4. 監看執行緒取消測試的時間餘裕偏小

- 位置：`test_deadline_watchdog_is_driven_by_injected_monotonic_clock` 的 `dog2`。
- 現象：期限只有 100ms。主執行緒若在 `start()` 與 `cancel()` 之間被排程延遲超過 100ms，就會偶發失敗。
- 現有證據：p0c 連續 10 次通過，但沒有做高負載測試。
- 修正方向：改用注入時鐘控制到期，不依賴實際經過時間；或拉長期限。
- 驗收條件：在高負載下重複執行沒有失敗。
- 處置與證據：`dog2` 改注入時鐘控制到期（`ed31550`）；run7 p0e 在 16 個忙碌迴圈（load average 19.19）下重複 30 次，每次 5 passed。

## 重新評估條件

- 第 1 項：出現連線被意外中斷的紀錄，或 `ollama_adapter.py` 的連線管理要再修改時，提高優先順序。
- 第 3 項：在部署到正式映像前必須完成。
