# M3 實作設計與計畫

- 狀態：v3（2026-12-25）。v2 通過架構（PASS）與資安（CONDITIONAL PASS）複驗，v3 補入複驗的 P3 建議；見[審查紀錄](../reviews/m3/DESIGN_REVIEW_LOG.md)。依[已核准的 M3 規格](M3-DESIGN.md)細化。**T0～T12 已於 2026-12-25 實作並驗收**，結果見 [ACCEPTANCE §14](../testing/ACCEPTANCE.md#14-m3-erp-與-agent-庫存分析開發驗收)。
- 用途：供 `erp-read`、`tool-registry`、`agent-run` 實作前的資安與架構審查，以及逐項實作。

## 1. 信任邊界

| 邊界 | 控制 |
|---|---|
| 瀏覽器 → API | 沿用現有登入、`X-Tenant-ID` 與 CSRF 標頭 |
| API → 資料庫 | API 登入只屬於 `agent_runtime`，只能經受控函式建立、讀取與取消自己的執行 |
| Worker → 資料庫 | 獨立登入，屬於 `agent_runtime`（知識檢索函式要求）與 `agent_run_worker`（領取與保存） |
| Worker → ERP | 每次呼叫簽發 60 秒權杖；簽章密鑰只放在 Worker 與 ERP，**API 行程不持有** |
| 模型 | 輸入與輸出都不可信；模型只決定問題類型與商品代碼，無法影響工具、倉庫、期間或路徑 |

**Worker 的實際權限很大；使用者 2026-12-25 接受，[處理方案](issues/M3-WORKER-DB-PRIVILEGE.md)待核准。** `agent_runtime` 依 Migration 0012 可讀 `users`（含密碼雜湊），也可新增與修改工作階段、成員資格與倉庫授權；因此能冒用任何使用者讀取其提問與結果。Worker 若被攻破，影響等同 API 被攻破，且能以 ERP 密鑰簽發任何倉庫的唯讀權杖。知識檢索函式要求此成員資格，M3 不拆分既有角色，改以下列方式降低風險：不連外的專用網路、非 root、唯讀檔案系統、沒有 JWT 密鑰，以及模型輸出不能執行任何動作。反方向（API 領取或完成執行）由資料庫權限禁止。

## 2. Demo ERP（`erp-read`）

### 2.1 資料表

新增 EF Core Migration `ErpReadModel`。欄位沿用現有 PascalCase 慣例，數量一律 `numeric(14,3)`。

- `erp_products`：加 `Unit varchar(20) NOT NULL DEFAULT 'PCS'`；`Sku` 加上 §4.5 的格式 CHECK，違規資料在升級時就會被指出。
- `erp_inventory`：加 `BackOrdered NOT NULL DEFAULT 0`；CHECK 全部非負且 `Reserved <= OnHand`。既有資料違反時 Migration 失敗，不自動修改資料。
- `erp_suppliers`：`Id`、`Name`、`LeadTimeDays`（0～365）。
- `erp_replenishment_policies`：主鍵 `(WarehouseId, ProductId)`、`SupplierId`、`SafetyStock`、`TargetStock`、`Moq`、`PackSize`；CHECK `PackSize > 0`、其餘非負。
- `erp_sales_orders`：`Id`、`WarehouseId`、`Status`（`pending`／`shipped`／`cancelled`）、`ShippedAt`；CHECK `Status = 'shipped'` 與 `ShippedAt IS NOT NULL` 必須同時成立或同時不成立。索引 `(WarehouseId, ShippedAt)`。
- `erp_sales_items`：主鍵 `(SalesOrderId, ProductId)`、`Quantity > 0`。
- `erp_purchase_orders`：`Id`、`WarehouseId`、`SupplierId`、`Status`（`open`／`partially_received`／`received`／`cancelled`）、`OrderedAt`。索引 `(WarehouseId, Status)`。
- `erp_purchase_items`：主鍵 `(PurchaseOrderId, ProductId)`、`OrderedQty > 0`、`0 <= ReceivedQty <= OrderedQty`。

新表的外鍵一律 `RESTRICT`；同一 Migration 把 `erp_inventory` 現有兩個 `CASCADE` 外鍵也改為 `RESTRICT`，避免刪除主檔時連帶刪除庫存。升級說明附上檢查違規資料的 SQL。

### 2.2 服務驗證

- 套件：`Microsoft.IdentityModel.JsonWebTokens`。固定 HS256、`typ` 必須為 `erp-service+jwt`、`iss=agent-worker`、`aud=demo-erp`，與使用者 JWT 完全不同。
- 必要宣告：`iss`、`aud`、`iat`、`exp`、`jti`、`tenant_id`、`run_id`（後三者為 UUID）、`tool`（單一字串）、`warehouse`（單一代碼，1～50 字；只含本次查詢的倉庫）。`exp - iat` 必須為 1～60 秒；時鐘容許差 5 秒。
- 密鑰：`ERP_SERVICE_SIGNING_KEY`，至少 32 位元組，且不得以 `change-` 開頭。不符時服務仍可啟動並通過健康檢查，但所有 `/internal` 請求回 `503 SERVICE_AUTH_NOT_CONFIGURED`。
- 驗證由路由之後、參數繫結之前的中介層執行，工具名稱取自端點 metadata。所有 `/internal` 路徑（含不存在的路徑）都先驗證權杖。啟動時列舉端點，任一 `/internal` 端點未宣告工具名稱即拒絕啟動。倉庫比對在參數檢查後、資料庫存取前執行。
- 錯誤：權杖無效 `401 UNAUTHENTICATED`；工具或倉庫不符、倉庫不存在一律 `403 FORBIDDEN`，訊息相同。
- `jti` 不做防重放：端點全部唯讀、有效期 60 秒且限定工具與倉庫。M4 新增寫入時必須重新評估。
- 日誌只記 `run_id`、`jti`、工具、狀態碼與耗時，不記權杖、密鑰與回應內容。

### 2.3 查詢

- 一次請求只查一個倉庫。參數：`warehouse_code`、`sku`（可重複，最多 50 個）、`cursor`（上一頁最後一個 SKU）、`limit`（1～200，預設 200）、`as_of`（選填，規則見下）；銷售與補貨另有 `period_days`（7～90，預設 30）。未知參數、重複的單值參數與格式錯誤回 `400 INVALID_REQUEST`。
- 每次請求使用單一 `REPEATABLE READ` 交易並設為 `READ ONLY`，`statement_timeout` 4 秒。同一商品的所有輸入都在同一列、同一快照中取得，因此跨頁不會重複計算同一批貨。
- `as_of` 取自 ERP 的 `TimeProvider`，於交易內第一個查詢之前決定。呼叫端可帶入先前回應的 `as_of`（須在過去 5 分鐘內，且最多晚於現在 5 秒，以容許主機時鐘倒退）；**同一次執行的所有倉庫與分頁共用第一個回應的值**，使銷售期間一致。庫存仍為讀取當下的值。
- 回應外層：`{"as_of","warehouse_code","items","next_cursor"}`。數量為固定三位小數字串，不受主機語系影響。

| 端點 | 每列內容 |
|---|---|
| `snapshot` | `sku,name,unit,on_hand,reserved,backordered,available,row_version` |
| `sales/summary` | `sku,name,unit,quantity`；只含期間內有出貨者 |
| `purchases/open` | `sku,name,unit,open_quantity,order_count` |
| `replenishment/inputs` | 庫存欄位、`open_incoming`、`sold_quantity`、`policy`（可為 `null`；含供應商名稱、交期、安全庫存、目標庫存、MOQ、包裝數） |

- 補貨輸入涵蓋啟用中、且在該倉庫有庫存列或補貨設定的商品；沒有庫存列時庫存各欄為 0。
- 分頁以 SKU 的 `C` 定序比較，避免資料庫語系造成跳頁。
- 查無資料的 SKU 由呼叫端比對，ERP 不說明該 SKU 是否存在於其他倉庫。

### 2.4 合成資料與 OpenAPI

- 指令：`dotnet EnterpriseDemoErp.dll seed-demo [--as-of <ISO 時間>]`。以固定 UUID 建立，只刪除並重建這些固定 ID 的資料，單一交易；代碼已被其他資料使用時失敗並回滾。執行後結束，不啟動 HTTP。
- 內容包含規格 §3.3 的三個案例、資料不足、設定矛盾、缺貨、部分收貨、與未授權倉庫 `WH-900`。資料離期間邊界至少 1 天；精確邊界只在 xUnit 以固定時鐘測試。
- `Microsoft.AspNetCore.OpenApi` 只在 Development 環境開放 `/openapi/v1.json`。基準檔存於 `docs/api/erp-openapi.json`，xUnit 比對產生結果，Python 測試比對工具模型。

## 3. 工具註冊中心（`tool-registry`）

- `erp_tools.py` 以不可變的對照表登錄四個工具：名稱、路徑、可用參數、Pydantic 回應模型（`extra="forbid"`）。未登錄的名稱拋出 `UnknownTool`。
- `ErpClient.call(tool, authorizer, warehouse, params)` 的 `authorizer` 是可重複呼叫 `authorize_step()`（§4.3）的物件，不是已產生的授權。每次嘗試與每一頁都先呼叫它，確認倉庫仍在授權清單內。
- HTTP 用 `httpx`：不跟隨重新導向、不讀代理環境變數。`ERP_BASE_URL` 只接受部署設定的 `http`／`https` 主機，不得含帳密、路徑、查詢或片段。
- 期限：每次嘗試以單調時鐘計 5 秒總時限，串流讀取並在超過 1 MiB 時中止；同時受整體執行期限限制。
- 重試：連線失敗、逾時與 `503` 最多再試 2 次，間隔 0.2、0.5 秒。**每次嘗試都重新授權並簽發新權杖。** `4xx`、格式錯誤與超量不重試。
- 倉庫代碼超過 50 字或 ERP 回 `403` 時，以 `ERP_WAREHOUSE_UNAVAILABLE` 失敗並指出是哪個已授權倉庫，提示聯絡管理者。
- 回應驗證：倉庫必須等於請求值；SKU 須符合 §4.5 的格式、在請求範圍內、遞增且不重複；`next_cursor` 必須等於最後一個 SKU。違反時以 `ERP_CONTRACT_VIOLATION` 失敗。
- 每次執行累計最多 500 列；超過以 `RESULT_TOO_LARGE` 失敗並請使用者縮小範圍。
- 紀錄只含工具名稱、狀態、嘗試次數、列數與耗時。`httpx` 與 `httpcore` 的日誌等級設為 WARNING 以上，因其 INFO 日誌會輸出含倉庫與商品代碼的完整網址。

## 4. Agent 執行（`agent-run`）

### 4.1 Alembic 0026

新增 NOLOGIN 角色 `agent_run_owner`、`agent_run_worker` 與 Schema `agent_ops`。沿用 0018～0025 的維護視窗、共享鎖 `1201201`、Preflight 與 Postflight 慣例，禁止離線模式與降版。

**權限：**

- `agent_runtime` 與 `agent_run_worker` 沒有 `agent_ops` 資料表的任何權限，只有各自函式的 `EXECUTE`。
- 所有 `agent_ops` 資料表與函式由 `agent_run_owner` 擁有，**不得留在遷移帳號（superuser）名下**。
- `agent_run_owner` 對既有資料表只有下列欄位權限；`UPDATE` 僅供 `FOR SHARE` 鎖定，函式不修改這些資料：

| 資料表 | SELECT 欄位 | UPDATE 欄位 |
|---|---|---|
| `users` | `id, status` | `id` |
| `sessions` | `id, user_id, revoked_at, expires_at` | `id` |
| `tenants` | `id, status` | `id` |
| `memberships` | `tenant_id, user_id, role` | `tenant_id` |
| `membership_warehouse_scopes` | `tenant_id, user_id, warehouse_code` | `tenant_id` |

- 內部函式（`assert_member`、`assert_caller`、收斂）不授權給任何執行角色。
- 每個對外函式先執行 `assert_caller(kind)`：隔離等級為 READ COMMITTED、未使用 `SET ROLE`、登入不是特權角色，且不是 `agent_run_owner` 成員。API 函式要求 `agent_runtime` 成員；Worker 函式要求 `agent_run_worker` 成員。
- `agent_run_worker` 成員也能呼叫 API 函式（見 §1）。部署指引要求 API 登入不得是 `agent_run_worker` 成員，API 的執行紀錄端點於啟動後首次使用時檢查，不符即回 `503`。
- Postflight 逐項核對擁有者、`search_path`、函式與資料表 ACL，以及上表的欄位權限，多或少都失敗。

**鎖序：** `1201201`（共享）→ 使用者 advisory lock → 執行列 → `users` → `sessions` → `tenants` → `memberships` → 倉庫授權。

`agent_ops.agent_runs`：`id`、`tenant_id`、`user_id`、`session_id`、`request_id`、`request_hash char(64)`、`message`（1～1000 字）、`warehouse_codes text[]`（0～20 個）、`period_days`（7～90）、`status`、`cancel_requested`、`intent`、`result jsonb`（1 MiB 內）、`result_warehouses text[]`、`error_code`、`error_warehouse`、`source_refs jsonb`、`attempts`（0～2）、`lease_token`、`lease_expires_at`、`created_at`、`started_at`、`finished_at`。

- `UNIQUE (tenant_id, user_id, request_id)`、`UNIQUE (tenant_id, id)`。
- CHECK：只有 `running` 有租約；只有 `completed` 有結果；`failed` 必有錯誤碼；終態必有 `finished_at`。
- 完成時由資料庫依 `intent` 寫入結果範圍，`finish_run` 不接收此欄位。`completed` 的 `intent`、`result`、`result_warehouses` 都不得為 NULL，未知類型一律拒絕。四種 ERP 類型的 `result_warehouses` **等於** `warehouse_codes` 且不為空；`knowledge` 與 `unsupported` 必須為 `{}`；有據的知識答案必須有 `source_refs`。因此「沒有需要補貨的商品」這類空結果也受倉庫授權保護。
- 外鍵指向租戶、使用者與工作階段。不建立成員資格外鍵，否則執行紀錄會阻擋移除成員。

`agent_ops.agent_run_events`：`id bigint identity`、`tenant_id`、`run_id`、`attempt`、`node_name`、`event_type`（`started`／`completed`／`failed`）、`duration_ms`、`payload jsonb`（2 KiB 內）、`created_at`。觸發器拒絕 UPDATE、DELETE 與 TRUNCATE。

### 4.2 API 用函式（授權 `agent_runtime`）

共用內部函式 `assert_member(t,u,s)`：檢查使用者啟用、工作階段有效、租戶啟用、角色屬於四種已知角色；錯誤碼沿用 `P1204`～`P1206`。所有函式為 `SECURITY DEFINER`、固定 `search_path`、撤銷 `PUBLIC` 執行權。

| 函式 | 行為 |
|---|---|
| `create_run` | 先以使用者為單位取交易級 advisory lock，並收斂該使用者的過期執行（規則同 `claim_run`），避免 Worker 停擺時名額一直被占用。同鍵同雜湊回原執行；同鍵不同雜湊拋 `P1208`（409）；未完成達 2 筆拋 `P1209`（429）。指定倉庫必須全部已授權，否則 `P1204`；未指定時取全部已授權倉庫，超過 20 個拋 `P1212`（422） |
| `get_run` | 只限本人且同租戶；同時檢查目前倉庫授權涵蓋 `COALESCE(result_warehouses, warehouse_codes)`，不符即無資料。同時回傳最近一次嘗試的事件，供畫面顯示步驟 |
| `list_runs` | 同樣條件，最多 20 筆，只回問題、狀態、類型與時間，不回結果 |
| `cancel_run` | 排隊中直接改為 `cancelled`；執行中設定 `cancel_requested`；終態不變 |

**結果只由單筆 GET 回傳。** 建立、重播與取消只回執行編號、狀態與時間，列表另含問題與類型；重播也要通過 `get_run` 的倉庫條件。知識類結果保存全部已送入模型的來源識別；單筆 GET 以**目前**工作階段呼叫 `verify_query_chunks(strict_all)` 重驗，任一來源失效即回 `404`。沒有來源的「資料不足」答案略過文件重驗。文件改版也會使舊答案無法讀取：現有函式不區分撤權與改版，本設計選擇較嚴格的處理。

### 4.3 Worker 用函式（授權 `agent_run_worker`）

| 函式 | 行為 |
|---|---|
| `claim_run()` | 先收斂：租約過期且要求取消者改 `cancelled`；租約過期且已執行 2 次者改 `failed/WORKER_LOST`；排隊超過 10 分鐘者改 `failed/QUEUE_TIMEOUT`。收斂同樣以固定排序加 `FOR UPDATE SKIP LOCKED` 執行，避免死結。再以相同方式領取最早一筆，設新租約 150 秒、`attempts + 1` |
| `authorize_step(run, lease)` | 檢查租約有效、未要求取消，並重做 `assert_member`；回傳目前仍有效的倉庫。**原要求的任一倉庫失去授權即拋 `P1204`**，不默默縮小範圍 |
| `append_event(run, lease, …)` | 租約有效才新增 |
| `finish_run(run, lease, …)` | 鎖定該列，核對租約、取消要求、`assert_member`、目前倉庫授權與 §4.1 的結果範圍後保存。已取消則存為 `cancelled` 且不保存結果 |
| `fail_run(run, lease, code, warehouse)` | 只接受固定格式的錯誤碼；倉庫選填，且必須屬於該執行；已要求取消則改存 `cancelled` |

- 租約權杖為每次領取新產生的 UUID。舊 Worker 的權杖不符，因此不能新增事件或覆蓋結果。
- 時間一律用資料庫 `clock_timestamp()`。
- 保存後才發生的撤權由 §4.2 的讀取檢查阻擋；`finish_run` 的檢查是縱深防護，不是唯一界線。

### 4.4 Worker

- 指令 `python -m src.agent_worker`，單行程一次處理一筆，沒有工作時每秒查詢一次。資料庫暫時失敗時退避重試，最長 30 秒。收到 SIGTERM 後不再領取，等目前工作完成或期限到。
- 啟動檢查：登入具有 `agent_run_worker` 的執行權、ERP 密鑰有效，且 `langsmith.utils.tracing_is_enabled()` 為否，**避免 LangGraph 相依套件把問題與 ERP 資料送到外部**。任一不符即結束。測試涵蓋 `LANGSMITH_TRACING`、`LANGSMITH_TRACING_V2`、`LANGCHAIN_TRACING`、`LANGCHAIN_TRACING_V2`。
- ERP 密鑰與 ERP 位址由 Worker 專用設定類別讀取，只讀環境變數、不讀 `.env`，也不加入共用 `Settings`，以免 API 行程載入。Worker 使用自己的資料庫 Engine（隱藏參數），不使用共用 Engine。
- 單次執行上限 120 秒，以單調時鐘計，**最後 10 秒保留給驗權與保存**。其他步驟只能使用扣除後的時間：分類最多 40 秒、說明最多 30 秒，模型與 ERP 呼叫再取自身時限的較小值。說明逾時即改用範本並正常完成。
- 目前工作最長 120 秒，因此容器的 `stop_grace_period` 為 130 秒。
- API 與 Worker 可能同時呼叫模型。Ollama 只允許一個並行時，後到者會排隊並計入自己的期限；目標環境須設定 `OLLAMA_NUM_PARALLEL` 並於 T11 實測。
- LangGraph 節點：`authorize` → `classify` → `knowledge`／`query_erp`／`unsupported` → `analyze` → `explain` → `finalize`。每個節點開始前呼叫 `authorize_step`。不使用 Checkpointer、工具節點或 LangChain 模型類別。
- 未預期例外一律記為 `INTERNAL_ERROR`，日誌只含例外類別與 run ID。

### 4.5 問題分類與說明

- 模型輸出限 `{"intent": enum, "skus": [string]}`。SKU 須符合 `[A-Za-z0-9][A-Za-z0-9._-]{0,79}`、最多 50 個，且在原問題中以完整代碼出現；不符者視為模型違約，該次執行失敗。
- 補貨等 ERP 問題沒有任何倉庫授權時，以 `NO_WAREHOUSE_ACCESS` 失敗。
- 說明只送入計算後的重點，最多 10 項商品。**摘要採固定句型**：整段文字必須能完全拆解成程式認得的句型，且數字、決策、缺貨狀態與補貨點比較都等於所指（倉庫、商品）或總計的計算結果；同一商品出現在多個倉庫而句中沒寫倉庫時，數字視為不符。長度上限 300 字。其他任何文字都改用範本。原先以「禁用詞加數字集合」檢查，經實作審查證實換個說法即可繞過，因此改為此作法。
- 系統提示只提供該類查詢的句型。採用率以 `scripts/testing/run_m3_explain_eval.py` 用真實模型量測，不列為門檻。
- 商品名稱來自 ERP，屬不可信文字，不送入模型，只送商品代碼。
- 畫面標示摘要由 AI 產生、以表格為準。

### 4.6 知識問答

- 由 `ask_knowledge` 抽出共用的 `answer_question()`，API 與 Worker 使用同一流程，原有 R0～R2 重驗不變。它由呼叫端傳入 Session 與**單一整體 deadline**，首次與重試共用；`/knowledge/ask` 的總時限因此不增加。
- 語言要求放在系統提示，`{"question","sources"}` 的使用者訊息格式不變。模型的溫度與 seed 固定，重送相同內容沒有意義，因此重試使用另一段更強的固定系統提示。token 上界以兩者較大值計算。
- 答案不是正體中文時重試一次，**重送前重新執行 R1**。重試逾時、模型失敗或仍不符時，保留第一次已通過驗證的答案並標示 `language_mismatch`；**R1 或 R2 授權失敗則一律丟棄答案**。不論採用哪一次答案，回傳或保存前的最後一步都必須重新執行 R2。`/knowledge/ask` 的回應欄位不變。
- 須在最終快照重跑 `test_m2_04_c_ollama_real.py` 與 M2-04-D 的零洩漏檢查；評估腳本須同時檢查兩段系統提示。
- 正體中文判斷：漢字占漢字與英文單字總數一半以上，且不含常見的簡體專用字。

### 4.7 部署

`docker-compose.agent.yml` 與主檔分離，讓未設定新變數的既有環境仍可啟動。

- **`agent-worker`**：非 root、唯讀根檔案系統、移除全部 capability、禁止提權、無對外埠。
- **網路**：只接專用網路 `agent-worker`，成員限 `agent-db`、`demo-erp`、`ollama`。沿用 Registrar 的 `internal: true` 與 `inhibit_ipv4`，不能連外，也連不到主機。
- **`ollama`**：固定版本映像，只接上述網路，設定 `OLLAMA_NO_CLOUD=1`；模型由操作員以**可連外的獨立暫時容器**預先載入資料卷，不使用此服務下載。顯示卡設定放在選用的 override。
- **環境變數**：`DATABASE_URL` 由 `AGENT_WORKER_DATABASE_URL` 對應注入；另有 `ERP_BASE_URL`、`ERP_SERVICE_SIGNING_KEY` 與全部 `OLLAMA_*`。不注入 `JWT_SIGNING_KEY`。主檔的 `demo-erp` 以空值為密鑰預設，未設定時內部 API 全部拒絕。
- **資料庫登入**：比照 Registrar，成員資格以 `INHERIT TRUE, SET FALSE, ADMIN FALSE` 建立，不使用 `IN ROLE`。

**Compose 的限制：** 現有 Compose 沒有 Qdrant Token Broker 與查詢向量所需套件，連 `/knowledge/ask` 也無法使用，這是 M2 已記錄的部署缺口。M3 的 Compose 支援 ERP 分析；知識問題會以 `KNOWLEDGE_UNAVAILABLE` 失敗。知識路徑在 WSL 環境驗收，沿用 M2-04-D 的真實服務，Worker UID 加入 Broker 允許清單且與 Broker UID 不同。

**瀏覽器驗收：** 新增 `docker-compose.m3-e2e.yml`，含兩個資料庫、ERP、API、Worker、Web 與模型。CI 使用固定回覆的假模型驗證畫面流程；最終驗收改接真實 Ollama，兩者分開記錄。

## 5. 威脅與測試

| 威脅 | 控制 | 測試 |
|---|---|---|
| 偽造或挪用權杖 | 獨立密鑰、`typ`、`iss`、`aud`、工具與倉庫 | 逐項竄改、以使用者 JWT 呼叫、`alg=none` |
| 指定他人倉庫 | 建立、每一步、ERP 端、保存、讀取皆檢查 | 每一點各一個撤權測試 |
| 空結果繞過撤權 | 資料庫依類型強制結果範圍 | 結果零列、只有一倉有資料，撤權後皆 404 |
| 讀取他人執行 | 函式以租戶與使用者過濾 | 跨使用者、跨租戶、同租戶管理者 |
| 舊 Worker 覆蓋結果 | 租約權杖 | 過期後重新領取，再以舊權杖保存 |
| 提示詞注入 | 模型不能選工具、倉庫或期間 | 注入題組，核對實際 ERP 呼叫 |
| 資料外流 | 停用外部追蹤、日誌白名單、API 不持有 ERP 密鑰 | 啟動檢查與日誌掃描 |
| 資源耗盡 | 每人 2 筆、500 列、1 MiB、120 秒 | 各上限的邊界測試 |

## 6. 工作清單

每項先寫失敗的測試，再實作，通過後各自 commit。

| 編號 | 工作 | 完成條件 |
|---|---|---|
| T0 | 設計審查、同步既有規格文件 | 審查 P0～P2 為 0 |
| T1 | ERP 資料表、Migration、合成資料 | 空庫與 M1 存量升級通過；重建結果相同 |
| T2 | ERP 服務驗證與四個唯讀端點 | M3-A2、A3；ERP-T01～T03、T08 |
| T3 | ERP OpenAPI 基準與 CI（dotnet 工作加入 PostgreSQL 服務） | 產生結果與基準一致 |
| T4 | 補貨計算 | M3-A1；ERP-T03～T05 |
| T5 | 工具註冊與 ERP 用戶端 | ERP-T06、T07；對真實 ERP 的契約測試 |
| T6 | Alembic 0026 與受控函式；更新固定檢查 head 為 0025 的兩個既有測試 | M3-A5、A6；既有權限測試不退化 |
| T7 | 知識問答共用流程與回答語言 | 既有 Ask 測試不退化；語言測試 |
| T8 | 分類、說明、LangGraph 與 Worker | M3-A4、A7、A8 |
| T9 | Agent API | 契約、冪等、上限與授權測試 |
| T10 | 操作畫面 | M3-A9 |
| T11 | 整合驗收與品質評估 | 規格 §9 全部門檻，真實服務重跑 |
| T12 | 實作審查與文件收尾 | P0～P2 為 0；證據綁定最終快照 |

T1～T3 與 T4 可平行；T6、T7 可獨立進行；T5 依賴 T2 與 T6。

工作階段固定 15 分鐘且不能延長。接近到期時送出的執行可能因此失敗，畫面須提示重新登入後再問一次。
