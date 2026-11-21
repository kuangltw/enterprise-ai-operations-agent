# M2-02 未完成工作交接

日期：2026-11-22。此文件供新 Session 接續；**不是 M2-02 驗收或部署授權**。

## 現況與保護範圍

- 文件恢復點：`ce0e68a145ad8ec373d2ed49844727780e6d7a61`。新的交接文件提交識別以 Git 紀錄為準。
- Worker 的 `run_job` 持續 fail closed；`0013`、epoch、grant 均在 `docs/development/drafts/m2-02/`，不得作為正式 Migration 套用。
- 不操作正式資料庫／Bucket、不發送 MinIO 物件 DELETE、不啟用 Cleaner；`waiting_fence` 不表示刪除授權。不自動 Push 或使用破壞性 Git 指令。
- 目前程式、測試與 Migration 草稿仍未納入 Git 提交；本機工作區和另行建立的快照必須一併保留。先檢查 `git status` 與快照，再動任何既有檔案。
- 本機快照：`docs/development/drafts/m2-02-uncommitted-20261122.zip`，包含 29 個當時未提交檔案及每檔 SHA-256 清單；快照本身的 SHA-256 為 `1b20de7b847148635daed995bb4b61415bb78e1869495c91a5c6c01b5c554ab5`。它保存在本機工作區，**不在 Git 提交內**；異機接手需另行安全保存或轉移。建立前對其來源執行 Gitleaks，未發現機密。解開前先核對雜湊，不得覆蓋現有變更。

## 恢復後先檢查

1. 檢查五小時官方額度、Git HEAD／Status、可用 Docker／WSL 與 [PROGRESS.md](PROGRESS.md)。依主人當前指示，五小時剩餘 ≤15% 時停止新工作。
2. 讀取 [授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)、0012、0013／epoch／grant 草稿及現有測試；沿用已有設計，不建立第二套 Worker。
3. 初評命中租戶／ACL、交易與鎖、並行及復原，Migration／約束 +2、跨模組 +2，共 4 分。先核對 Sol High Architect 與 Security Reviewer 的實際模型及推理強度；高風險重大修正須獨立重驗。

## 必須完成的確認清單

- [ ] **grant 偽造防護**：完成並執行 owner／角色閉包、ADMIN-only、NOLOGIN 活躍 backend、完整 grant 偽造與 epoch 漂移負測；強制 grant INSERT 失敗時須證明整筆交易回滾。將修正交 Sol High 獨立複驗。
- [ ] **grant 消費與授權**：可信 Broker 按 ADR 核對原發起者、不可重用授權世代、單租戶綁定、有效儲存鍵與租約；既有工作 fail closed，同鍵重播不刷新授權。補所有撤權／重授、授權取消與兩種提交順序測試。
- [ ] **Parser 清理測試安全**：`scripts/testing/pdf_sandbox/cleanup_experiment.py` 的 `run_stage` 必須維持拒絕。完成 `DirectChildSupervisor` 身分固定失敗的受控回收與未清理狀態；先跑假 `/proc`／pidfd 測試，經 Sol High 複驗後才考慮真實四窗口。不得對來源不明的 PID 發信號。
- [ ] **正式 Parser 隔離**：完成可信啟動器、固定且不含憑證的執行環境、網路／跨工作隔離、CPU／記憶體／程序／輸出／時間上限及強制終止後整組清理；不能把實驗結果視為部署證據。
- [ ] **敏感文字**：驗證 PostgreSQL、Worker、Parser、代理及 APM 在成功、拒絕、逾時與結果不明時均不記錄文件內容；先前提交後例外是模擬，不是真實斷線或故障切換。
- [ ] **端到端與回歸**：以合成 PDF 及隔離 PostgreSQL／MinIO 完成 Upload → Worker → Parser → Chunk；覆蓋多頁、損毀、空白、上限、撤權、世代、競態與復原，並跑上傳／同鍵重試／ACL／登入回歸。不得以合成 `verified=true` 當成 MinIO 驗證。
- [ ] **放行與提交**：依完整差異重評風險並取得可核對模型與強度的 Sol High 獨立審查；同步 Schema、API、架構、驗收與進度。正式化 Migration 前完成全部安全條件。提交前核對 Staged Diff、Gitleaks 與 Git Hook，使用正體中文 Commit，不 Push。

最近測試及其限制以 [PROGRESS.md](PROGRESS.md) 的 2026-11-22 紀錄為準。不要把文件恢復點或隔離原型測試誤認為完整功能驗收。
