# M2-04 開發計畫

狀態：A 已於產品基準 `2d81681` 開發驗收 PASS，專案負責人已放行 B；B–D 尚未完成。以 `b77680aba96de6feba4959bbf8a0c8f5bb5d4023` 為原程式基準，AGY 接手以含本批文件的本機提交為起點。目標是企業內部授權的文件上傳、版本發布、混合檢索、問答、引用與拒答。技術基準為既有 FastAPI、PostgreSQL、MinIO、BGE-M3、Qdrant `1.13.6` 與本機 Ollama。依 [決策](M2-04-DECISIONS.md)、[I/O](M2-04-IO-CONTRACT.md)、[HTTP](../api/CONTRACT.md)及[驗收矩陣](M2-04-ACCEPTANCE.md)執行。

| 工作包與順序 | 範圍與相依 | 重用／變更邊界 | 通過與估時 |
|---|---|---|---|
| **A** | A1 新版本預約、上傳、恢復。A2 目前發布關聯、Owner 發布及受控查詢授權。兩者共享同一來源鎖定與授權。發布的真實 Hybrid 證據由 B 提供。 | `apps/api/src/documents.py`、`document_uploads.py`、既有驗權與儲存流程。向前 Migration 擴充版本預約與受限發布／讀取。A 只建立 B 可接的證據介面，隔離測試以 fixture 驗證。 | 矩陣 A1–A5。**4–7 人日**，其中基本新版本 API、既有換鍵相容與測試約增 2–3 人日。 |
| **B** | 先作固定資產輸出及數值對照，再延伸同一 Build 雙向量格式、回讀對帳與 Search。依 A 的來源與 publication 契約。 | 重用 `vector_index_worker.py`、現有受控模型 runner、Manifest、Qdrant adapter、Permit／Fence。向前 Migration 保留 v1 並加入 Hybrid Profile、持久資料及必要索引。 | 矩陣 B1–B4，加跑 A 的真 Hybrid 發布。**4–7 人日**。若需另做 Sparse ONNX 匯出與對照，加 1–3 人日。 |
| **C** | 依 A、B 實作 Context Assembly、單一本機 Ollama Adapter、非串流 Ask、引用與拒答。 | 重用 Search 服務與查詢授權。加一個 Adapter、設定與契約測試，無必要 Migration。 | 矩陣 C1–C3。**2–3 人日**。 |
| **D** | A–C 真實整合及故障、競態、品質與效能驗收。 | 既有隔離 PostgreSQL／MinIO／Qdrant、BGE-M3、Ollama、測試 fixture 及驗收證據格式。無必要 Migration。 | 矩陣 D1–D3，回報未執行及失敗範圍。**3–4 人日**。 |

估計共 **13–21 人日**，不含額外模型資產相容處理與目標環境部署等待。Dense-only 只作中間切片。來源政策的必要控制與否定案例先由 A 確認，B 放行最終 Hybrid 查詢，C 才提供完整 Ask。主要風險是既有上傳恢復限制、發布更新 epoch 對在途工作影響、v1 讀回相容與本機模型品質。完整文件管理 UI、多層審核、管理員強制發布、舊版本清理、掃描基建及外部模型均在本期外。

依 [AGENTS](../../AGENTS.md) 對每包先作風險評分，再由相應角色覆核，完成後依實際差異重評。重用 M2-03 驗收證據時核對範圍與基準。Codex 定規格及獨立驗收，AGY 開發、開發端覆核、驗證與本機功能提交。[AGY B 工作包入口](M2-04-AGY-HANDOFF.md#agy-接手-m2-04-b)
