# M2-04-B WSL2 時鐘倒退與 B2 間歇失敗

狀態為 **Unreproduced / Tracked（未重現／持續追蹤）**，等級 **P3**（非阻斷）。未確認為產品缺陷，不得標示為已修復。

- **發現時點**：M2-04-B 修正期間，B2 整合測試偶發失敗，開發環境為 WSL2 Ubuntu。
- **影響範圍**：`apps/api/tests/test_m2_04_b_postgres_qdrant.py` 的 B2 時序斷言。產品 SQL 與不變條件未受影響，亦未放寬。
- **嚴重度**：P3。資料庫於兩次失敗中皆正確封閉失敗，未見資料損壞或錯誤發布。

## 現象

- (a) `stage_permits_check2`：`ended_at` 12:34:05.398 早於 `issued_at` 12:34:06.566。開發端 tester 起初誤讀為 permit 逾時，Architect 已更正。
- (b) `protect_operation` 拋出「Qdrant 操作狀態不可逆轉或篡改識別欄位」，原始失敗未保留測試名稱。

## 調查紀錄（第 1 輪，上限 2 輪）

本問題目前為第 1 輪，尚未達上限。本輪使用 2 項策略（每輪上限 3 項）。

### 策略 1：靜態分析

- 假設：時間戳取值早於等鎖完成，導致 `ended_at` 早於 `issued_at`。
- 證據：`apps/api/migrations/versions/0020_vector_processing.sql` 中 `issue_stage_permit` 與 `read_chunk_batch` 皆先以 FOR UPDATE 取得鎖，再呼叫 `clock_timestamp()`。
- 結論：排除「取時早於等鎖」。

### 策略 2：時鐘監測

- 方法：監測 405 秒，共 19,920 個樣本，比對 DB 時間、WSL `time.time()` 與 Windows 時鐘。
- 觀察：
  - WSL2 VM 的 CLOCK_REALTIME 每約 32.5 秒往回步進 1.12–1.19 秒，共 13 次。
  - DB 時間與 WSL `time.time()` 差距在毫秒內。
  - WSL 相對 Windows 時鐘呈鋸齒狀漂移。
- 對照：同期 `-k b2` 執行 5 次全部通過。三帳號執行期間又記錄 4 次倒退，B2 全部通過。
- 結論：機制吻合，可能性很高，但未受控重現原始失敗。

## 結論與風險

- 目前最可能的成因為 WSL2 VM 時鐘倒退，但**未受控重現**，因此不宣稱 Fixed（已修復）。
- Codex 雙角色接受列為 P3 環境因素持續追蹤。不修改產品 SQL，亦未依此放寬不變條件。
- 風險：B2 時序斷言在時鐘倒退環境可能間歇失敗，影響測試穩定性；不影響已通過結果的資料安全判定，但通過結果不得用來證明此間歇問題已消失。
- 受影響功能：M2-04-B 的 B2 整合測試。不阻擋無相依關係的小任務。

## 重新調查條件

- 在非 WSL 環境重現失敗；或
- 時鐘倒退修正後，B2 仍失敗。

條件成立時，需記錄原因與新的調查預算，並保留完整測試名稱與 Log／Trace 後再行調查。

## 2026-12-06 相關新證據（M2-04-C，未重新調查）

- M2-04-C 開發時以 `clock_gettime(CLOCK_REALTIME) - time.monotonic()` 實測：WSL2 實際時鐘約每 30 秒倒退約 1.5 秒；`threading.Timer`、`Event.wait`、`Thread.join(timeout)` 的等待會被拉長同樣幅度。見 [TEST_EVIDENCE](../TEST_EVIDENCE.md)。
- 這與上方現象 (a)（`ended_at` 早於 `issued_at` 約 1.17 秒）相符，但 B2 本身沒有重新調查，也沒有受控重現。本問題狀態**不變**，仍為 `Unreproduced / Tracked`。
