# 當前交接摘要

## 最新狀態（2026-12-26）

- **W5-0028（Migration 0028，候選查詢沿佇列逐筆驗權）完成，驗收 CONDITIONAL PASS**；已合併進 `main`，使用者 2026-12-26 核准推送到 `origin/main`（連同 W5-0025 壓力測試成果；未部署）。資料庫最新版本為 `0028_vector_candidate_queue_scan`。[進度](PROGRESS.md#2026-12-26-w5-0028-候選查詢沿佇列逐筆驗權分支-devw5-0028-queue-scan)、[證據](TEST_EVIDENCE.md#2026-12-26-w5-0028-候選查詢沿佇列逐筆驗權綁定程式快照-26b395d)、[設計](W5-0028-DESIGN.md)、[審查](../reviews/w5-0028/IMPLEMENTATION_REVIEW_LOG.md)
  - 修正了 W5-0025 壓力測試發現的 P2 缺陷：待登錄 100 萬筆取一頁由 20.3 秒降到 7～9 ms。以 completed 存量為準的「約 5 萬筆」部署上限解除（開發機量測）。
  - **殘留限制**：佇列中授權已失效的列（成員、使用者、租戶、文件或文件存取清單被更新時產生）不會自動清除，每次輪詢都要走過。警戒 1 萬筆、上限 2 萬筆；實測 5 萬筆時逾時。查核 SQL 在 [GETTING_STARTED](GETTING_STARTED.md#啟用向量工作登錄器m2-05-registrar)。[說明](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)
  - **待使用者決定**：是否實作「清除失效佇列列」等四項提案，以及失效列限制是否仍列為部署阻斷（見進度）。決定前依部署限制查核。主代理建議：實作清除機制，完成前維持部署阻斷；尚未取得使用者決定，不得自行開工。
- **W5-0025 壓力測試完成**（同日稍早，已合併進本機 `main`）。原訂驗收條件通過。[證據](TEST_EVIDENCE.md#2026-12-26-w5-0025-壓力測試綁定程式快照-3b0dd16-與-a555c67)
- 其餘狀態同下方 2026-12-25。

## 前次狀態（2026-12-25）

- **M3 開發驗收 CONDITIONAL PASS，已合併並推送 `main`**（`d86ed6e`，使用者 2026-12-25 核准），程式快照 `566b5ff`。[驗收](../testing/ACCEPTANCE.md#14-m3-erp-與-agent-庫存分析開發驗收)、[證據](TEST_EVIDENCE.md#2026-12-25-m3-erp-與-agent-庫存分析綁定程式快照-566b5ff)、[審查](../reviews/m3/IMPLEMENTATION_REVIEW_LOG.md)。
- **使用者 2026-12-25 決定**：
  1. 以中文為主；英文來源的[翻譯偏差](issues/M3-ASK-TRANSLATION-FIDELITY.md)延後，之後有需要再處理。
  2. 接受 Agent Worker 資料庫權限偏大，[處理方案](issues/M3-WORKER-DB-PRIVILEGE.md)第 1 階段已核准。
- **Worker 權限縮小第 1 階段**（**正式部署前必要**）：**CONDITIONAL PASS，使用者 2026-12-25 核准結案並合併進 `main`**，快照 `2ce95c5`。[設計](M3-WORKER-PRIVILEGE-DESIGN.md)、[驗收](../testing/ACCEPTANCE.md#141-worker-權限縮小第-1-階段)。
- **已知問題**：中文題庫引用正確率 91.9%，未達 95%；變動全部來自英文文件的[翻譯偏差](issues/M3-ASK-TRANSLATION-FIDELITY.md)，開始使用英文文件前須處理。
- 第 2 階段（ERP 簽章移出 Worker）與 M4 均未核准。
- **不得自行進入 M4。** 部署前必要驗收仍待執行（W5-0025 壓力測試已於 2026-12-26 完成，見上方）。

## 更早狀態（2026-12-24）

- **分支**：`main`（W5-0025 已於 2026-12-24 快轉合併並推送，合併時 HEAD `1f3a422`；使用者決定不另開 PR，本機 `dev/w5-0025` 已刪除）；`backup/dev-m2-04-before-msg-rewrite`（改寫 commit 訊息前的歷史備份，刻意保留）。已合併的功能分支與多餘 worktree 已於 2026-12-19 清除。遠端目前只有 `main` 與 `docs/readme-data-limit`（2026-12-26 以 `git ls-remote` 確認）；先前列為待刪的 `origin/dev/m2-04`、`origin/dev/m2-05` 已不存在。
- **已完成**：M2-05 開發結案並合併（PR #5）；W19 Registrar 專用網路（PR #6，已在本機目標環境驗證）；W17 選用的單一租戶 override 與佈建指引；W5 候選查詢空掃描成本量測（約 31 萬筆逾時、10 萬筆每次輪詢約 1.6 秒）。
- **W5-0025（Migration 0025 候選佇列）開發完成，壓力測試延後**（使用者 2026-12-24 決定）：功能測試與備援審查完成，50 萬／100 萬筆效能驗收未做。完成前，預期存量超過約 5 萬筆的部署不要啟用 Registrar（部署阻斷，使用者 2026-12-17 決定）。[進度](PROGRESS.md#2026-12-24-w5-0025-候選佇列開發完成壓力測試延後)、[證據](TEST_EVIDENCE.md#2026-12-24-w5-0025-候選佇列功能回歸綁定程式快照-4699a6a)
- 部署前必要驗收仍未在目標環境執行（見 [ACCEPTANCE](../testing/ACCEPTANCE.md#部署前必要驗收)）。
- 2026-12-07 以前的交接內容（M2-02～M2-05）已移到[歷史交接](CURRENT_STATE_ARCHIVE.md)，其中的數字與待辦可能已被後續工作取代，僅供追溯。
