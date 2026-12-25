# Agent Worker 資料庫權限偏大：風險接受與處理方案

- 狀態：**風險已接受；第 1 階段已核准並進行中（使用者 2026-12-25）**，[設計](../M3-WORKER-PRIVILEGE-DESIGN.md)。第 2 階段為提案，尚未核准。
- 接受範圍：本機開發與 M3 開發驗收。**第 1 階段未完成前不得正式部署**（使用者 2026-12-25 決定）。

## 問題

Worker 的登入同時屬於 `agent_runtime` 與 `agent_run_worker`。前者是 API 的角色，Migration 0012 授予它讀取 `users`（含密碼雜湊），以及新增或修改工作階段、成員與倉庫授權。Worker 若被入侵，影響等同 API 被入侵。

Worker 另外持有 ERP 簽章密鑰，可簽發任何倉庫的唯讀權杖。ERP 沒有寫入端點，因此無法下單或改資料。

## Worker 實際需要的權限

依程式碼盤點（`agent_worker.py`、`agent_flow.py`、`agent_store.py`、`knowledge_auth.py`）：

| 用途 | 資料庫物件 | 目前所需角色 |
|---|---|---|
| 領取、逐步驗權、記錄、保存、失敗 | `agent_ops` 的五個受控函式 | `agent_run_worker` |
| 知識檢索授權 | `document_publication.list_authorized_publications`、`verify_query_chunks` | `agent_runtime` |

也就是說，只為了兩個函式就取得 API 的全部權限。這兩個函式以 `assert_runtime_caller()` 檢查登入身分，只放寬執行權並不夠。

## 處理方案

### 第 1 階段：移除 `agent_runtime`（部署前必要）

新增 Migration 0027，只向前：

1. 把兩個函式的查詢邏輯抽成內部函式，不授權給任何執行角色。原函式保留簽章與登入檢查，改為呼叫內部函式，API 行為不變。
2. 新增兩個 Worker 專用函式，只授權給 `agent_run_worker`。參數是**執行編號與租約**，不接受租戶、使用者或工作階段；函式核對租約有效後，由該筆執行取得身分，再呼叫內部函式。
3. `agent_flow` 改用新函式；`answer_question` 需能注入授權查詢的實作，API 路徑維持原樣。
4. Worker 啟動時檢查登入，若仍屬於 `agent_runtime` 就拒絕啟動。
5. 部署時建立新的 Worker 登入，切換後停用舊登入。

完成後，被入侵的 Worker 不能再讀密碼雜湊、改授權或建立工作階段；知識文件也只能以目前持有租約的執行者身分讀取。

**仍存在的風險**：可持續領取佇列中的新提問（跨租戶），並讀取該提問者有權看的文件；ERP 密鑰的問題不變。

**考慮過但不建議**：直接讓兩個原函式接受 `agent_run_worker`。改動較小，但 Worker 仍可自行指定租戶與使用者，隔離效果較差。

### 第 2 階段：ERP 簽章移出 Worker（視部署需求）

仿照 Qdrant Token Broker，由獨立行程持有簽章密鑰。Worker 以執行編號與租約申請權杖，簽發行程向資料庫確認該筆執行可用的倉庫後才簽發。被入侵的 Worker 便只能查詢手上執行所屬的倉庫。

這會多一個需要部署與監控的行程，且 ERP 目前只有唯讀端點，因此建議等到 M4 加入 ERP 寫入前再做；屆時密鑰外洩的影響會明顯變大。

## 第 1 階段驗收條件

- Worker 登入對 `users`、`sessions`、`memberships`、倉庫授權表的讀寫全部被拒（真實 PostgreSQL）。
- 租約過期、已被接手、已取消或不屬於自己的執行，兩個新函式都拒絕。
- 使用者停用、登出、移除成員、撤銷文件授權後，新函式的結果與原函式一致。
- API 的搜尋與問答回歸全數通過；中文題庫以最終快照重跑。
- 屬於授權與 Migration 變更，依 `AGENTS.md` 須先做資安與架構設計審查，完成後再做獨立實作審查。

## 目前的緩解措施

不連外的專用網路、非 root、唯讀檔案系統、移除所有 Linux capabilities、不持有 JWT 密鑰，且模型輸出不能決定工具、倉庫或執行 SQL。
