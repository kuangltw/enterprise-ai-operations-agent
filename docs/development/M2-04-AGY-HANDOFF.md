# AGY 接手 M2-04-B

A 已於 `2d8168131f4df515bb577d5632f1aaa905953a4d` 獨立開發驗收 PASS，專案負責人正式放行 B。以下 B 指令為現行交接；文末 A 指令為歷史紀錄。


## AGY 接手 M2-04-B

在 `dev/m2-04` 確認 HEAD 包含已驗收產品提交 `2d8168131f4df515bb577d5632f1aaa905953a4d` 與本次文件結案提交，核對工作樹、暫存區及差異。先讀 `AGENTS.md`、`README.md`、`AUTONOMOUS_LOOP.md`、`CURRENT_STATE.md`、`PROGRESS.md`、`TEST_EVIDENCE.md`、M2-04 決策、計畫、I/O 契約、驗收矩陣、ADR 0007、安全政策、API 契約與適用 M2-03 向量契約。正式基準為既有核准文件，不重開已核准決策。

1. 依 AGENTS 初評 Tenant／ACL、安全、交易、Migration、並行、重試與復原風險，必要時由唯讀 `pro` Architect 與 Security Reviewer 分別完成前置審查；保留實際啟動、角色、模型、權限、審查範圍及結論證據。實作後對完整差異重評並執行對應獨立覆核與重大發現重驗。
2. 先驗證既有固定 BGE-M3 ONNX 的 Dense／Sparse 能力，以官方固定模型輸出對照 Sparse token 與權重，記錄資產、處理方式及數值誤差。若資產不能承接，提供實測證據與最小必要調整方案，等待決策，不自行擴張架構。
3. 實作單一 Hybrid Build，重用 Vector Worker、受控 runner、Permit、Fence、Manifest 及既有對帳生命週期；以必要向前 Migration、Hybrid Profile、Collection 與持久雙向量支援完成接線，維持 dense-only v1 雜湊、點位、歷史資料及重播相容。不得建立獨立 Sparse Sidecar、第二套 Worker／Permit／Fence／Manifest。
4. 將真實 Hybrid 完成與完整讀回對帳證據接至 A 的發布機制；未完成、缺向量、錯配或狀態不明不得發布。固定已發布版本與 build，候選或 rebuild 不得自行切換。A 的 fixture 不能當成真實 Hybrid 完成。
5. 以 Qdrant 1.13.6 官方 Query API 在同一 collection 執行 Dense／Sparse 過濾 prefetch 與 RRF，完成 Search API。重用 `knowledge_auth.py`；由 PostgreSQL 權威驗證 Tenant、Session、Membership、Role、ACL、版本、已發布 build／revision、point 與 Chunk，取文及回覆放行依正式契約重驗。不得擴大 Runtime 對原文或受保護資料表的直接權限，不得使 A 的 ACL 撤權、版本切換與 strict_all 安全契約退化。
6. 執行驗收矩陣 B1–B4、A 真實 Hybrid 發布及受影響授權／上傳／向量回歸；涵蓋真 PostgreSQL／Qdrant 部分寫入、缺失、錯配、結果不明、重啟對帳、v1 相容、撤權及跨租戶隔離。依 AGENTS 同步 OpenAPI、Contract Test、必要 Migration 與進度證據；明確列出 fixture、mock、實際服務、跳過及失敗，不以測試替身宣稱真實整合通過。
7. 0022 曾在開發期修訂同一 revision：未套用 0022 的庫可升至修正版；已套用修正版者維持現狀；已套用舊版者 `alembic upgrade head` 不會更新函式。可拋棄的開發測試庫可重建；若有必須保留資料的舊版庫，先制定資料保全向前升級方案，評估與 B 的必要 Migration 一併處理，驗證存量與權限。不得刪除存量或宣稱已升級。
8. 僅開發 B；不重新討論病毒掃描政策或 Build vs. Buy，不實作 C 的 Ask、Ollama、生成回答或引用組裝，不部署正式環境。依 AGENTS 執行測試、差異複評、雙角色獨立覆核、暫存區 Gitleaks 與 Hook，建立繁體中文本機功能 Commit，回報基準、測試及剩餘風險，交 Codex 獨立驗收。不得自行 push、merge 或刪除分支。

## 歷史：AGY 接手 M2-04-A

按序讀 [AGENTS](../../AGENTS.md)、[交接摘要](CURRENT_STATE.md)、[決策](M2-04-DECISIONS.md)、[開發計畫](M2-04-PLAN.md)、[I/O A](M2-04-IO-CONTRACT.md#a發布文件版本與查詢授權)、[HTTP 契約](../api/CONTRACT.md)、[安全政策](../security/SECURITY.md)及[驗收矩陣 A1–A5](M2-04-ACCEPTANCE.md)。核對待接手的本機文件提交及乾淨工作樹。正式開發分支為 `dev/m2-04`，由 AGY 按授權從規格提交啟動。

> **AGY 交接指令**
>
> 只實作 M2-04-A。先針對現行 `0006`／`0007`、`0012`～`0018` 及 `0021` 檢查資料與鎖順序，提交前置設計，說明實際授權風險。這一包命中租戶／ACL、資料交易、Migration、並行與恢復強制升級。依 AGENTS 使用對應唯讀 Gemini `pro` 角色，保留可核查的啟動證據與審查結果。正式文件已核准的方向可沿用，具體 SQL 及角色權限差異須先覆核。
>
> 先完成 A1，重用既有上傳流程加新版本操作，處理租戶內鍵範圍、動作與文件綁定、失敗換鍵及不可變解析 grant。再完成 A2，加入固定發布關聯、Owner 受控發布與查詢授權。使用向前 Migration，保留舊版本和原上傳／恢復契約。先就發布、撤權和版本號配置取得可重現資料庫證據。在 A 階段用隔離 Hybrid 完成 fixture 驗介面，B 才用真實 Hybrid 證據完成產品接線及回歸。
>
> 更新 OpenAPI、Contract Test、CURRENT_STATE、PROGRESS 及 TEST_EVIDENCE。執行 A1–A5、受影響的上傳與解析回歸，記錄命令、SHA、實跑結果、跳過及風險。依實際差異重評並獨立覆核，通過暫存區 Gitleaks 和 Hook 後，建立本機繁中功能 Commit。提交完成位置與測試證據給 Codex 獨立驗收，等待進入 B 的交接。
>
> 企業內部授權來源採 ADR 0007。測試及版本庫使用合成資料。不要加入掃描基建，不要改寫歷史 Migration、放寬已發布版本的換鍵、改用任意 actor、授與直接原文表權限、或開發 B–D。差異若需偏離決策，先留下新證據、影響與替代方案供核定。依專案政策禁止自動推送、合併及部署。
