# API Contract（API 介面契約）v0.1

> 本文件區分已實作的 M1 身分驗證、租戶管理端點與後續預定的業務端點。

## 1. 共通規範

- 對外 Base Path（基本路徑）：`/api/v1`。
- `Authorization: Bearer <JWT>`：使用者驗證；已實作的受保護端點在 OpenAPI 中宣告 HTTP Bearer Security Scheme（安全機制）。
- `X-Tenant-ID: <uuid>`：選擇租戶；後端必須驗證成員資格，Header 不等於授權。
- `X-Request-ID: <uuid>`：Trace Correlation（追蹤關聯）。
- `Idempotency-Key: <uuid>`：非同步建立與高風險交易防重複。
- 時間使用 ISO 8601 UTC、ID 使用 UUID、金額與精確數量在 JSON 中使用十進位字串。
- List API（列表介面）使用 `items` 與 `next_cursor` 分頁。
- 授權條件同時包含 Tenant、Role（角色）、文件 ACL 與倉庫範圍。

### 統一錯誤格式

```json
{
  "error": {
    "code": "APPROVAL_VERSION_CONFLICT",
    "message": "採購草稿版本已變更，請重新載入。",
    "details": {"expected_version": 3, "current_version": 4},
    "trace_id": "trace-example"
  }
}
```

狀態碼：400 參數錯誤、401 未登入、403 無權限、404 不存在或不可存取、409 衝突、422 Schema 驗證失敗、429 速率限制、503 依賴服務不可用。

### 已實作：身分驗證端點

| Method | Endpoint | 功能 |
|---|---|---|
| POST | `/auth/login` | 以 Email 與密碼登入，回傳 15 分鐘有效的 JWT |
| POST | `/auth/session` | 瀏覽器登入，成功回 204，使用 `Set-Cookie` 傳送工作階段憑證 |
| GET | `/auth/me` | 驗證 Bearer 或工作階段 Cookie、使用者狀態與未撤銷 Session，回傳使用者 ID 及 Email |
| POST | `/auth/logout` | 撤銷目前 Session，瀏覽器模式另清除 Cookie，回傳 204 |

登入請求：`{"email":"user@example.invalid","password":"<password>"}`。成功回應包含 `access_token`、`token_type`（`Bearer`）及 UTC `expires_at`。JWT 的 `sub` 為 User ID、`jti` 為 Session ID；每次存取受保護端點必須重新檢查資料庫狀態。登入與身分驗證錯誤回傳上述 `error` 格式；422 請求結構錯誤使用 `VALIDATION_ERROR`，不回傳使用者輸入原文。尚未提供 Refresh Token（更新憑證）或公開註冊 API。

上述 JWT 回應適用於 `POST /auth/login`。瀏覽器使用同來源的 `POST /auth/session`，帳密欄位相同。後端回傳 `__Secure-agent-session` Cookie（`HttpOnly`、`Secure`、`SameSite=Strict`、`Path=/api/v1`），有效期與 JWT 和資料庫工作階段相同。瀏覽器登入與使用 Cookie 的非安全方法須帶 `X-Session-Request: 1`，缺少時回 403。提供 `Authorization` 時以該標頭為準。重新載入時 `/auth/me` 回 401 才回到登入畫面，暫時性錯誤提供重試。

登入嘗試以 Redis 對來源 IP 設定每 60 秒 10 次、對帳號設每 300 秒 5 次限制，超過回傳 429；Redis 無法使用時回傳 503。帳號識別以 HMAC 處理，不將 Email 原文寫入 Redis Key。伺服器只使用連線來源位址，不採信未受控的代理轉送 Header。

首次管理員與租戶透過本機互動式初始化指令建立；目前沒有公開註冊 API。

### 已實作：租戶讀取端點

| Method | Endpoint | 功能 |
|---|---|---|
| GET | `/tenants` | 只列出目前使用者所屬且啟用的租戶，使用 UUID `cursor` 分頁，每頁最多 50 筆 |
| GET | `/tenants/{tenant_id}` | 查詢目前使用者所屬的啟用租戶；其他租戶及不存在的租戶均回 404 |
| GET | `/tenants/current` | 依 `X-Tenant-ID` 查詢目前選擇的啟用租戶；每次以資料庫成員資格建立可信 Tenant Context（租戶上下文） |
| GET | `/tenants/current/warehouse-scopes` | 列出目前成員明確授權的倉庫代碼，無授權時回空列表 |
| GET | `/tenants/current/warehouse-scopes/{warehouse_code}` | 檢查指定倉庫代碼是否在目前成員的租戶範圍內，未授權與不存在均回 404 |
| POST | `/tenants/{tenant_id}/members` | 該租戶 admin 建立新 User 與 manager、staff 或 viewer Membership；回傳 201 |
| PATCH | `/tenants/{tenant_id}/members/{user_id}` | 該租戶 admin 變更非 admin 成員角色；回傳更新後成員 |
| DELETE | `/tenants/{tenant_id}/members/{user_id}` | 該租戶 admin 撤銷非 admin 成員資格；回傳 204 |
| PUT | `/tenants/{tenant_id}/members/{user_id}/warehouse-scopes/{warehouse_code}` | 該租戶 admin 對現有成員授予已登錄至本租戶的倉庫範圍；重複執行安全 |
| DELETE | `/tenants/{tenant_id}/members/{user_id}/warehouse-scopes/{warehouse_code}` | 該租戶 admin 撤銷成員的指定倉庫範圍；回傳 204 |

列表回應為 `{"items":[{"id":"<uuid>","name":"合成租戶","role":"staff"}],"next_cursor":null}`。前兩個讀取端點只供租戶選擇與呈現；後續受保護業務端點仍須重新驗證 `X-Tenant-ID` 與 Membership。

`GET /tenants/current` 必須同時帶有效憑證與 `X-Tenant-ID`。Header 只表示選擇；後端從資料庫檢查啟用租戶及目前 User 的 Membership，其他租戶與停用租戶回 404。成功回應包含 `id`、`name`、`role` 及目前角色的 `permissions` 陣列。個別資源仍須通過 ACL 或倉庫範圍檢查。

倉庫範圍端點也需有效 JWT 與 `X-Tenant-ID`，先檢查 `inventory.read` 角色權限，再以 `(tenant_id, user_id, warehouse_code)` 查詢明確授權。列表回應為 `{"items":["WH-001"],"next_cursor":null}`；使用代碼字串 `cursor` 分頁，每頁最多 50 筆。目前只提供授權代碼查詢，尚未查詢 ERP 倉庫資料或驗證其租戶歸屬。授權寫入與 ERP 讀取必須在後續工作補上雙重檢查。

倉庫範圍寫入須先由資料庫操作員核對 ERP 歸屬並登錄 `tenant_warehouses`。租戶 admin 只能將本租戶已登錄的代碼授予本租戶現有成員；跨租戶、未知成員、未登錄代碼均回 404，非 admin 回 403。`PUT` 回 `{"warehouse_code":"WH-001"}`；重複 `PUT` 不新增重複資料列，Membership 撤銷時倉庫 Scope 由外鍵連動刪除。此流程不取代 ERP Read API 實際執行點的租戶與倉庫權限再驗證。

新增成員請求為 `{"email":"new@example.invalid","password":"<password>","role":"staff"}`，回應包含新 User 的 `id`、`tenant_id`、正規化後的 `email` 與 `role`，不回傳密碼或雜湊。端點在同筆交易建立 User 與 Membership，鎖定呼叫者在該租戶的 admin Membership。無成員資格或租戶停用回 404，非 admin 回 403，Email 已存在回 409；不得藉此建立其他租戶的成員或新的 admin。

角色變更請求為 `{"role":"manager"}`，僅允許 manager、staff 或 viewer。撤銷只刪除指定租戶的 Membership，User 在其他租戶的成員資格不受影響；已撤銷者下一次租戶查詢立即看不到該租戶。不可修改 admin Membership。全域 User 停權及新租戶建立限資料庫操作員透過本機受控指令執行；未提供可由 JWT 呼叫的全域管理 API。

## 2. SOP Knowledge（知識庫）API

| Method | Endpoint | 功能 | 權限 |
|---|---|---|---|
| POST | `/documents` | 儲存 PDF 並持久登錄待處理工作 | staff 以上 |
| GET | `/documents` | 列出可存取文件 | 成員 + ACL |
| GET | `/documents/{id}` | 文件 Metadata（中繼資料） | ACL |
| GET | `/documents/{id}/status` | 查看索引狀態 | ACL |
| POST | `/documents/{id}/versions` | 上傳既有文件的新版本（已實作） | 有上傳資格及直接 ACL 的現任 Owner |
| POST | `/documents/{id}/versions/{version_id}/publish` | 指定版本及建置發布（已實作） | 有上傳資格、有效文件 ACL 及發布權限的現任 Owner |
| POST | `/knowledge/search` | ACL 篩選檢索（已實作） | 成員 + ACL |
| POST | `/knowledge/ask` | 產生附來源引用的回答（已實作，本機 Ollama） | 成員 + ACL |
| DELETE | `/documents/{id}` | 邏輯刪除 | Owner / admin |

上傳端點 `POST /documents` 接受 `multipart/form-data`，包含 `title`（去除首尾空白後 1–255 字元）及一個 `file`（`application/pdf`、最多 10 MiB、須有 PDF 檔頭）。整體請求上限為 10 MiB + 64 KiB。須帶入 `X-Tenant-ID` 及 UUID 格式的 `Idempotency-Key`，並使用 Bearer JWT 或瀏覽器工作階段（Cookie 請求另帶 `X-Session-Request: 1`）。

成功回 202 及 `document_id`、`version_id`，表示物件已讀回驗證並持久登錄待處理工作。版本尚未發布。同租戶、建立者、標題、檔案內容與原冪等鍵重試，須仍具有效工作階段、上傳角色與建立者 ACL，才會回傳相同識別。交易內重驗工作階段或上傳角色失敗回 403。內容、ACL 或預期世代衝突回 409，因其他合法請求先行換代而衝突時，可用原鍵及原內容重新對帳。超限回 413，媒體類型或 PDF 檔頭不符回 415，欄位或 multipart 錯誤回 422。

無法確認儲存或交易提交結果時回 503。重試先對帳目前世代。受管上傳若先前 attempt 已記錄結果不明，或領用超過兩分鐘且未讀到物件，可使用新世代恢復；舊世代無法提交儲存或新增索引工作。仍在等待的上傳、無法驗證的既有物件及無法安全恢復的舊版預約回 503。0011 已儲存的舊版本，只有物件內容及既有索引工作都可核對時才回 202。上傳失敗或換代後，舊物件仍可能晚到。等待時間與退役狀態均不授權刪除。

中繼資料端點 `GET /documents/{id}` 已實作。必須帶 `Authorization: Bearer <JWT>` 與 `X-Tenant-ID`；後端重新驗證有效租戶成員資格，且該成員目前角色須在文件的 `document_acl` 中，或使用者須在 `document_user_acl` 中。只回傳 `status = active` 的文件；文件不存在、屬於其他租戶、已刪除或沒有 ACL 權限時一律回 404 `DOCUMENT_NOT_FOUND`，避免洩漏存在與否。成功回應為 `{"id":"<uuid>","tenant_id":"<uuid>","title":"合成文件","current_version":null,"created_at":"<UTC timestamp>"}`。`current_version` 為 `null` 表示尚未發布版本；此端點不回傳原始文件或索引內容。原文讀取仍為規劃中；知識 API 見下方 M2-04 知識查詢。

`GET /documents` 以相同租戶與 ACL 條件列出未刪除文件，依文件 UUID 遞增排序；每頁最多 50 筆，接受可選的 `cursor` UUID，回傳 `{"items":[<上述 Metadata>],"next_cursor":"<uuid>"}`，末頁的 `next_cursor` 為 `null`。不得從項目數量或游標洩漏其他租戶或無權限文件。

`GET /documents/{id}/status` 已實作，沿用單筆文件的有效成員資格與角色／指定使用者 ACL 判斷；無權限、已刪除或不存在均回 404 `DOCUMENT_NOT_FOUND`。回應為 `{"document_id":"<uuid>","current_version":1,"latest_version":2,"storage_status":"pending_upload","indexing_status":"pending"}`；尚無版本時後四個狀態欄位均為 `null`。`latest_version` 是版本號最大的紀錄，`current_version` 是已選版本，兩者可能不同；此端點不回傳原始文件、物件鍵或索引內容，也不代表索引已排程。

### 已實作：M2-04 文件版本與發布

`POST /documents/{id}/versions` 沿用上傳的身分、租戶、請求大小及冪等鍵規則。`multipart/form-data` 僅接受 `file`，保留既有標題。成功 `202` 回 `{"document_id":"<uuid>","version_id":"<uuid>","version":2}`，表示儲存確認及解析工作已持久提交。相同鍵＋同一操作、文件、操作者與內容重播回同版本，新鍵代表明確新增版本，並不發布。沿用 `413`、`415`、`422` 及 `503` 的上傳語意。鍵或版本狀態衝突回通用 `409`，可見但無操作資格回 `403`。不存在、跨租戶、刪除或無文件 ACL 回統一 `404 DOCUMENT_NOT_FOUND`。

`GET /documents/{id}/status` 保留既有欄位。M2-04 新增 `publication_revision`（無發布關聯回 `0`）、`published_build_id` 和 `publishable_build_id`（UUID 或 `null`）。兩個 build 欄位只提供給具發布資格的 Owner，用於發布確認與選定候選。可選 `version_id` 只改變候選目標，省略時檢查最新版本。找不到目前建置或合格候選時，該欄位回 `null`。讀取不構成發布承諾。

`POST /documents/{id}/versions/{version_id}/publish` 接受 `{"build_id":"<uuid>","expected_publication_revision":0}`。`200` 回 `{"document_id":"<uuid>","version_id":"<uuid>","version":2,"build_id":"<uuid>","publication_revision":1}`。僅允許目前合格 Owner。找不到或不可見文件、版本回同一 `404 DOCUMENT_NOT_FOUND`。目前可見且無操作資格回 `403`。目標建置不符、未就緒或 revision 衝突回 `409`，無法確認結果回 `503`，先用相同身分核對目前發布再重試。交易及重播細節見 [M2-04 I/O](../development/M2-04-IO-CONTRACT.md)。

### M2-04 知識查詢（`/knowledge/search`、`/knowledge/ask` 已實作）

兩支 API 均要求 `X-Tenant-ID` 與既有登入，Cookie 請求另帶 `X-Session-Request: 1`。`top_k` 為整數 `1–20`，預設 `5`。`query`／`question` 去首尾空白後為 1–1000 字元，另須通過固定模型輸入 token 上限，超出回 `422`。

`POST /knowledge/search` 請求 `{"query":"缺貨時如何處理？","top_k":5}`，`200` 回 `{"items":[{"document_id":"<uuid>","version_id":"<uuid>","version":2,"chunk_index":7,"page_start":3,"page_end":4,"excerpt":"應先確認現有庫存。","score":0.12}],"trace_id":"trace-example"}`。未找到可用授權來源時 `items: []`。Qdrant Token Broker（唯讀權杖簽發行程）不可用，或其 socket、UID 與帳號分離等端點查核失敗時，回 `503 KNOWLEDGE_SERVICE_UNAVAILABLE`，訊息不含路徑或 UID；設定與信任邊界見 [SECURITY.md 第 4 節「Qdrant 主密鑰隔離與 Token Broker」](../security/SECURITY.md)。

`POST /knowledge/ask` 請求：

```json
{"question":"商品缺貨時的採購處理規範是什麼？","top_k":5}
```

Response（回應）200：

```json
{
  "answer": "依採購規範，應先確認現有庫存及待入庫數量。",
  "citations": [
    {
      "document_id": "<uuid>",
      "version_id": "<uuid>",
      "version": 2,
      "chunk_index": 7,
      "page_start": 3,
      "page_end": 4,
      "quote": "缺貨商品應先確認可用庫存。"
    }
  ],
  "evidence_status": "supported",
  "trace_id": "trace-example"
}
```

資料不足回 `200`，`evidence_status: "insufficient"`、`citations: []`，回答為「目前知識庫沒有足夠資料可以確認。」Search 分數僅作排序用途；分數相同時依內容雜湊決定先後，不受重新匯入產生的識別碼影響。候選與分數由向量庫計算，不保證每次匯入都完全相同；內容完全相同的段落仍可能互換。Ask 完成最終授權後一次回傳。兩支 API 均用統一錯誤格式。身分失效 `401`，無功能權限 `403`，依既有租戶上下文規則隱藏不可見租戶；輸入不符 `422`。放行的來源或發布版本於處理中失效回 `409 KNOWLEDGE_CONTEXT_CHANGED`，不揭露文件資訊。依賴、輸出或驗權結果無法確認回 `503`，不得附已生成文字。

Ask 實作細節（M2-04-C，[設計](../development/M2-04-C-DESIGN.md)）：請求只接受 `question` 與 `top_k`，帶 `model`、`endpoint` 等其他欄位回 `422`；模型、端點、模型 digest 與 Ollama 版本只來自部署設定。`citations` 的全部欄位與 `quote`（來源 Chunk 壓縮空白後前 200 字元）由伺服器從已授權資料組裝，模型只能挑選本次請求的來源標籤；`supported` 一定附至少一筆引用。`answer` 為模型產生的不可信文字，前端須以純文字呈現。進入模型的全部來源（含未被引用者）在回傳前以新交易重驗，任一失效即回 `409` 並丟棄答案；工作階段失效回 `401`。模型逾時、斷線、輸出不符 JSON 契約、偽造或未知標籤、輸入超出 context、併發名額已滿或設定無效，一律 `503 KNOWLEDGE_SERVICE_UNAVAILABLE`，且不自動重送。

## 3. Agent Run（執行）API

### 已實作：營運助理執行（M3）

| Method | Endpoint | 用途 |
|---|---|---|
| POST | `/agent/runs` | 建立執行，回 `202` |
| GET | `/agent/runs` | 自己最近的執行，最多 20 筆 |
| GET | `/agent/runs/{id}` | 狀態、步驟與結果 |
| POST | `/agent/runs/{id}/cancel` | 要求取消 |

必帶 `X-Tenant-ID`；建立時另帶 `Idempotency-Key`（UUID）。需要 `inventory.read` 與 `knowledge.ask` 權限。前端以 `GET` 定時查詢進度。多輪對話（threads）、SSE 與獨立 Trace API 延後。欄位定義見 OpenAPI，設計理由見 [M3 規格第 7 節](../development/M3-DESIGN.md#7-agent-api)。

**建立**：`message` 為 1～1000 字；`context.warehouse_codes` 選填（1～20 個，未填代表全部已授權倉庫），`context.period_days` 為 7～90（預設 30）。拒絕未知欄位。

| 狀態碼 | `error.code` | 情況 |
|---|---|---|
| 202 | — | 已登錄；同一冪等鍵與相同內容回傳同一次執行 |
| 404 | `RESOURCE_NOT_FOUND` | 租戶或執行不存在、不屬於自己、指定了未授權的倉庫，或讀取時已失去倉庫或來源文件權限 |
| 409 | `IDEMPOTENCY_CONFLICT` | 冪等鍵已用於不同內容 |
| 422 | `VALIDATION_ERROR`、`TOO_MANY_WAREHOUSES` | 內容不符，或已授權倉庫超過 20 個而未指定 |
| 429 | `TOO_MANY_ACTIVE_RUNS` | 每人最多 2 筆未完成 |
| 503 | `AGENT_UNAVAILABLE` | API 的資料庫登入誤用 Worker 角色 |

**結果**：`status` 為 `queued`、`running`、`completed`、`failed` 或 `cancelled`。完成時依 `intent` 填入 `items`、`citations` 等欄位；數量是三位小數的字串，`null` 代表不適用或無法計算。`explanation` 可能由模型產生，必須以純文字呈現，數字以 `items` 為準。`language_mismatch` 為真時，答案可能不是正體中文。失敗時 `error` 只有固定代碼與說明，不含內部細節。每次讀取都重新檢查倉庫與來源文件的權限。

`cancel` 是 Best-effort（盡力取消）；M3 沒有 ERP 寫入。

## 4. Demo ERP Tool Contract（工具契約）

**使用 C# + ASP.NET Core Minimal API 實作**，由 Agent Worker 以 HTTP 呼叫。ERP 內部端點不直接暴露於公網。

| Tool Name | ERP Method / Path | 類型 |
|---|---|---|
| `inventory.get_snapshot` | GET `/internal/inventory/snapshot` | 讀取（M3） |
| `sales.get_summary` | GET `/internal/sales/summary` | 讀取（M3） |
| `purchase.get_open_orders` | GET `/internal/purchases/open` | 讀取（M3） |
| `replenishment.get_inputs` | GET `/internal/replenishment/inputs` | 讀取（M3） |
| `purchase.simulate` | POST `/internal/purchases/simulate` | 只讀模擬（M4） |
| `purchase.create_order` | POST `/internal/purchases` | 受核准控管寫入（M4） |
| `purchase.get_by_idempotency_key` | GET `/internal/purchases/by-idempotency-key/{key}` | 寫入對帳（M4） |

每個 Tool 必須定義 Input/Output Schema（輸入輸出結構）、授權、Timeout（逾時）、Retry（重試）、大小限制與 Audit（稽核）。ERP 端獨立驗證服務權杖、工具名稱與倉庫，禁止任意 SQL。

數量以固定三位小數的字串傳輸，C# 使用 `decimal`、Python 使用 `Decimal`。庫存快照範例：

```json
{
  "as_of": "2026-12-24T10:00:00Z",
  "warehouse_code": "WH-001",
  "items": [{
    "sku": "SKU-10001", "name": "合成商品", "unit": "PCS",
    "on_hand": "120.000", "reserved": "35.000", "backordered": "0.000",
    "available": "85.000", "row_version": 18
  }],
  "next_cursor": null
}
```

用語定義見 [M3 規格第 3 節](../development/M3-DESIGN.md#3-庫存用語與補貨公式)。

## 5. 採購及人工核准 API

| Method | Endpoint | 用途 |
|---|---|---|
| GET | `/purchase-drafts` | 採購草稿列表 |
| GET | `/purchase-drafts/{id}` | 明細與來源依據 |
| POST | `/purchase-drafts/{id}/submit` | 凍結版本並送審 |
| GET | `/approvals` | 待審清單 |
| POST | `/approvals/{id}/decision` | 核准／駁回 |
| GET | `/erp-actions/{id}` | ERP 寫入狀態及對帳 |

核准 Request：

```json
{
  "decision": "approve",
  "expected_draft_version": 3,
  "note": "補貨需求確認"
}
```

Response `202 Accepted`：

```json
{
  "approval_id": "<uuid>",
  "status": "approved",
  "erp_action_status": "pending"
}
```

核准不代表 ERP 已建立採購單。核准時需在資料庫 Transaction（交易）中鎖定草稿、驗證權限與版本、寫入決策及 Outbox Event；Worker 重新驗證資料後才執行 ERP Write API。未知結果先依固定冪等鍵對帳。

## 6. Contract Test（契約測試）

FastAPI 與 ASP.NET Core 均應產生 OpenAPI 文件，並在 CI 比對契約；測試跨語言 Decimal 字串、UUID、版本衝突、授權錯誤及冪等語意。所有外部參數需進行 DTO（資料傳輸物件）驗證。
