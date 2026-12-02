# M2-03 Qdrant float32 讀回溢位的對帳紀錄缺口

狀態為 **P3 非阻斷技術債**。於 2026-12-03 最終增量覆核確認，程式基準為 `148fdf7a6a0401c2452b70e13babb349a8f90190`。

- **觸發條件**。Qdrant 讀回的向量欄位包含有限但超出 float32 可表示範圍的數值。轉換會拋出 `OverflowError`，該讀回分支目前捕捉 `ValueError`。[float32 轉換](../../../apps/api/src/qdrant_vector_store.py#L83) · [讀回比對](../../../apps/api/src/qdrant_vector_store.py#L335)
- **Operation 紀錄缺口**。以合成 HTTP 回覆和 SQL 呼叫紀錄驗證，Worker 確實執行 PUT、GET、POST，隨後直接以 `permanent_error` 進入失敗處理，原 `operation_id` 缺少持久化 `mismatch` 或 `read_failed` 紀錄。依資料庫契約，工作失敗、Build 放棄，對帳診斷留有缺口。[Worker 錯誤處理](../../../apps/api/src/vector_index_worker.py#L273) · [資料庫狀態轉移](../../../apps/api/migrations/versions/0020_vector_processing.sql#L1101)
- **現有安全行為與合併判定**。超出 float32 範圍的值無法匹配凍結 Manifest 的合法向量。此路徑已執行讀回並封閉失敗，禁止重送、覆寫、完成 Build 或發布。影響限於已遭拒絕的 Operation 缺少明確對帳結果，故列為 P3，開發驗收維持 PASS。[對帳契約](../M2-03-IO-CONTRACT.md#4-凍結qdrant-寫入與-unknown-對帳)

本次結案只登錄缺陷。後續若排入修正，應將此型別轉換異常記為同一 Operation 的 `point_mismatch`，補驗狀態寫入及零重送、零完成。
