# M2-02 單筆實驗 ledger 純資料契約

日期：2026-11-23；2026-11-26 新增 activation 純資料投影。兩者皆僅限記憶體模擬；沒有持久化、Docker、時鐘、程序、監督 ACK 或啟動授權。

## 目的與假設

接續 `c7080b5` 的[固定容器規格](M2-02-CONTAINER-CONTRACT.md)，只用記憶體內模型記錄單筆實驗的建立意圖、未決結果及不可改綁的完整 Container ID。資料來源可信度仍由未來 adapter 另驗；此版本檢查不是真正跨程序 CAS，也沒有全域唯一登錄。另建 ledger／experiment ID 不能被描述為舊 unknown 已解決。

命中復原與隔離安全強制審查，各加分項 0；前置工程設計與安全審查分工完成，修正後仍須兩角色獨立複驗。先 RED 再實作，不連接真實入口。

## 位置、技術與指令

- Python 3.12 標準函式庫，沿用 frozen dataclass、精確型別與固定錯誤風格，不新增套件。
- 新模組 `scripts/testing/pdf_sandbox/cleanup_experiment_ledger.py`，依賴既有容器 DTO／validator。
- 新測試 `scripts/testing/pdf_sandbox/test_cleanup_experiment_ledger.py`，全部是合成資料；不得呼叫 Docker、檔案、時鐘、程序或信號。

```bash
python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p test_cleanup_experiment_ledger.py -v
python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p 'test_cleanup*.py' -q
```

## API 與不可變觀察

`ExperimentLedger(spec, *, now, expires_at)` 只接受精確的 ExperimentSpec。期限／時間是呼叫端以同一可信單調時鐘提供的有限非負 int／float，拒絕 bool、NaN、Inf 與溢位；建構要求 expires_at > now。內部只有單一目前 snapshot，沒有事件儲存或任意操作字串。

`LedgerSnapshot` 為 frozen dataclass，欄位：spec、state、version、expires_at、last_event_at、container_id、reason_code；start_authorized 為 init=False 且永遠 False。reason_code 只能由實作固定字串產生，不保留 observation／例外／環境原文。

2026-11-26 擴充的可選 `activation` 見下節；沒有設定時維持原 API 與期限判斷。`activate_authorized`、`get_authorized`、`pdf_authorized` 同樣固定為 False。

```python
ledger = ExperimentLedger(spec, now=1, expires_at=10)
ledger.begin_create(expected_version=0, now=2)  # 只登記模型中的未決狀態
ledger.record_create_reply(full_id, expected_version=1, now=3)
ledger.match_observation(full_observation, expected_version=2, now=4)
assert ledger.snapshot().start_authorized is False
```

方法為 `snapshot()`、`begin_create(*, expected_version, now)`、`record_create_reply(container_id, *, expected_version, now)`、`match_observation(observation, *, expected_version, now)`、`mark_result_unknown(*, expected_version, now)`，均只處理本機資料，後四者回傳目前 LedgerSnapshot。

## 合成 activation 投影（2026-11-26）

建構時可提供 frozen `ActivationContext`，包含合成 intent、租戶、工作、租約 token、generation、binding、permit、階段、五個授權世代、租約及許可期限與 challenge；這些只供相等性測試，不能證明真實授權。建立後不得改綁或延長期限，有效期限取實驗、租約與許可截止的最小值。

啟用此投影時，須在 `intent` 先 `bind_activation`，再沿原建立／規格比對流程，依序 `record_ready`、`record_revalidation`、`consume_activation`。重驗的 deny／unknown 進入 blocked，`cancel_activation` 進入 cancelled；兩者均不接受晚到事件。所有方法依版本、狀態／phase、時間、輸入順序檢查；合法事件恰逢截止轉保守終態。未設定 activation 的舊 ledger 對新 API 固定拒絕，舊 API 保留原期限語意。

舊 checkpoint 格式不能保存 activation 投影，編碼時明確拒絕；它也會拒絕被竄改的四個操作授權旗標。此切片沒有可信 READY、真實 activation gate、跨程序原子性、晚到程序回收或重啟恢復，不解除正式啟動窗口的 P1 阻擋。

## 狀態與順序

| 目前狀態／事件 | 結果 |
|---|---|
| 建構 | intent、version=0、無 ID |
| intent → begin_create | create_pending，不表示呼叫或允許呼叫 Docker |
| pending → 完整 64 位小寫 hex ID 回覆 | created_bound，唯一一次綁定 ID |
| pending → 壞 ID／mark_result_unknown | create_unknown，無 ID，不猜測 |
| bound → 完整相符 observation | spec_matched |
| bound／matched → 不符／錯型 observation，或不同／壞 ID 回覆 | cleanup_unknown，保留原 ID |
| bound／matched → 相同完整 ID 回覆 | 本機 no-op |
| matched → 完整相符 observation | 本機 no-op |
| bound／matched → mark_result_unknown | cleanup_unknown |
| unknown／intent_expired → 任意寫入 | 固定 blocked 錯誤，不能復活 |
| 其他錯序 | 固定 transition 錯誤，不改狀態 |

表中 pending／bound／matched 是 create_pending／created_bound／spec_matched 的縮寫。match_observation 必須接收精確 CreatedContainerObservation，核對其完整 ID 等於已綁 ID，並以原 spec 重跑 check_created_experiment；不可接受 SpecCheck、verified 布林或成功字串。任一失敗回傳 cleanup_unknown snapshot，不僅拋錯後留下原本可用狀態。

## 版本與期限優先順序

1. expected_version 必須是精確非負 int 且等於目前 version，否則 LedgerConflict（LedgerError 子類）且沒有部分更新。LedgerError／LedgerConflict 只用固定訊息。
2. unknown／intent_expired 是吸收態，拒絕後續寫入。
3. now 無效或早於 last_event_at：intent 可回固定 LedgerError 而不變；pending 轉 create_unknown，bound／matched 轉 cleanup_unknown，保留最後有效時間、原規格、期限及已綁 ID。
4. 有效 now >= expires_at：intent 轉 intent_expired；pending 轉 create_unknown；bound／matched 轉 cleanup_unknown。先處理期限再接受回覆／no-op，晚到資料不能解除 unknown。
5. 真正轉移 version 只加一，last_event_at 更新為該次有效時間；無效時間造成的封閉轉移保留最後有效時間。snapshot／完全 no-op 不增版本、不更新時間；last_event_at 僅是最後一次狀態更新時間，不宣稱追蹤所有讀取或失敗呼叫的時鐘。

stale 呼叫端只能先讀 snapshot，再決定是否以目前版本重套已收到的本機資料；這不是重送 create 許可。期限沒有重設方法。未知狀態沒有自動對帳解除方法；未來受控處置另審。

## 驗證與退出條件

測試須涵蓋合法流程、每種錯序與重複資料、舊／未來／bool 版本、完整 ID 混搭與改綁、假的 SpecCheck／bool／自訂比較／DTO 子類、觀察每種身份與政策漂移、unknown 後晚到正確回覆、各狀態期限前／等於／之後、非法／倒退時間、no-op 無隱藏更新、不可變 snapshot 與固定無原文錯誤。

通過全部受影響純資料／mock 測試、兩角色完整差異複驗、暫存差異／Gitleaks／Hook 後中文提交，不 Push。不能宣稱已驗 durable intent、外部監督存續、跨重啟防重送、實際單寫入者或整組程序清理；這些都不是本切片完成條件。

## 本輪驗證

- 新測試先因缺少模組而 RED；首次實作測試遇到標準庫 `dataclasses.replace` 對 init=False 欄位拋 ValueError，而測試誤期望 TypeError。僅修正測試期望，不改模型行為；直接建構的未知參數仍由 TypeError 拒絕。
- 最終新單檔 **12 tests OK（0.005s）**；主代理 WSL 完整 cleanup discovery **77 tests OK（0.023s）**。subtest 涵蓋每個方法的版本優先、每種吸收態、期限與觀察身份錯配。
- Security Reviewer 獨立新單檔 **12 tests OK（0.004s）**，另 **40 組 unknown 探針通過**；Architect 獨立新單檔 **12 tests OK（0.003s）**，另 **104 個期限／無效時間情境通過**。額外手動探針不計入已保存測試方法數。
- 兩角色最終均通過完整差異，無必要修正；未操作 Docker、程序或檔案。版本只是一個受限記憶體模型的前置條件，沒有擴大為跨重啟或真實監督證據。
