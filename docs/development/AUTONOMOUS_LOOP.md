# Codex Desktop 自主開發循環與安全檢查

> 目前本 Repository 採用 Windows 原生 Codex Desktop + Docker Desktop；不強制在 WSL2 開發。本文件是執行政策，並不代表 Codex Desktop 能在任何情況下可靠讀取官方額度百分比。

## 任務順序

以 `docs/development/PROGRESS.md` 與 `docs/testing/ACCEPTANCE.md` 為基準。M1 已於 2026-11-13 有條件驗收通過，可按工作清單從 M2 最小獨立工作開始。**不得一次實作完整 RAG，也不得擅自進入 M3。**

每個可驗收功能工作包（同一安全邊界內可包含相關切片）：
1. 檢查 Git 狀態及當前交接摘要 `CURRENT_STATE.md`（不存在或過時則查閱 `PROGRESS.md`），比對相關規格與既有證據 `TEST_EVIDENCE.md`；僅按需讀取歷史紀錄。
2. 規劃具有明確交付與驗收條件的工作包，界定安全邊界、相依範圍及必要審查；不得把無關任務合併以規避額度或風險門檻。
3. 實作並優先執行新增及受影響的 Unit / Integration / Security Test；依 AGENTS.md 決定是否擴大回歸。
4. 檢查 Git Diff（版本差異）、安全風險與 Regression（回歸錯誤）。
5. 針對 Staged Files（暫存檔案）執行機密掃描，通過後才 Commit（提交）。
6. 更新當前交接摘要及證據索引，保留測試指令、結果、Commit SHA、適用範圍及剩餘風險；歷史證據保留於 PROGRESS.md，避免重複抄錄。
7. 檢查停止條件，再決定是否進入下一項工作。

## 額度停止政策

- 目標保留五小時視窗 **至少 15%** 可用額度；每週剩餘額度不作為停止門檻。
- 只有能取得官方可信數據時，才依剩餘百分比自動判斷。
- 五小時視窗剩餘 ≤ 15%、收到 Rate Limit（速率限制）或需額外付費時，停止啟動新任務；每週視窗即使 ≤ 15% 也不單獨觸發停止。
- **無法可靠取得五小時額度資訊時，每最多兩項小任務就停止，請使用者確認。** 不得猜測剩餘額度，也不應宣稱能在桌面版無限背景循環。
- 疑似機密洩漏、未核准破壞性操作及全域環境風險仍立即停止。新高風險設計先暫停受影響範圍並依 AGENTS.md 審查；可安全修正的問題依核准範圍繼續。三次修復失敗時停止該修復路徑，記錄證據並評估有新依據的替代方案；不得重置 Bug 調查上限。未解除的重大風險維持相關功能與提交封鎖，其他無相依且安全的工作可繼續。
- 尚未完成驗收、一般測試失敗或進度回報本身不構成全域停止條件。

## 測試與證據重用

- 測試前確認本次變更、相依範圍與證據缺口；已有適用證據且未失效時不重跑。輸出預設使用摘要及失敗原因，診斷需要時才讀完整紀錄。
- 針對性測試不得跳過隔離環境、必要安全前置檢查或清理；完整回歸及最終獨立審查仍依既定驗收要求執行。
- 每次回報區分新增功能、新增證據、沿用證據、重跑原因及實質阻礙。僅在有可靠實測數據時記錄 Token 用量。
- M2-02 優先整合正式受控執行路徑。Docker CLI 回覆遺失、daemon 請求未終結及 daemon 完全失聯分開判定；清理未知不得標記成功。原始硬截止與回收契約不降級，架構不具可行性時提出證據及替代設計，取得核准前維持封鎖。

## Git 與安全規則

- 允許在工作區修改、測試及建立經審查的中文 Commit。
- **禁止自動 `git push`、Force Push、`git reset --hard`、`git clean`、`docker compose down -v`。**
- 不得自行修改遠端儲存庫設定或清除歷史。
- 禁止在任何 Git 內容提交 `.env`、Token、API Key、私密金鑰、實際資料庫連線密碼、個資與公司內部資料。
- 檢測到疑似機密時停止，不把內容貼到對話或 Log；由使用者處理輪替與必要的版本歷史清除。
- 只使用 Synthetic Data（合成資料）；模型輸出不能取代後端授權。
- 重要交易需要 Approval（核准）、Idempotency（冪等性）及可復原性。
- 不得略過前置檢查，例如使用 `git -c core.hooksPath=/dev/null commit` 或 `--no-verify`。
- `.gitignore` 只防止未追蹤檔案被加入，已追蹤檔案仍需要人工檢查。

## 本機安裝與啟用（Windows PowerShell）

在專案根目錄操作：

```powershell
# 先確認 Gitleaks 已安裝且可執行
gitleaks version

# 使用 Git 內建 Hook 執行機制，不需額外 Pre-commit 套件
git config --local core.hooksPath .githooks

# 確認設置
git config --local --get core.hooksPath

# 手動執行目前暫存區掃描
python scripts/security/check_staged_secrets.py
```

Gitleaks 安裝：請參考 [官方安裝指引](https://github.com/gitleaks/gitleaks)。如果尚未安裝，Hook 會拒絕含新增／修改檔案的 Commit。Git Hook 設定屬於本機設定，`git clone` **不會自動啟用 Hook**，每台開發電腦需設定一次。

### 兩層防護

1. Local Pre-commit Hook（本機提交前檢查）：阻擋暫存內容中疑似密鑰及高風險檔名。
2. GitHub Actions（遠端持續整合）：對目前程式碼與 Git 歷史進行 Gitleaks 檢查。

**重要：GitHub Actions 會在程式碼上傳後執行，無法代替本機提交前檢查。** 安裝 Hook 前，勿讓 Codex 自動提交。即使兩層掃描均通過，也不能保證完全沒有機密，人工 Code Review（程式碼審查）仍是必要程序。

## Codex Desktop Loop 啟動提示

請遵循 `AGENTS.md` 與本文件。依當前交接摘要及 PROGRESS.md 接續尚未完成的階段，不重做已驗收階段。每個工作包依序執行規劃、實作、測試、Code Review、Gitleaks、Git Commit、更新 PROGRESS.md。禁止自動 Push 或破壞性操作；無法讀取可信五小時額度時最多完成兩項小任務就暫停；五小時剩餘額度 ≤15% 時停止，每週額度不作為停止門檻。先確認本機 Hook 啟用並有可用的 Gitleaks；否則只允許非提交的檢查與安裝說明。每次停止須回報已完成項目、測試、Commit SHA、未提交變更與下一個任務。
