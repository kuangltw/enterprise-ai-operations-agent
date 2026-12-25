# Security Model（安全模型）v0.1

> **安全設計基準，尚未通過完整安全稽核。** M1 已[有條件驗收通過](../testing/ACCEPTANCE.md)，歷史登出 500 的根因仍未確認。M2 已有受控 PDF 上傳及 Metadata／狀態查詢。新版上傳、發布、檢索與 ERP 實際執行點授權仍待實作及驗收。文件儲存須使用只限私有 Bucket 的應用憑證。設定缺失時拒絕服務，API 不使用 MinIO Root 憑證。

## 1. Trust Boundary（信任邊界）

1. **HTTP 邊界**：JWT 驗證使用者、檢查啟用狀態與 Tenant Membership（租戶成員資格）；`X-Tenant-ID` 僅為選擇租戶。
2. **LLM 邊界**：聊天訊息、SOP 文件、檢索文字、模型回應皆為 Untrusted Input（不可信輸入），不得給予工具權限。
3. **Tool 邊界**：工具白名單、JSON Schema（結構）驗證、倉庫 Scope（範圍）、逾時、大小限制及執行點授權。
4. **資料邊界**：以 PostgreSQL 同租戶複合鍵及受控查詢實施隔離。M2-04 依 PostgreSQL 授權範圍篩選 Qdrant 候選，取文、模型放行與回覆前依 I/O 契約重新驗權。RLS（資料列層級安全）屬原縱深防護設計，現有 M2 路徑不以 RLS 取代上述控制。
5. **ERP 交易邊界**：人工核准、職責分離、最新資料驗證、Outbox、ERP 冪等鍵與結果對帳。
6. **跨語言服務邊界**：Python FastAPI 與 **C# ASP.NET Core Demo ERP** 需有服務身分驗證，禁止直接讓外部使用者呼叫 ERP 內部寫入端點。

瀏覽器使用同來源的短效 HttpOnly、Secure、SameSite=Strict 工作階段 Cookie。登入與 Cookie 模式的寫入請求必須帶自訂標頭以防 CSRF（跨網站請求偽造）。部署時須使用 HTTPS，並維持同來源 API 邊界。登出先撤銷資料庫工作階段，再刪除 Cookie。設計與期限見 [ADR 0006](../adr/0006-browser-session-cookie.md)。

## 2. Role（角色）政策

| Role | SOP 問答 | 庫存分析 | 採購草稿 | 核准 |
|---|---|---|---|---|
| admin | 依 ACL | 依倉庫範圍 | 可 | 可 |
| manager | 依 ACL | 依倉庫範圍 | 可 | 可 |
| staff | 依 ACL | 依倉庫範圍 | 可 | 不可 |
| viewer | 依 ACL | 限定範圍只讀 | 不可 | 不可 |

角色僅是基本允許條件，不能自動取得全部文件或倉庫資料權限。核准時還需檢查人員與草稿建立者不可相同（職責分離）。

M1-03 已建立可重用的 Role Policy（角色政策）：`tenant.read` 開放所有成員、`member.manage` 僅 admin、`knowledge.ask` 與 `inventory.read` 開放所有成員、`purchase.draft.create` 開放 staff 以上、`purchase.approve` 開放 manager 以上。未知角色或權限一律拒絕。實際業務端點仍須另行檢查文件 ACL、Warehouse Scope（倉庫資料範圍）、核准狀態與職責分離；目前未實作這些業務端點。

## 3. 威脅與控制

| 威脅 | 防護方式 | 驗證測試 |
|---|---|---|
| 跨 Tenant 資料洩漏 | Trusted Context、同租戶複合外鍵、受控 SQL 與 ACL | RAG-T07 |
| SOP 文件 Prompt Injection（提示詞注入） | 文件視為資料；Tool Policy Gate（工具政策關卡） | RAG-T08 |
| Agent 執行未授權工具 | Tool Registry 白名單與執行點授權 | ERP-T07、ERP-T08 |
| 未核准採購 | DB Approval State + 權限驗證 | APR-T02、APR-T10 |
| 重放／重複採購 | 固定冪等鍵、ERP Unique Constraint、對帳 | APR-T05、APR-T07 |
| 庫存變更造成舊核准失效 | Snapshot Version（快照版本）重新驗證 | APR-T06 |
| 敏感資料落入 Log／Trace | Redaction（遮蔽）、大小限制、存取控管 | OBS-T08 |
| 惡意上傳檔案 | 受信任內部入口、類型／大小／完整性檢查、隔離解析及資源限制。公開來源另須掃描。 | Security Test |
| 資源耗盡 | Rate Limit（速率限制）、Token／Tool Budget、並行限制 | Load Test |

M2 原始 PDF 儲存元件已限制 10 MiB，使用伺服器產生的物件鍵及固定 Content Type（內容類型）。檔頭、雜湊與隔離解析提供格式、完整性及處理隔離控制。公開上傳前仍須完成私有 Bucket 設定、惡意檔掃描、解析沙箱、租戶授權及失敗補償測試。

### M2-04 內部文件政策

2026-12-03 起，M2-04 規格允許開發測試、產品展示及企業內部授權人員透過受信任入口上傳、發布及查詢真實文件。限受控內部部署與授權的上傳入口。無登入的上傳回 `401`。未啟用病毒掃描前不提供匿名公開上傳、公開來源匯入或不受信任的公開檔案入口。來源信任由受控部署及授權政策決定，請求不能自行宣告可信或已掃描。版本庫、產品測試資料及分享的驗收結果仍限合成資料。

授權內部文件發布須通過格式、大小、SHA-256、儲存世代、隔離解析、權限與索引完整性檢查。未掃描的 PDF 仍可能帶有惡意內容，現行控制只能降低部分風險。產品、日誌與文件均不可將未掃描標為「已掃描」或「乾淨」，測試也不偽造掃描證據。掃描延後至企業資安擴充階段。政策與技術理由見 [ADR 0007](../adr/0007-m2-04-internal-publication-and-hybrid.md)。

## 4. 資料與金鑰管理

- GitHub 公開程式庫只允許 Synthetic Data（合成資料）。
- 不提交 `.env`、API Key、JWT Secret、密碼、真實 ERP 資料或使用者個資。
- 使用 `.env.example` 放置假值，正式環境透過 Secret Manager（密鑰管理服務）或部署環境注入。
- 不在 Log 中保存完整 JWT、Prompt、文件、ERP 回應或不必要個資。
- 正常 API 程序不可使用 PostgreSQL Superuser（超級使用者）帳號；稽核 Log 對一般應用程式帳號採 Append-only（僅新增）。
- 外部 LLM Provider（模型供應者）可能涉及資料傳輸，應明確揭露並允許替換為本機 Ollama。

### 本機 Ollama 與知識問答（M2-04-C，已實作；正式部署待驗）

- **資料邊界**：Ask 只把通過授權重驗的 Chunk 內文與問題送往本機 Ollama；不附文件標題、ID 或頁碼。端點限 `localhost`、`127.0.0.1`、`::1` 或 Compose 服務名 `ollama` 的 `http`，模型名稱、digest 與 Ollama 版本由部署設定固定，請求無法覆寫。
- **關閉雲端路由**：Ollama 服務必須以 `OLLAMA_NO_CLOUD=1` 啟動，並以 `OLLAMA_NUM_PARALLEL`、`OLLAMA_MAX_QUEUE` 限制後端並行與佇列。API 另於推論前後核對 `/api/tags` 的 digest 並拒絕 `remote_*` 模型；回應中的 `model` 名稱不能證明本機執行。
- **不可信輸入**：文件內容以 JSON 編碼送入，模型無工具；輸出限 JSON Schema，伺服器只接受本請求的來源標籤並自行組裝引用。
- **撤權**：送出前以新交易重驗全部來源；送出後才提交的撤權無法追回模型已收到的文字，只能由回傳前的最終重驗阻止回答外送。
- **記錄**：只記 trace_id、結果、階段耗時、來源數、模型名稱、digest 前 12 碼與 token 計數，不記問題、Context、答案、Ollama 錯誤本文或憑證。

### 營運助理與 ERP 服務驗證（M3，已實作；正式部署待驗）

- **模型沒有工具權限。** 模型只回傳問題類型與商品代碼，商品代碼必須在原問題中出現。工具由程式依類型決定，倉庫與期間只取自已驗證的請求。
- **服務權杖**：Worker 每次呼叫 ERP 都簽發最長 60 秒、只限單一工具與單一倉庫的權杖。ERP 獨立驗證，未設定密鑰時所有 `/internal` 請求一律拒絕。`ERP_SERVICE_SIGNING_KEY` 只放在 Worker 與 ERP，不得與 `JWT_SIGNING_KEY` 相同，也不得提供給 API。
- **撤權**：建立、每個步驟、保存與每次讀取都重新檢查；知識答案另外重驗全部來源文件。
- **AI 摘要**：只接受固定句型，且數字、狀態與比較都須等於計算結果；其他文字（例如「已下單」）一律改用固定範本。商品名稱不送入模型。
- **日誌**只記執行編號、工具、狀態碼與耗時。Worker 偵測到 LangSmith 追蹤開啟時拒絕啟動。
- **Worker 的資料庫權限偏大（使用者 2026-12-25 接受，[處理方案](../development/issues/M3-WORKER-DB-PRIVILEGE.md)待核准）**：知識檢索函式要求 `agent_runtime` 成員資格，該角色可讀密碼雜湊、修改成員與倉庫授權，也能替任何使用者建立工作階段。Worker 若被攻破，影響等同 API 被攻破：可讀取所有租戶的提問與結果，並可簽發任何倉庫的唯讀權杖。目前以不連外的專用網路、非 root 與唯讀檔案系統降低風險。

### Qdrant 主密鑰隔離與 Token Broker（M2-04-B，已實作並完成開發端三帳號實測；正式部署待驗）

- **主密鑰隔離**：Qdrant 1.13.6 開啟 `JWT_RBAC=true` 時，HS256 主密鑰同時具備管理 API Key 的能力。因此該密鑰只能存在獨立的 Qdrant Token Broker（唯讀權杖簽發行程，`python -m src.qdrant_token_broker`），Search API 行程不得持有。
- **設定來源**：Broker 只讀 `QDRANT_BROKER_*` 環境變數（例如 `QDRANT_BROKER_JWT_SECRET`、`QDRANT_BROKER_ALLOWED_MODEL_SPEC_HASHES`、`QDRANT_BROKER_SOCKET_PATH`、`QDRANT_BROKER_ALLOWED_PEER_UIDS`／`QDRANT_BROKER_ALLOWED_PEER_GIDS`、`QDRANT_BROKER_SOCKET_MODE`），且刻意不讀取共享 `.env`。主密鑰不得寫入 API 共用的 `.env`、`.env.example` 或任何 Search API 可讀取的設定。`QDRANT_BROKER_JWT_SECRET` 至少 32 位元組，且不可為 `change-` 佔位值。
- **帳號分離（前提）**：Broker 與 Search API 必須以不同 OS 帳號執行，兩者皆不得以 root 執行；Search API 須為無提權能力的獨立服務帳號，且不得與任何持有主密鑰的行程共用 UID（root 或同 UID 可讀取 Broker 行程環境與記憶體）。Search API 端以 `QDRANT_TOKEN_BROKER_UID` 指定可信 Broker UID，連線前核對 socket 與其目錄由該 UID 擁有、目錄不可被群組或其他人寫入、socket 無 other 權限、上層目錄只能由 root 或 Broker 擁有（可寫的上層目錄須為 root 擁有且含 sticky）。Broker 端亦拒絕 `nobody`／`nogroup`（UID／GID 65534）。
- **Peer 驗證**：Broker 透過 Unix Domain Socket 提供服務，以 `SO_PEERCRED` 核對對端 uid／gid 白名單；`SOCKET_MODE` 預設 `0660`，不得含執行位元或 world 位元。Broker 以 `<socket>.lock` 的 flock 防止多個實例重疊，且只移除自己綁定的 socket。
- **權杖範圍**：每次請求只簽發單一 collection、`access: "r"` 的 JWT，存活時間預設 30 秒、上限 60 秒。Broker 核發的權杖僅是 Qdrant 端的限制，**最終授權仍由 PostgreSQL 權威核對**（Tenant／Session／Membership／ACL／已發布 build）。
- **失敗語意**：Broker 不可用、設定缺失、UID 無效或端點查核失敗時，Search API 一律回 `503 KNOWLEDGE_SERVICE_UNAVAILABLE`，且不外洩路徑或 UID。
- **開發端實測（已測試）**：WSL2 以三個 OS 帳號（持有主密鑰的維運者、Broker 專用帳號、無 sudo 的 API 專用帳號）執行真實 PostgreSQL／Qdrant 整合，驗證 API 帳號為非 root 且 UID 與另兩者不同、環境無主密鑰、無法讀取維運者與 Broker 的 `/proc/<pid>/environ` 與 `/proc/<pid>/mem`、搜尋授權正確，且以其取得的權杖寫刪 Qdrant 皆 403。限制：`sudo -n true` 失敗僅為單項提權探測；開發環境 `/mnt/c`（DrvFS）全域可讀，不能作為正式機密檔案隔離的證據。
- **待定**：`docker compose` 目前尚無 Broker 服務，正式部署方式（行程帳號、socket 目錄、Secret 注入）尚未定案。正式部署須於目標主機另行驗證服務帳號權限（含 capabilities）、API 無法讀取秘密來源，且無法修改 Broker 載入的程式；完成前不得宣稱正式環境的權杖隔離已驗收。

## 5. 公開文件政策

可公開架構、通用安全控制、API 契約與合成資料測試報告；不可公開真實環境的帳密、私密網路設定、內部事件紀錄及可立即利用的未修補弱點細節。

正式實作參考：OWASP LLM Top 10、PostgreSQL Row Security Policies、LangGraph Persistence／Interrupt、Qdrant Filter／Multitenancy 官方文件。導入前確認版本與相容性。
