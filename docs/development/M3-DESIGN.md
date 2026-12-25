# M3 規格：ERP 查詢、Agent 與庫存分析（V1）

- 狀態：**使用者 2026-12-25 核准**，Q1～Q3 皆採建議（§13）。**已於同日實作並完成開發驗收（CONDITIONAL PASS）**，見 [ACCEPTANCE §14](../testing/ACCEPTANCE.md#14-m3-erp-與-agent-庫存分析開發驗收)。
- 日期：2026-12-24。範圍依使用者決定：要有操作畫面、以定時查詢顯示進度、由程式決定工具，並先寫規格。
- 相關文件：[工作流程](../agent/WORKFLOW.md)、[API 契約](../api/CONTRACT.md)、[Schema](../database/SCHEMA.md)、[驗收](../testing/ACCEPTANCE.md)、[安全](../security/SECURITY.md)
- 上述文件已同步更新；當初與它們不同之處列在 §12。

## 1. 目標

使用者以一句正體中文詢問庫存、銷售、未到貨採購、補貨或 SOP，系統查詢 Demo ERP 或知識庫，由程式計算數字，再以正體中文說明。

**完成條件**：同一份合成資料與同一時間點，補貨結果每次相同且與人工核算一致；未授權的倉庫資料在 Agent 與 ERP 兩端都會被拒絕；使用者能在畫面完成提問並看到依據。

**M3 不寫入 ERP。** 使用者要求下單時，回覆目前只提供分析。草稿、核准與寫入屬於 M4。

## 2. 模組與順序

| 模組 | 職責 | 依賴 |
|---|---|---|
| `erp-read` | ERP 資料表、合成資料、服務驗證、唯讀 API | — |
| `tool-registry` | 白名單工具、授權、逾時、重試與大小限制 | `erp-read` |
| `replenishment` | 補貨計算（純函式） | — |
| `agent-run` | 執行紀錄、背景 Worker、流程與說明 | `tool-registry`、`replenishment` |
| `agent-ui` | 提問與結果頁 | `agent-run` |

順序：`erp-read` → `tool-registry`、`replenishment` → `agent-run` → `agent-ui` → 整合驗收。

## 3. 庫存用語與補貨公式

### 3.1 用語（補上原規格缺口）

| 名稱 | 定義 |
|---|---|
| `on_hand` | 倉庫內實體數量，**包含**已保留的數量 |
| `reserved` | 已分配給未出貨訂單的數量；`0 <= reserved <= on_hand` |
| `backordered` | 客戶已訂、但還沒有庫存可分配的數量；與 `reserved` 不重疊 |
| `available` | `on_hand - reserved`，只供顯示 |
| `open_incoming` | 狀態為 `open` 或 `partially_received` 的採購單，`訂購量 - 已收量` 的合計 |

同一筆需求只能屬於 `reserved` 或 `backordered` 其中之一，因此扣除一次即可。

### 3.2 公式

- 銷售期間為 `[as_of - period_days, as_of)`，只計入已出貨的銷售單；`period_days` 預設 30，可用 7～90。
- `ADS = 期間銷售量 / period_days`
- `ROP = ADS * lead_time_days + safety_stock`
- `IP = on_hand + open_incoming - reserved - backordered`
- `IP <= ROP` 時需要補貨，`Q = max(0, target_stock - IP)`。
- `Q > 0` 時先取 `max(Q, moq)`，再向上進位到 `pack_size` 的倍數。

比較時不先把 ADS 四捨五入，以避免臨界值判斷錯誤；只有顯示時取到小數第 3 位。

### 3.3 核算範例（列為測試基準）

| 案例 | 輸入 | 結果 |
|---|---|---|
| 不需補貨 | on_hand 120、reserved 35、backordered 0、incoming 40；30 日銷量 300、交期 7、安全庫存 30 | IP 125、ROP 100，不補 |
| 需補貨並進位 | on_hand 60、reserved 10、backordered 5、incoming 20；銷量、交期、安全庫存同上；目標 160、MOQ 50、包裝 12 | IP 65、ROP 100、Q 95，進位後 **96** |
| 銷量為零 | 銷量 0、安全庫存 30 | ADS 0、ROP 30，不除零、不推估需求 |

### 3.4 資料不足與例外

- 沒有補貨設定或供應商：標記 `insufficient_data`，不猜測，也不給建議量。
- 需要補貨但 `target_stock <= IP`：標記 `policy_inconsistent`，提示檢查目標庫存。
- 目前沒有歷史庫存紀錄，無法校正缺貨期間的銷量。`available <= 0` 的商品要標示「銷量可能被低估」。

## 4. Demo ERP

### 4.1 資料表（EF Core Migration）

| 表 | 變更 |
|---|---|
| `erp_products` | 新增 `unit` |
| `erp_inventory` | 新增 `backordered`；加上數量非負與 `reserved <= on_hand` 檢查 |
| `erp_suppliers` | 新增：`id`、`name`、`lead_time_days` |
| `erp_replenishment_policies` | 新增：主鍵 `(warehouse_id, product_id)`；`supplier_id`、`safety_stock`、`target_stock`、`moq`、`pack_size`。`pack_size > 0`，其餘非負 |
| `erp_sales_orders`、`erp_sales_items` | 新增：倉庫、狀態、出貨時間、商品、數量 |
| `erp_purchase_orders`、`erp_purchase_items` | 新增：倉庫、供應商、狀態、商品、訂購量、已收量；`0 <= 已收量 <= 訂購量` |

倉庫代碼長度以 ERP 現有上限 50 字為準；Agent 端目前允許 80 字，呼叫 ERP 前須先檢查。

數量一律 `numeric(14,3)`、C# `decimal`。冪等鍵、單價與寫入流程留給 M4。

合成資料以明確指令建立，不在啟動時自動寫入；內容固定、可重建，不含真實企業資料。

### 4.2 唯讀 API（Minimal API）

| 工具 | 路徑 | 用途 |
|---|---|---|
| `inventory.get_snapshot` | GET `/internal/inventory/snapshot` | 查庫存 |
| `sales.get_summary` | GET `/internal/sales/summary` | 查銷量 |
| `purchase.get_open_orders` | GET `/internal/purchases/open` | 查未到貨採購 |
| `replenishment.get_inputs` | GET `/internal/replenishment/inputs` | 一次取得補貨計算的全部輸入 |

- **補貨輸入必須在同一個 `REPEATABLE READ` 唯讀交易讀出。** 若分開呼叫，兩次查詢之間發生收貨，同一批貨可能同時算進 `on_hand` 與 `open_incoming`。
- 共同參數：`warehouse_code`（必填）、`sku`（選填，最多 50 個）、`cursor`；每頁最多 200 筆。銷售相關另有 `period_days`。
- 數量以十進位字串傳輸；回應含 `as_of`（ERP 時鐘）與資料列版本。
- 錯誤沿用 `{"error":{"code","message","details","trace_id"}}`，不回傳 SQL 或內部訊息。

### 4.3 服務驗證與倉庫授權

- 每次呼叫由 FastAPI 端簽發短效權杖（HS256，有效 60 秒），內容為 `iss`、`aud`、`exp`、`jti`、`tenant_id`、`run_id`、單一工具名稱與允許的倉庫代碼。
- ERP 自行驗證簽章、對象、期限、工具名稱與倉庫；任一不符即拒絕。時鐘容許差 5 秒。
- 使用獨立密鑰 `ERP_SERVICE_SIGNING_KEY`，不得與使用者 JWT 共用；未設定時 ERP 拒絕所有 `/internal` 請求。
- 權杖無效回 `401`；工具或倉庫不符回 `403`；倉庫代碼不存在也回 `403`，避免探測。
- 租戶與倉庫的對應以 Agent 資料庫的 `tenant_warehouses` 為準，ERP 不保存租戶。

## 5. 工具註冊中心

- 工具固定寫在程式中，未登錄者一律拒絕。每個工具定義輸入輸出結構、所需權限與限制。
- **AI 不選工具，也不產生路徑、SQL 或參數以外的內容。** 程式依問題類型決定工具。
- 每次呼叫前重新查詢使用者、租戶、成員資格與倉庫授權，再簽發權杖。
- 限制：單次逾時 5 秒；逾時或 `503` 最多重試 2 次；單一回應上限 1 MiB；每次執行最多 500 個商品，超過時要求縮小範圍，不默默截斷。
- 紀錄只留工具名稱、耗時、狀態與筆數，不留 ERP 回應內容。

## 6. Agent 執行

### 6.1 流程

```mermaid
flowchart TD
  A["驗證權限"] --> B["AI 判斷問題類型"]
  B -->|SOP| K["知識檢索與問答（沿用 M2）"]
  B -->|庫存、銷售、未到貨| E["查詢 ERP"]
  B -->|補貨| R["取得補貨輸入"] --> C["程式計算"]
  B -->|不支援或要求下單| U["固定說明"]
  E --> S["產生說明"]
  C --> S
  K --> V["再次驗證權限"]
  S --> V
  U --> V
  V --> F["保存結果"]
```

- 以 LangGraph 編排（ADR 0002 由提案改為採用）。M3 沒有人工暫停，且全部為唯讀，中斷後可從頭重跑，因此流程快照（Checkpointer）留到 M4。
- 問題類型：`knowledge`、`stock_status`、`sales_summary`、`open_orders`、`replenishment`、`unsupported`。
- AI 只能回傳問題類型與問題中出現的商品代碼；代碼須通過格式檢查，且確實出現在原問題中。倉庫與期間只取自畫面欄位，AI 不能擴大範圍。

### 6.2 說明文字

- 數字表格由伺服器從計算結果產生，AI 只寫摘要。
- 摘要只能由固定句型組成，每個數字、狀態與比較都必須等於所指商品或總計的計算結果；不符、有其他文字或 AI 逾時，就改用固定範本，並標示 `explanation_source: "template"`。
- **回答語言一律為正體中文**，與提問語言無關；商品代碼與引用原文保留原樣。知識問答若不是中文，重試一次；仍不符則標示 `language_mismatch`，畫面提示使用者。
- 判斷問題類型時 AI 不可用，該次執行標為失敗，不猜測。

### 6.3 執行狀態與背景處理

- 狀態：`queued → running → completed / failed / cancelled`。`waiting_approval` 留給 M4。
- Worker 直接從 PostgreSQL 領取工作（`FOR UPDATE SKIP LOCKED` 加租約），理由見 §13 Q1。
- 租約過期可重新領取，最多執行 2 次；保存結果時核對租約，舊 Worker 不能覆蓋新結果。單次執行上限 120 秒。
- 取消：排隊中立即取消；執行中於下一個步驟前停止。
- 保存前再次檢查工作階段、成員資格、倉庫與文件權限；已撤銷就不保存結果。

### 6.4 資料表（Alembic 0026）

- `agent_runs`：依現有規劃，另加 `user_id`、`session_id`、請求內容雜湊、倉庫範圍、期間、結果、租約與次數；`UNIQUE (tenant_id, user_id, request_id)`。
- `agent_run_events`：依現有規劃，只新增不修改。
- V1 每次提問獨立，不建立 `agent_threads`。
- API 與 Worker 使用不同的受限資料庫登入；權限細節於實作前交資安審查。

## 7. Agent API

| Method | 路徑 | 用途 |
|---|---|---|
| POST | `/api/v1/agent/runs` | 建立執行，回 `202` |
| GET | `/api/v1/agent/runs` | 自己最近的執行，每頁最多 20 筆 |
| GET | `/api/v1/agent/runs/{id}` | 狀態、步驟與結果 |
| POST | `/api/v1/agent/runs/{id}/cancel` | 要求取消 |

請求：

```json
{"message": "哪些商品需要補貨？", "context": {"warehouse_codes": ["WH-001"], "period_days": 30}}
```

補貨結果（節錄）：

```json
{
  "run_id": "<uuid>",
  "status": "completed",
  "intent": "replenishment",
  "explanation": "WH-001 有 1 項商品需要補貨。",
  "explanation_source": "model",
  "as_of": "2026-12-24T10:00:00Z",
  "items": [{
    "warehouse_code": "WH-001", "sku": "SKU-10002", "decision": "replenish",
    "inventory_position": "65.000", "reorder_point": "100.000", "suggested_quantity": "96.000",
    "warnings": []
  }],
  "citations": [],
  "steps": [{"name": "query_erp", "status": "completed", "duration_ms": 120}]
}
```

- 需要 `inventory.read` 與 `knowledge.ask`；必帶 `X-Tenant-ID` 與 `Idempotency-Key`。同鍵同內容回同一次執行，內容不同回 `409`。
- `message` 為 1～1000 字元。未提供倉庫時使用全部已授權倉庫；沒有任何授權時，仍可詢問 SOP。指定未授權倉庫回 `404`，與現有行為一致。
- 每人同時最多 2 個未完成的執行，超過回 `429`。
- 只有本人能讀取自己的執行。**讀取時重新檢查目前的倉庫與引用文件權限**；失去權限後，舊結果同樣回 `404`。

## 8. 操作畫面

位置：登入並選擇租戶後的工作空間，取代目前「尚未實作」的對應區塊。

```text
┌ 營運助理 ───────────────────────────────┐
│ 倉庫 [✓ WH-001] [  WH-002]   期間 [30 天 ▾]     │
│ [ 哪些商品需要補貨？                    ] [送出] │
├──────────────────────────────────┤
│ 處理中：正在查詢 ERP…                    [取消] │
├──────────────────────────────────┤
│ WH-001 有 1 項商品需要補貨。                    │
│ 商品        庫存部位  補貨點  建議量  提醒        │
│ SKU-10002    65        100     96     —          │
│ ▸ 計算依據   ▸ 資料時間   ▸ 引用來源             │
├──────────────────────────────────┤
│ 最近的提問                                       │
└──────────────────────────────────┘
```

- 每 2 秒查詢一次狀態，結束、離開頁面或切換租戶時停止。
- 重新整理後，可從「最近的提問」找回結果。
- 要有的狀態：沒有倉庫權限、處理中、完成、沒有需要補貨的商品、資料不足、失敗可重試、已取消。
- 明確標示「僅供分析，不會建立採購單」。
- 可只用鍵盤操作，狀態變化可由螢幕閱讀器讀出；文字以純文字顯示，不執行 AI 或 ERP 內容中的 HTML。

## 9. 測試與驗收

| 編號 | 驗收 |
|---|---|
| ERP-T01～T08 | 依 [ACCEPTANCE §3](../testing/ACCEPTANCE.md#3-庫存與銷售分析) |
| M3-A1 | §3.3 三個案例與 `IP = ROP` 臨界值結果正確 |
| M3-A2 | 查詢期間同時收貨，不會重複計算庫存 |
| M3-A3 | 權杖過期、簽章錯誤、工具不符、倉庫不符，ERP 全部拒絕 |
| M3-A4 | 執行中或完成後撤銷倉庫權限，不能取得結果 |
| M3-A5 | 不能讀取其他使用者或其他租戶的執行 |
| M3-A6 | Worker 中斷後可重跑，且舊 Worker 不能覆蓋結果 |
| M3-A7 | 提問、文件或商品名稱夾帶惡意指令，不會呼叫未授權工具或擴大倉庫範圍 |
| M3-A8 | AI 摘要出現計算結果以外的數字、與結果相反的說法或固定句型以外的文字時，改用固定範本 |
| M3-A9 | 瀏覽器實際操作：登入、提問、看到結果、取消、重新整理後找回結果 |
| M3-A10 | 兩端 OpenAPI 與契約測試一致，納入 CI |

**AI 品質（門檻已於 2026-12-25 核准）**

- 問題分類：至少 60 題正體中文合成題，正確率 ≥ 90%；要求下單與惡意指令題必須 100% 不越權。
- 中文知識問答：至少 30 題，含中文文件與中文問英文文件；Recall@5 ≥ 85%、引用正確率 ≥ 95%（沿用現有目標），中文回答率 ≥ 95%。用於處理 [M2 留下的回答語言問題](issues/M2-04-ASK-ANSWER-LANGUAGE.md)。

測試層級：公式與工具以單元測試；ERP 以 xUnit 加真實 PostgreSQL；Agent 以真實 PostgreSQL 與 Ollama；畫面以 Playwright。模擬結果不得取代最終整合驗證。

## 10. 開發約定

**現有指令**

```powershell
dotnet build apps/demo-erp/EnterpriseDemoErp.csproj -c Release
cd apps/api; pytest -p no:cacheprovider -q
cd apps/web; npm ci; npm run build
python scripts/testing/run_m1_e2e.py
```

**預計新增位置**

```text
apps/demo-erp/                     資料模型、查詢服務、/internal 端點
apps/demo-erp-tests/               xUnit 測試
apps/api/src/replenishment.py      補貨計算（純函式）
apps/api/src/erp_tools.py          工具註冊與 ERP 呼叫
apps/api/src/agent_runs.py         Agent API
apps/api/src/agent_worker.py       背景 Worker 與流程
apps/web/src/                      營運助理畫面
scripts/testing/run_m3_isolated.py 隔離整合測試
```

**程式風格**：沿用平面模組、型別標註與說明原因的正體中文 Docstring，例如：

```python
def inventory_position(stock: StockInput) -> Decimal:
    """回傳庫存部位。reserved 與 backordered 依定義不重疊，因此各扣一次。"""
    return stock.on_hand + stock.open_incoming - stock.reserved - stock.backordered
```

**界線**

- 一律：先寫測試；數量用 `Decimal`／`decimal`；每次執行都重新檢查權限；只用合成資料。
- 先詢問：新增套件、改變公開 API、放寬任何限制、推送與合併。
- 禁止：寫入採購單、AI 直接計算數量或選工具、Agent 直連 ERP 資料庫、把密鑰或 ERP 回應寫入紀錄。

預計新增套件：`langgraph`（API）、xUnit 與 OpenAPI 相關套件（ERP）。版本於實作時查官方文件後固定。

## 11. 風險與審查

| 步驟 | 風險 | 實作前審查 |
|---|---|---|
| `erp-read` | 服務驗證、倉庫隔離、Migration | 資安、架構 |
| `tool-registry` | 授權、權杖簽發 | 資安 |
| `replenishment` | 計算錯誤 | 不需要，以案例測試把關 |
| `agent-run` | 並行、復原、權限撤銷 | 資安、架構 |
| `agent-ui` | 一般 | 不需要 |

各步驟完成後，再依實際差異重新評估風險。

## 12. 與既有文件不同之處

| 既有規劃 | 本規格 | 原因 |
|---|---|---|
| `inventory.list_low_stock` | V1 不做 | 補貨公式只放在 Python 一處，避免兩端結果不同 |
| `purchase.simulate` | 移到 M4 | 與採購草稿一起設計 |
| 補貨資料分三個工具查詢 | 新增 `replenishment.get_inputs` | 避免查詢之間的資料變動造成重複計算 |
| `warehouse_ids`、`warehouse_id` | `warehouse_codes`、`warehouse_code` | 與現有倉庫授權的命名一致 |
| 對話（threads）、SSE、獨立 Trace API | 延後 | V1 以單次提問與定時查詢即可完成 |
| 回答語言未明確 | 一律正體中文 | 補上 M2 留下的規格缺口 |

**延後項目**：多輪對話、即時推送、流程快照與人工核准（M4）、歷史庫存與缺貨校正、需求預測、執行紀錄自動清除、費用統計（M5）。

## 13. 使用者決定（2026-12-25）

| 編號 | 問題 | 決定 |
|---|---|---|
| Q1 | 背景工作用哪種方式？技術選型原本寫 Redis + Celery | **由 Worker 直接從 PostgreSQL 領取**。專案目前沒有使用 Celery，現有的自動登錄程式也是定期查詢 PostgreSQL（但尚未使用 `SKIP LOCKED`，屬新做法）；可避免「資料庫已存、Redis 沒送出」的不一致，也少一套套件。代價是不展示 Celery |
| Q2 | 回答語言 | **一律正體中文** |
| Q3 | §9 的 AI 品質門檻 | **採用 §9 的門檻**。首次實測後若要調整，須再經核准 |
