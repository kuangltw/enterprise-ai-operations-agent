# 當前交接摘要

## 最新狀態（2026-12-26）

- **W5-0025 壓力測試完成**（只有測試、測試腳本與文件變更；已合併進本機 `main`，**尚未推送**，推送需使用者授權）。[證據](TEST_EVIDENCE.md#2026-12-26-w5-0025-壓力測試綁定程式快照-3b0dd16-與-a555c67)、[進度](PROGRESS.md#2026-12-26-w5-0025-壓力測試分支-devw5-0025-stress)
  - 原訂驗收條件通過：completed 100 萬筆時空掃描 0.5 ms、待登錄 1,000 筆時 8.5 ms，都不隨存量成長；固定成本約 220～280 ms。
  - **新缺陷（P2，OPEN）**：待登錄 100 萬筆時取第一頁 20.3 秒，超過 5 秒逾時。[說明與修正選項](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)
  - **待使用者決定**：是否另立工作包以新 Migration 改寫候選查詢（建議選項 A）。決定前維持部署限制：預期存量超過約 5 萬筆且尚未啟用 Registrar 的部署不要啟用。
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
