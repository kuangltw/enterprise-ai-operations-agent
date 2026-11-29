# M2-02 有界 checkpoint 與重啟觀察契約

日期：2026-11-23。範圍：固定 flat JSON codec（編解碼器）與保守恢復觀察，**沒有檔案儲存、durable intent、鎖、Docker、目前時鐘或可恢復的操作 actor**。

## 目的與風險

接續 [ledger 純模型](M2-02-LEDGER-CONTRACT.md)，先定義可拒絕污染的版本化資料格式。格式正確不代表來源可信、資料最新或已落盤；舊 checkpoint 的回滾亦無法由此切片偵測。另建 record 不等於舊 unknown 已解決。

初評命中復原／安全強制條件，重要持久化資料契約 +2、原跨重啟規格未明 +2，共 4 分；Architect 與 Security Reviewer 前置審查決定先拆出本純資料切片。規格定義後的差異重評仍保留重要契約 +2 與強制審查，不擴大到實際 store。

## 技術與位置

Python 3.12 標準函式庫，沿用 frozen dataclass／精確型別／固定錯誤。不新增套件。實作為 `scripts/testing/pdf_sandbox/cleanup_checkpoint.py`，測試為 `test_cleanup_checkpoint.py`；不修改既有 ledger 的操作介面、任何真實入口或 daemon。

```bash
python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p test_cleanup_checkpoint.py -v
python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p 'test_cleanup*.py' -q
```

## API 與格式

```python
data = encode_checkpoint(snapshot, clock_domain_id)
checkpoint = decode_checkpoint(data)
observation = assess_restart(checkpoint)
assert observation.resume_authorized is False
```

`Checkpoint(snapshot, clock_domain_id)` 是 frozen DTO；schema_version=1、profile_id='sleep-canary-v1' 為 init=False。snapshot 必須是精確 LedgerSnapshot、spec 是精確 ExperimentSpec。clock_domain_id 為 64 位小寫 hex，僅為呼叫端提供的歷史識別，不宣稱已核對真實 boot／time namespace。

JSON 恰有 14 個 scalar 欄位：schema_version、profile_id、clock_domain_id、experiment_id、context、endpoint、engine_id、image_id、state、version、expires_at、last_event_at、container_id、reason_code。沒有巢狀 object、array 或授權欄位。

- decode 只接受實際 bytes，非空且最多 4096 bytes，先檢長度才解碼。
- UTF-8 嚴格解碼；拒絕 BOM、重複／缺／未知鍵、巢狀結構、尾隨非空白、非法常數、錯型／bool 冒充 int。
- json.loads 前以有界線性掃描拒絕字串外 array／巢狀 object，避免先進入無界解碼遞迴；字串內合法括號、引號 escape 不得誤拒。
- 每個數字 token 至多 64 字元；歷史時間為有限非負 int／float，int 小於 10**64，排除 bool、NaN／Inf／溢位。expires_at > 0。
- encode 與 decode 使用相同語意核對；不能只依 frozen DTO 或一般 equality 信任資料。encode 固定 sort_keys、compact separators、ensure_ascii、allow_nan=False，產生有界 UTF-8 bytes。
- 全部資料／語法／大小錯誤只拋固定 CheckpointError，不把輸入原文保存在例外訊息、參數、底層解碼例外的 context／cause 鏈，也不回退新 intent。捕捉底層錯誤後須離開 except 範圍才建立固定錯誤；單用 raise from None 不足以移除內部例外物件。這不是 traceback frame locals 的清除保證；未來記錄器不得收集區域變數或原始 checkpoint。

## 歷史資料一致性

| state | version | container_id | reason_code |
|---|---:|---|---|
| intent | 0 | None | None |
| create_pending | 1 | None | None |
| created_bound | 2 | 完整 ID | None |
| spec_matched | 3 | 完整 ID | None |
| intent_expired | 1 | None | expired |
| create_unknown | 2 | None | invalid_create_reply／result_unknown／invalid_time／expired |
| cleanup_unknown | 3 或 4 | 完整 ID | container_id_mismatch／observation_mismatch／result_unknown／invalid_time／expired |

身份沿用既有 spec 與完整 ID 格式；所有純量精確核對內建型別。reason=expired 要求 last_event_at >= expires_at，其他合法組合要求 last_event_at < expires_at。若未來新增 ledger 事件／版本語意，須明確更新 schema，不寬鬆吞入新欄位或版本。

## 恢復只產生觀察

`RecoveredObservation(checkpoint, recovery_state, reason_code)` 是 frozen DTO，create_authorized、start_authorized、resume_authorized 均 init=False、固定 False。assess_restart 重驗 checkpoint，不能接受可自訂相等的物件／DTO 子類或偽造成功旗標，也不回傳 ExperimentLedger。

- intent → intent_blocked，原因 intent_requires_store_proof。
- create_pending → create_unknown，原因 pending_result_unknown_after_restart。
- created_bound／spec_matched → cleanup_unknown，原因 bound_cleanup_unconfirmed_after_restart。
- create_unknown／cleanup_unknown／intent_expired → 保留原終止分類，原因 terminal_state_preserved。

原 snapshot 的 ID／version／deadline／原因不改寫；恢復分類不是一筆已持久化的新狀態轉移。此 API 不接受目前 now／boot 參數，不比較或重用任何舊 monotonic 期限，不提供 create／start／cleanup 等操作授權。

## 驗證與退出條件

先 RED 再實作；覆蓋所有合法狀態往返及恢復分類、每欄錯型／缺失／未知／不一致、重複鍵、4 KiB 邊界、數值與深層輸入、壞 UTF-8／截斷／尾隨、字串 escape、偽造 snapshot／DTO 子類、固定錯誤、不可變輸出及授權永 False。全部受影響測試與兩角色差異複驗、暫存掃描／Hook 通過後中文提交，不 Push。

後續 store 仍須另審可信單寫入者 bootstrap、ownership／mode／symlink／檔案身分、有界讀寫、版本防舊覆寫、file fsync → atomic rename → directory fsync 及失敗對帳；本輪 codec 測試不構成以上證據。

來源：[Python 3.12 JSON 文件](https://docs.python.org/3.12/library/json.html)說明不可信 JSON 的資源風險、object_pairs_hook 與 parse_constant；本契約自行加上固定格式、輸入與數值界線，不依賴預設寬鬆行為。

[Python 3.12 例外 context 文件](https://docs.python.org/3.12/library/exceptions.html#exception-context)確認 from None 只控制顯示，底層例外仍可經 context 取得；因此另測例外鏈，不以訊息固定取代此檢查。
