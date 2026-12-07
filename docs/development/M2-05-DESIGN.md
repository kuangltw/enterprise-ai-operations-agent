# M2-05 設計規格：向量工作自動登錄（VectorJobRegistrar）

- **狀態：設計草案 v3（已依雙角色第 1 輪與第 2 輪審查意見修訂，待第 3 輪覆審，尚未實作）**，建立於 2026-12-07，工作分支 `dev/m2-05`。
- **來源缺陷**：[M2-04 向量工作登錄沒有產品呼叫端](issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md)（部署前阻斷，建議 P2）。
- **關聯文件**：[M2-05 規劃](M2-05-PLAN.md)、[M2-05 設計審查與決議歸檔](../reviews/m2-05/DESIGN_REVIEW_LOG.md)、[M2-03 I/O 契約](M2-03-IO-CONTRACT.md)、[當前交接](CURRENT_STATE.md)、[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)。
- **已拍板決策（由主管定案）**：
  1. 採用**選項 B（獨立登錄 Worker）**：以受限 `agent_runtime` 身分掃描「解析完成、無向量工作」的版本後呼叫既有 `vector_index.accept_initial`，**不得改動既有 Worker 隔離邊界與既有授權函式契約**（含維持不修改 `vector_index.scope()`）。
  2. **不納入** `accept_rebuild` 與模型規格切換時的舊版本自動重登。
  3. **不納入** [Ask 回答語言與中文題目](issues/M2-04-ASK-ANSWER-LANGUAGE.md)。
  4. [部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)（Qdrant Token Broker 三帳號隔離、uvicorn＋Nginx、`systemd --system` Parser 與 Ollama 項目）維持在部署階段，不納入 M2-05。
  5. **不動主 `docker-compose.yml`**，將 `vector-registrar` 定義於獨立 override 檔 `docker-compose.workers.yml`，兼顧 M1 CI 預設 Compose 檢核相容與 Compose 層 Fail-Closed 契約。
- **實作與測試狀態聲明**：本文所述之 Migration `0024_vector_initial_candidates`、受控函式 `vector_index.list_initial_candidates`、`apps/api/src/vector_job_registrar.py`、`docker-compose.workers.yml` 與對應測試均為**規劃中（尚未實作、尚未測試）**；既有 `0012`–`0023` Migration、`vector_index.accept_initial`、`document_index_worker.py` 與 `vector_index_worker.py` 為**已實作且已驗證現況**。

---

## 1. 架構與信任邊界

### 1.1 整體資料流與元件位置

M2-05 補齊既有上傳解析與向量建置之間的最後一段產品化銜接，而不耦合既有的兩個隔離 Worker：

```text
[1] HTTP Upload API (agent_runtime)
      └─ upload_recovery.claim / claim_version / finish
         └─ 建立 public.document_index_jobs (pending) + index_auth_grant.accepted
                │
                ▼
[2] PDF Parser Worker (單租戶 agent_index_broker + agent_index_writer, Linux systemd)
      └─ index_worker.claim → MinIO 下載 → 隔離解析 → index_worker.finish
         └─ 寫入 public.document_chunks，document_index_jobs.status = 'completed' + completion_hash
                │
                ▼  【M2-05 新增銜接點】
[3] VectorJobRegistrar (獨立背景行程，受限多租戶 agent_runtime LOGIN：agent_vector_registrar)
      ├─ (a) 唯讀掃描：SELECT * FROM vector_index.list_initial_candidates(
      │                  :model_hash, :limit, :tenant_id, :after_created_at, :after_job_id)
      ├─ (b) 決定性推導：request_key = derive_initial_request_key(tenant_id, source_parse_job_id, model_hash)
      └─ (c) 逐筆短交易：SET LOCAL lock_timeout='2000ms'; SET LOCAL statement_timeout='5000ms';
                        SELECT * FROM vector_index.accept_initial(:tenant_id, :source_job, :model_hash, :request_key)
                └─ 原子建立 vector_index.grants (initial) + vector_index.jobs (pending) + vector_index.admission
                │
                ▼
[4] VectorIndexWorker (單租戶 agent_vector_worker, Linux systemd BGE-M3 + Qdrant)
      └─ vector_index.candidates / claim → 隔離推論 → Manifest 持久化 → Qdrant 寫入與全量對帳 → complete_build
         └─ 寫入 document_publication.hybrid_build_evidence（不自動發布）
                │
                ▼
[5] Owner Publish API → Knowledge Search / Ask API (agent_runtime)
```

### 1.2 信任邊界與權限邊界（不可違反之不變條件）

**信任邊界誠實界定**：`VectorJobRegistrar` 以專屬 `LOGIN` 角色 `agent_vector_registrar` 連線並繼承 `agent_runtime`（`WITH INHERIT TRUE, SET FALSE, ADMIN FALSE`），因此在資料庫權限模型上**與 FastAPI 主行程同位於多租戶 `agent_runtime` TCB（Trusted Computing Base，可信計算基礎）內**——DB 層面同樣保有 `agent_runtime` 既有函式執行權（`upload_recovery.*`、`document_publication.*`、`vector_index.accept_rebuild`）與既有有限表權限。`VectorJobRegistrar` 僅呼叫 `list_initial_candidates` 與 `accept_initial`、不呼叫 `accept_rebuild`、不更動發布狀態，屬於**應用層最小功能節制**，並非由獨立 DB 角色隔離強制執行（若需在 DB 層硬性切離 `agent_runtime`，須改動既有 `accept_internal` 等多個授權函式，超出本階段拍板範圍）。此邊界以四項**補償控制**降低暴露面：(1) 獨立背景行程與獨立連線池；(2) 零 HTTP 端點、零開放連接埠、無外部請求輸入面；(3) 零外部系統憑證（不接觸 MinIO、Qdrant、Ollama、JWT 密鑰或模型權重）；(4) 專屬 `LOGIN` 帳號 `agent_vector_registrar`，於 `vector_index.admission.issuer_name` / `issuer_oid` 與 PostgreSQL 連線稽核日誌中與 FastAPI 帳號明確區隔。

| 元件 | 資料庫身分 | DB 層權限與應用層節制 | 嚴格禁止事項 |
|---|---|---|---|
| **VectorJobRegistrar**（規劃中，新模組 `apps/api/src/vector_job_registrar.py`） | 專屬 `LOGIN` 角色 `agent_vector_registrar`，僅授予 `agent_runtime`（`INHERIT TRUE, SET FALSE, ADMIN FALSE`）；屬多租戶 `agent_runtime` TCB 內 | **DB 層強制**：維持 `agent_runtime` 既有零直接存取閉包，並新增 `vector_index.list_initial_candidates` 唯讀執行權；**應用層節制**：僅呼叫 `vector_index.list_initial_candidates` 與 `vector_index.accept_initial`，選用唯讀讀取本機模型 manifest JSON（僅算 `spec_hash`） | **DB 層強制禁止**：直接讀寫 `vector_index.*`（14 表）、`document_publication.*`（2 表）、`index_auth_grant.accepted`、`upload_recovery.attempts`、`index_auth_epoch.{history,values_seq}`、`index_worker.*`、`public.document_index_jobs`、`public.document_chunks`、`public.document_storage_keys`、`public.document_upload_retired_keys`（View）與 `public.document_versions` 白名單 5 欄以外之全部欄位及表級寫權；禁止持有 `agent_vector_worker`／`agent_index_*`／任何 owner 角色或高權預定義角色；**應用與部署層禁止**：接觸 MinIO、Qdrant、Ollama 或載入模型權重；禁止開放任何 HTTP 端點或接受外部參數指定 `(tenant_id, source_parse_job_id, model_spec_hash)`；禁止呼叫 `accept_rebuild` 或更動發布狀態 |
| **PDF Parser Worker**（既有 `document_index_worker.py`） | 單租戶 `agent_index_broker` / `agent_index_writer` | 既有 `index_worker.*` 契約與單租戶唯讀 MinIO | **維持原樣，零修改**；絕不授予 `agent_runtime`、`list_initial_candidates` 或 `accept_initial` 執行權 |
| **VectorIndexWorker**（既有 `vector_index_worker.py`） | 單租戶 `agent_vector_worker` | 既有 `vector_index.*` Worker 函式、本機 systemd 沙盒與單租戶 Qdrant Collection | **維持原樣，零修改**；絕不授予 `list_initial_candidates`、`accept_initial` 或 `agent_runtime` |
| **FastAPI 主行程**（既有 `apps/api/src/main.py`） | `agent_runtime` | HTTP 請求處理 | 不在 FastAPI 行程內混入背景輪詢排程，避免多 uvicorn worker 重複排程與請求延遲互相干擾 |

### 1.3 獨立設定、連線脫敏、交易逾時與 Manifest 安全原則

- **獨立設定載入（嚴禁耦合 API 共用模組）**：
  - `apps/api/src/vector_job_registrar.py` **嚴禁匯入 `src.settings` 或 `src.db`**（既有 `src.settings` 載入時即讀取 `.env` 並強制依賴 `DATABASE_URL`，`src.db` 載入時即建立未啟用 `hide_parameters=True` 之共用 `Engine`）。
  - 所有組態僅由 `os.environ` 直接讀取，**不自動載入 `.env`**。
  - 資料庫連線 URL 須透過專用設定 `VECTOR_REGISTRAR_DATABASE_URL` 注入，**絕不**靜默回退至可能為超級使用者的 `DATABASE_URL`（僅設 `DATABASE_URL` 而未設 `VECTOR_REGISTRAR_DATABASE_URL`，或設為空字串／純空白，必須 Fail-Closed 拒絕啟動）。
  - **空字串與純空白語意契約（明確區隔）**：
    - `VECTOR_REGISTRAR_TENANT_ID`：僅於環境變數**完全未設定（鍵不存在）**時代表 `None`（全庫有效租戶）；若環境變數存在但為空字串 `""` 或純空白 `"   "`，**一律 Fail-Closed 拒絕啟動**，防止部署漏填意外擴大為全租戶掃描。
    - `VECTOR_REGISTRAR_MODEL_SPEC_HASH`、`VECTOR_REGISTRAR_MODEL_MANIFEST_PATH` 與選填數值變數（`VECTOR_REGISTRAR_POLL_INTERVAL_SECONDS`、`VECTOR_REGISTRAR_BATCH_SIZE`、`VECTOR_REGISTRAR_MAX_BACKOFF_SECONDS`）：收到**空字串 `""`**（如 `.env.example` 留空鍵或 Compose `${VAR:-}` 展開結果）視為**未提供**（分別進入二擇一檢核或套用預設值）；收到**純空白非空字串**（如 `"   "`、`"\t"`）**一律 Fail-Closed 拒絕啟動**。
- **憑證、URL 驗證與 CLI 最外層例外脫敏**：
  - `RegistrarConfig` 的資料庫連線 URL 欄位必須標註 `field(repr=False)`，防止物件字串化或錯誤回溯暴露憑證。
  - 驗證無效 `VECTOR_REGISTRAR_DATABASE_URL`（格式不符、不支援 scheme、缺漏或含非法空白）時所拋出之 `UnsafeWorkerConfiguration`／`ValueError` **絕不得內嵌原始 URL 字串**（僅輸出固定去識別化訊息）。
  - 建立 `Engine`（`create_engine(...)`）若發生任何例外，必須捕捉並以 `raise UnsafeWorkerConfiguration("...") from None` 截斷原始例外鏈，避免驅動或 SQLAlchemy 錯誤帶出含密碼之連線字串。
  - **CLI `main()` 最外層例外捕捉**：`main()` 必須於最外層捕捉全部非 `SystemExit` 例外（對 `KeyboardInterrupt` 乾淨結束），寫入去識別化 `CRITICAL` 日誌後以非零結束碼退出，**嚴禁讓未捕捉例外將含密碼或 SQL 參數之原始 traceback 印至 stderr**。
  - 所有結構化日誌**嚴禁輸出 `str(exc)`、例外訊息原文或含參數之 SQL 片段**，僅允許記錄 `type(exc).__name__`、安全萃取之 `sqlstate`、UUID 識別碼、階段名稱與耗時。
- **獨立安全 `Engine`、連線池上限、交易逾時與隔離等級（SQLAlchemy 2.x 實測契約）**：
  - 由 Registrar 工廠函式建立獨立 SQLAlchemy `Engine`，強制指定：
    - `echo=False`、`echo_pool=False`、`hide_parameters=True`
    - `isolation_level="READ COMMITTED"`（**必須顯式設定**，嚴禁 `AUTOCOMMIT`）
    - `pool_size=2`、`max_overflow=2`、`pool_pre_ping=True`
    - `connect_args={"connect_timeout": 5, "options": "-c lock_timeout=2000ms -c statement_timeout=5000ms"}`
  - **非本機 TLS 建議**：資料庫主機非本機（`localhost`／`127.0.0.1`／`::1`／單機內部 Docker bridge）時，正式部署建議於 `VECTOR_REGISTRAR_DATABASE_URL` 強制設定 `sslmode=verify-full`（最低不得低於 `sslmode=require`）。
  - `_assert_safe_engine(db_engine)` 於建構、啟動探活與每次巡檢前強制驗證（以下均對齊 SQLAlchemy 2.x 實測屬性結構）：
    1. 取得底層實體：`base_engine = getattr(db_engine, "engine", db_engine)`（同時相容 `Engine` 與 `OptionEngine`）。
    2. 查詢與連線池日誌及參數隱藏：
       - `base_engine.echo is False`
       - `not getattr(getattr(base_engine, "pool", None), "echo", False)`（SQLAlchemy 2.x 的 `echo_pool=True`／`"debug"` 實際寫入 `pool.echo`，`Engine` 本身無 `echo_pool` 屬性）
       - `base_engine.hide_parameters is True`
    3. 隔離等級強制顯式 `"READ COMMITTED"` 且嚴禁 `"AUTOCOMMIT"`：
       - 同時讀取 `opt_iso = db_engine.get_execution_options().get("isolation_level")` 與 `dialect_iso = getattr(base_engine.dialect, "_on_connect_isolation_level", None)`（SQLAlchemy 2.x 中 `create_engine(..., isolation_level="AUTOCOMMIT")` 存於 `dialect._on_connect_isolation_level` 而非 `get_execution_options()`）。
       - `opt_iso` 與 `dialect_iso` 任一經大小寫正規化後皆不得為 `"AUTOCOMMIT"`，且凡非 `None` 者均不得為 `"READ COMMITTED"` 以外之值；同時要求**兩者至少其一必須顯式為 `"READ COMMITTED"`**（禁止未顯式設定或退回驅動預設）。
    4. Logger 層級檢查：`logging.getLogger("sqlalchemy.engine")`、`logging.getLogger("sqlalchemy.engine.Engine")`、`logging.getLogger("sqlalchemy.pool")`、`base_engine.logger` 以及 `base_engine.pool.logger`（若 `pool` 存在）**全部**皆未啟用 `DEBUG`（`not logger.isEnabledFor(logging.DEBUG)` 且有效層級高於 `logging.DEBUG`）。
  - **`verify_ready()` 連線期實證防線**：除先執行 `_assert_safe_engine(db_engine)` 外，必須於 `with engine.begin() as db:` 單一交易區塊內完成以下四項實證檢核（防止 PostgreSQL + psycopg 3 在 `autocommit=True` 模式下 `SHOW transaction_isolation` 仍回傳 `'read committed'` 卻使 `SET LOCAL` 靜默失效）：
    1. `SHOW transaction_isolation` 回傳 `'read committed'`；
    2. 底層 DBAPI 連線非 autocommit：`not getattr(db.connection.driver_connection, "autocommit", False)` 且 `db.in_transaction()` 為真；
    3. 實測 `SET LOCAL lock_timeout = '2000ms'` 後立即執行 `SHOW lock_timeout`，驗證回傳值嚴格等於 `'2s'`；
    4. 試呼 `vector_index.list_initial_candidates` 驗證角色閉包與 `hybrid_v1` 模型存活性。
  - **雙層交易逾時防線**：既有 `vector_index.accept_initial`／`accept_internal`（`0018`／`0021`）未內建 `SET LOCAL lock_timeout` 與 `SET LOCAL statement_timeout`；本設計維持不修改 `accept_internal`，改由 `VectorJobRegistrar` 同時在 (1) Engine 連線層 `connect_args.options` 與 `connect_timeout`，以及 (2) **每一筆 `accept_initial` 獨立短交易開頭顯式執行 `SET LOCAL lock_timeout = '2000ms'` 與 `SET LOCAL statement_timeout = '5000ms'`**（確保即使測試或外部傳入未帶 `connect_args.options` 之 `Engine`，每筆短交易仍強制受 2 秒鎖逾時與 5 秒敘述逾時約束）。
- **`model_spec_hash` 與硬性強制 `hybrid_v1` + Manifest 安全讀取**：
  - `model_spec_hash` 僅可來自可信部署設定，且不論來源為何，**硬性強制 `profile_version == "hybrid_v1"`（不可停用、不提供覆寫旗標）**，因為 M2-04 發布契約僅對 `hybrid_v1` 寫入 `document_publication.hybrid_build_evidence`：
    - `VECTOR_REGISTRAR_MODEL_SPEC_HASH`（64 字元小寫十六進位 SHA-256；空字串視為未提供、純空白拒絕），或
    - `VECTOR_REGISTRAR_MODEL_MANIFEST_PATH`（指向不可變本機模型 manifest JSON，由 `ModelSpec.spec_hash` 計算並硬性驗證 `profile_version == "hybrid_v1"`；空字串視為未提供、純空白拒絕）。
    - 兩者同時設定時必須完全一致，否則啟動階段即 Fail-Closed 拒絕啟動。
  - **Manifest 檔安全讀取契約**：
    - **POSIX 系統**：以 `fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)` 開啟後，立即置於 `try ... finally` 保護中（若於轉交 `os.fdopen` 前任一步驟驗證失敗或發生例外，**必須執行 `os.close(fd)`** 絕不洩漏檔案描述符）；對檔案描述符執行 `os.fstat(fd)` 驗證 `stat.S_ISREG(st.st_mode)` 且 `st.st_size <= 65536`（上限 64 KiB），並讀取至多 `65537` bytes 雙重確認檔案未超限。
    - **Windows 系統**（不提供 `O_NOFOLLOW`/`O_CLOEXEC`）：先以 `lstat_res = os.lstat(path)` 驗證 `not stat.S_ISLNK(lstat_res.st_mode)`、**檢查 `(getattr(lstat_res, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) == 0`**（防符號連結、目錄接合點與 NTFS reparse point）且 `stat.S_ISREG(lstat_res.st_mode)`；再以 `fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))` 開啟並置於 `try ... finally` 保護中（驗證失敗或發生例外**必須 `os.close(fd)`**），對 `fstat_res = os.fstat(fd)` 複驗 `stat.S_ISREG(fstat_res.st_mode)`、`fstat_res.st_size <= 65536`，且**核對 `(fstat_res.st_dev, fstat_res.st_ino) == (lstat_res.st_dev, lstat_res.st_ino)`**（緩解 `lstat` 與 `open` 間之 TOCTOU 替換），再讀取至多 `65537` bytes。
    - 解析 JSON 時使用 `json.loads(text, parse_constant=_reject_constant)` 明確拒絕 `NaN`、`Infinity`、`-Infinity`；頂層必須為 `dict`。
    - 整數欄位（`dimensions`、`vocab_size`）必須以 `type(val) is int` 嚴格檢核（拒絕 `bool`、浮點數與字串隱式轉型）；字串欄位以 `type(val) is str` 檢核；`profile_version` 必須等於 `"hybrid_v1"`。

---

## 2. 候選查詢與租戶隔離（Migration 決策與證據）

### 2.1 是否需要新 SQL 函式與 Migration？——實證結論

**結論：需要新增一支唯讀 `SECURITY DEFINER` 受控函式 `vector_index.list_initial_candidates`，並透過向前 Migration `0024_vector_initial_candidates`（`.py` + `.sql`）建立。** 不新增資料表、不修改既有資料表欄位或約束、不修改任何既有函式（`accept_initial`、`accept_rebuild`、`accept_internal`、`scope` 等全數維持原狀）。

> **已審可接受取捨（關於 `vector_index.scope()`）**：本規格維持不修改既有 `vector_index.scope()`（不於 `scope()` 內補加對 `vector_index.list_initial_candidates` 的 `has_function_privilege` 檢查）是已審可接受取捨，由 `0024` Migration Postflight（以 `aclexplode` 嚴格白名單驗證 `list_initial_candidates` 僅 `agent_vector_owner` 與 `agent_runtime` 且 `NOT is_grantable`）以及整合測試 **P2**（實測 `agent_vector_worker` 呼叫 `list_initial_candidates` 必遭 `42501` 拒絕）共同補強。

**現況程式碼與 Migration 實證（為何無法以既有表／檢視直接查詢）**：

1. **`public.document_index_jobs` 對 `agent_runtime` 完全不可讀**：`0012_upload_recovery.sql`（L273–281）與後續 `0013`–`0023` 從未授予 `agent_runtime` 對 `public.document_index_jobs` 的 `SELECT` 權限，無法得知哪些解析工作已達 `status = 'completed'` 及其 `id`。
2. **`public.document_versions` 權限不足且狀態語意不同**：`0012_upload_recovery.sql`（L280–281）僅授予 `agent_runtime` 讀取 `(tenant_id, document_id, version, storage_status, indexing_status)` 五欄，不含主鍵 `id` 與敏感欄；且 `indexing_status` 在解析完成後仍維持 `'pending'`（僅於 `document_publication.publish` 才轉為 `'ready'`），無法區分「待解析／解析中」與「解析完成」。
3. **`index_auth_grant.accepted` 禁止 `agent_runtime` 讀取**：`0014_index_auth_grant.sql`（L79、L105）明文撤銷 `agent_runtime` 權限，`0022_m2_04_publication_and_versions.sql`（L630、L1372）於執行期與 Postflight 強制驗證零權限。
4. **`vector_index.*` 全部 14 張表禁止 `agent_runtime` 讀取**：`0021_vector_manifest_persistence.sql` 的 `vector_index.accept_internal()`（L173–218）在每次呼叫 `accept_initial()` 時**執行期檢查**呼叫者及其繼承角色對 `vector_index.{grants, jobs, admission, model_registry, ...}` 必須為零表級／零欄級權限，否則拋出 `42501: 向量接受登入無權`。若直接開放表或檢視的 `SELECT` 給 `agent_runtime`，會直接破壞既有權限閉包並導致 `accept_initial` 無法運作。
5. **既有 9 支授予 `agent_runtime` 的函式皆無此能力**：盤點 `0012`–`0023` 全數 `GRANT EXECUTE ... TO agent_runtime`，僅包含 `upload_recovery.{claim, claim_version, finish}`、`vector_index.{accept_initial, accept_rebuild}` 與 `document_publication.{get_document_status_info, publish, list_authorized_publications, verify_query_chunks}`，無任何函式可列出待登錄解析工作。
6. **不擴大 `agent_vector_owner` 任何表權限**：核對 `0018_vector_admission.sql`（L40–44、L50）與 `0021_vector_manifest_persistence.sql`（L51），`agent_vector_owner` 已擁有查詢所需全部資料表的 `SELECT` 權限（`vector_index.model_registry`、`vector_index.grants`、`public.document_index_jobs`、`index_auth_grant.accepted`、`public.users`、`public.tenants`、`public.memberships`、`public.documents`、`public.document_user_acl`、`public.document_versions`、`public.document_storage_keys`、`upload_recovery.attempts`），因此以 `agent_vector_owner` 作為新函式擁有者完全不需新增任何表級授權。

### 2.2 新受控 SQL 函式規格：`vector_index.list_initial_candidates`

```sql
CREATE FUNCTION vector_index.list_initial_candidates(
  p_model_spec_hash text,
  p_limit integer DEFAULT 50,
  p_tenant_id uuid DEFAULT NULL,
  p_after_created_at timestamptz DEFAULT NULL,
  p_after_job_id uuid DEFAULT NULL
)
RETURNS TABLE (
  tenant_id uuid,
  source_parse_job_id uuid,
  parse_created_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
```

- **擁有者與權限**：
  - `ALTER FUNCTION vector_index.list_initial_candidates(text, integer, uuid, timestamptz, uuid) OWNER TO agent_vector_owner;`
  - `REVOKE ALL ON FUNCTION vector_index.list_initial_candidates(text, integer, uuid, timestamptz, uuid) FROM PUBLIC, agent_vector_worker;`
  - `GRANT EXECUTE ON FUNCTION vector_index.list_initial_candidates(text, integer, uuid, timestamptz, uuid) TO agent_runtime;`
- **逾時與鎖策略**：
  - 函式開頭設定 `SET LOCAL lock_timeout = '2000ms';`、`SET LOCAL statement_timeout = '5000ms';`。
  - 取得 `PERFORM pg_advisory_xact_lock_shared(1201201);`（與維護窗口序列化，對齊全系統鎖序第 1 階）。
  - **不取得任何資料列鎖（無 `FOR SHARE` / `FOR UPDATE`）**，維持純唯讀、無副作用，避免阻塞上傳、解析、向量 Worker 或發布交易。
- **呼叫者完整遞移角色閉包檢查（比照 `0021` L173–205、`0022` L623–646 與 `0023` `vector_index.scope()` L236–266 模式）**：
  任一條件不符即 `RAISE EXCEPTION '向量候選查詢登入無權' USING ERRCODE = '42501'`：
  1. **會話與呼叫身分前提**：
     - `current_setting('transaction_isolation') = 'read committed'`
     - `current_setting('session_replication_role') = 'origin'`
     - `current_setting('role') = 'none'`
     - `session_user` 於 `pg_roles` 必須滿足 `rolcanlogin = true` 且 `NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)`。
     - `pg_has_role(session_user, 'agent_runtime', 'USAGE')` 為真，且 `has_function_privilege(session_user, 'vector_index.accept_initial(uuid,uuid,text,uuid)', 'EXECUTE')` 為真（驗證呼叫者確具 `accept_initial` 執行權）。
  2. **10 個核心角色互斥矩陣（完整涵蓋 `agent_publication_owner`）**：
     - 除必具之 `agent_runtime` 外，對其餘 9 個核心角色禁止 `MEMBER`、`SET` 或 `USAGE` 任何歸屬：
       `agent_vector_worker`、`agent_vector_owner`、`agent_upload_owner`、`agent_auth_epoch_owner`、`agent_index_owner`、`agent_index_broker`、`agent_index_writer`、`agent_index_runtime`、`agent_publication_owner`。
  3. **完整遞移角色閉包展開（`r.oid = session_user::regrole OR pg_has_role(session_user, r.oid, 'MEMBER')`）**：
     對閉包內每一角色 `r` 檢查以下所有禁止項：
     - **特權屬性**：`r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls`。
     - **5 個 PostgreSQL 預定義高權限角色**：`r.rolname IN ('pg_read_all_data', 'pg_write_all_data', 'pg_execute_server_program', 'pg_read_server_files', 'pg_write_server_files')` 或 `pg_has_role(r.oid, <該 5 角色>, 'MEMBER')` / `'SET'`。
     - **`pg_auth_members.admin_option`**：`EXISTS (SELECT 1 FROM pg_auth_members am WHERE am.member = r.oid AND am.admin_option)`（且對 `session_user` 額外確認不得持有任何 `admin_option`）。
     - **關鍵參數修改權限**：`has_parameter_privilege(r.oid, 'session_replication_role', 'SET,ALTER SYSTEM')`（對齊 `0013` L31／`0014` L61）。
     - **Schema 權限閉包（對齊 `0023` `vector_index.scope()`）**：
       - 對 `vector_index`、`document_publication`、`public`、`upload_recovery`：禁止擁有 `'CREATE'` 權限（`agent_runtime` 僅合法持有受控函式所需之 `USAGE`）。
       - 對內部隔離 Schema `index_worker`、`index_auth_grant`、`index_auth_epoch`：禁止擁有 **`'USAGE,CREATE'`**（連 `USAGE` 亦嚴格禁止）。
     - **敏感表、檢視表與序列零權限（一律以 `pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace` 傳 `c.oid` 查詢，絕不傳文字 `schema.table`，避免呼叫者無 Schema `USAGE` 時觸發非預期 `42501` 解析失敗）**：
       - `vector_index.*` 全部 14 張表（`grants`, `jobs`, `admission`, `worker_login_identities`, `worker_bindings`, `builds`, `leases`, `execution_blocks`, `stage_permits`, `manifests`, `manifest_chunks`, `model_registry`, `operations`, `candidate_heads`）：零表級（`SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER`）與零欄級（`SELECT,INSERT,UPDATE,REFERENCES`）權限。
       - `document_publication.*` 2 張表（`current_publications`, `hybrid_build_evidence`）：零表級與零欄級權限。
       - `public` 敏感表與 View：`public.document_index_jobs`、`public.document_chunks`、`public.document_storage_keys`、**`public.document_upload_retired_keys`（由 `0011` 建立之 superuser View，暴露退役 `storage_key`）**：以 `c.oid` 驗證零表級與零欄級權限。
       - `index_auth_grant.accepted`、`upload_recovery.attempts`、`index_auth_epoch.history`：零表級與零欄級權限。
       - `index_worker.*` 全部表（`broker_bindings`, `broker_login_identities`, `stage_permits`）：零表級與零欄級權限。
       - `index_auth_epoch.values_seq`：以 `c.oid` 檢查 `has_sequence_privilege(r.oid, c.oid, 'USAGE,SELECT,UPDATE')` 必為假。
       - **`public.document_versions` 採 `pg_attribute` 動態正面白名單補集檢查（Fail-Closed，涵蓋既有 `storage_key_state`/`upload_operation` 及未來新增欄位）**：透過 `pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace` 取 `c.oid` 後，對閉包內每一角色 `r` 強制驗證：
         1. **表級零寫權**：`has_table_privilege(r.oid, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')` 必為假。
         2. **白名單 5 欄以外之全部欄位零任何欄級權限**：查詢 `pg_catalog.pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped AND a.attname NOT IN ('tenant_id', 'document_id', 'version', 'storage_status', 'indexing_status')`，任一欄位若滿足 `has_column_privilege(r.oid, c.oid, a.attnum, 'SELECT,INSERT,UPDATE,REFERENCES')` 即拒絕。
         3. **白名單 5 欄零寫權**：查詢上述 5 個白名單欄位（`tenant_id`, `document_id`, `version`, `storage_status`, `indexing_status`），任一欄位若滿足 `has_column_privilege(r.oid, c.oid, a.attnum, 'INSERT,UPDATE,REFERENCES')` 即拒絕。
- **參數檢核與硬性 `hybrid_v1` 模型存活性檢核**：
  - `p_model_spec_hash IS NULL OR p_model_spec_hash !~ '^[0-9a-f]{64}$'` → 拋出 `22023`。
  - `p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 200` → 拋出 `22023`（防止無界查詢 DoS）。
  - `(p_after_created_at IS NULL) <> (p_after_job_id IS NULL)` → 拋出 `22023`（Keyset 游標兩欄位必須同為 `NULL` 或同非 `NULL`）。
  - **硬性強制 `hybrid_v1`（對齊 `0023` L1026／L1202，不可停用）**：
    ```sql
    IF NOT EXISTS (
      SELECT 1 FROM vector_index.model_registry mr
      WHERE mr.model_spec_hash = p_model_spec_hash
        AND mr.profile_version = 'hybrid_v1'
        AND mr.state = 'active'
    ) THEN
      RAISE EXCEPTION '未登錄、已停用或非 hybrid_v1 的向量模型規格' USING ERRCODE = '42501';
    END IF;
    ```
    即使目前無候選，啟動探活仍可立即偵測無效／`retired`／`dense_v1` 模型並 Fail-Closed。

### 2.3 候選查詢條件、2×2 無 `OR` 靜態分支與索引設計

候選查詢的 `WHERE` / `JOIN` 設計必須同時滿足三項目標：(1) **嚴格租戶隔離與零敏感資料外洩**；(2) **預濾已撤權版本並支援 Keyset 有限翻頁，消除 Head-of-Line Blocking（隊頭阻塞）**；(3) **強制以 2×2 無 `OR` 靜態分支查詢精準命中局部索引**，防止 PostgreSQL generic plan 因 `p_after_created_at IS NULL OR ...` 等 `OR` 謂詞退化為全局部索引掃描。

**強制實作規範（2×2 無 `OR` 靜態分支）**：`0024_vector_initial_candidates.sql` 中 `vector_index.list_initial_candidates` **必須**依 `(p_tenant_id IS NULL / IS NOT NULL)` × `(p_after_created_at IS NULL / IS NOT NULL)` 拆分為 4 個靜態 `IF / ELSIF` 分支（嚴禁使用 `p_after_created_at IS NULL OR ...` 或 `p_tenant_id IS NULL OR ...`）：

| 分支 | 條件 | 靜態 `WHERE` 附加謂詞 | 命中索引 |
|---|---|---|---|
| **分支 1** | `p_tenant_id IS NULL AND p_after_created_at IS NULL` | （無額外租戶或游標謂詞） | `idx_document_index_jobs_completed_created` |
| **分支 2** | `p_tenant_id IS NULL AND p_after_created_at IS NOT NULL` | `AND (dij.created_at, dij.id) > (p_after_created_at, p_after_job_id)` | `idx_document_index_jobs_completed_created`（索引範圍掃描） |
| **分支 3** | `p_tenant_id IS NOT NULL AND p_after_created_at IS NULL` | `AND dij.tenant_id = p_tenant_id` | `idx_document_index_jobs_tenant_completed_created` |
| **分支 4** | `p_tenant_id IS NOT NULL AND p_after_created_at IS NOT NULL` | `AND dij.tenant_id = p_tenant_id AND (dij.created_at, dij.id) > (p_after_created_at, p_after_job_id)` | `idx_document_index_jobs_tenant_completed_created`（索引範圍掃描） |

各分支共用之查詢主體（概念 SQL，實作於 `0024_vector_initial_candidates.sql` 之 4 個無 `OR` 靜態 `RETURN QUERY` 分支）：

```sql
SELECT dij.tenant_id, dij.id AS source_parse_job_id, dij.created_at AS parse_created_at
FROM public.document_index_jobs dij
-- 1. 來源必須有 0014 不可變入隊授權快照，且租戶與版本完全對齊（排除 0014 前無 grant 孤兒列）
JOIN index_auth_grant.accepted ag
  ON (ag.tenant_id, ag.job_id, ag.version_id) = (dij.tenant_id, dij.id, dij.document_version_id)
-- 2. 五維授權存活性與五維 auth_epoch 預濾（對齊 accept_internal initial 語意，防止撤權列阻塞佇列）
JOIN public.users u
  ON u.id = ag.actor_id AND u.status = 'active' AND u.auth_epoch = ag.user_epoch
JOIN public.tenants tn
  ON tn.id = dij.tenant_id AND tn.status = 'active' AND tn.auth_epoch = ag.tenant_epoch
JOIN public.memberships m
  ON (m.tenant_id, m.user_id) = (dij.tenant_id, ag.actor_id)
 AND m.role IN ('admin', 'manager', 'staff') AND m.auth_epoch = ag.membership_epoch
JOIN public.documents d
  ON (d.tenant_id, d.id, d.owner_id, d.status) = (dij.tenant_id, ag.document_id, ag.actor_id, 'active')
 AND d.auth_epoch = ag.document_epoch
JOIN public.document_user_acl dua
  ON (dua.tenant_id, dua.document_id, dua.user_id) = (dij.tenant_id, ag.document_id, ag.actor_id)
 AND dua.auth_epoch = ag.acl_epoch
-- 3. 儲存版本與 live 鍵／upload attempt 完整性預濾
JOIN public.document_versions dv
  ON (dv.tenant_id, dv.document_id, dv.id) = (dij.tenant_id, ag.document_id, ag.version_id)
 AND dv.recovery_managed
 AND dv.storage_status = 'stored'
 AND (dv.storage_namespace, dv.active_storage_key, dv.storage_generation)
     = (ag.namespace, ag.storage_key, ag.generation)
WHERE dij.status = 'completed'
  AND dij.completion_hash IS NOT NULL
  -- 依 2×2 靜態分支決定是否附帶下列靜態謂詞（絕不使用 OR）：
  -- [分支 3、4] AND dij.tenant_id = p_tenant_id
  -- [分支 2、4] AND (dij.created_at, dij.id) > (p_after_created_at, p_after_job_id)
  AND EXISTS (
    SELECT 1 FROM public.document_storage_keys dsk
    WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id,
           dsk.document_version_id, dsk.generation, dsk.state)
        = (ag.namespace, ag.storage_key, dij.tenant_id, ag.document_id,
           ag.version_id, ag.generation, 'live')
  )
  AND EXISTS (
    SELECT 1 FROM upload_recovery.attempts ura
    WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id,
           ura.generation, ura.storage_key, ura.actor_id, ura.state)
        = (ag.attempt_id, dij.tenant_id, ag.document_id, ag.version_id,
           ag.generation, ag.storage_key, ag.actor_id, 'stored')
  )
  -- 4. 排除「已有任何向量授權／工作」的解析工作（硬性落實模型切換不自動重登舊版本）
  AND NOT EXISTS (
    SELECT 1 FROM vector_index.grants vg
    WHERE vg.tenant_id = dij.tenant_id
      AND vg.source_parse_job_id = dij.id
  )
ORDER BY dij.created_at ASC, dij.id ASC
LIMIT p_limit;
```

**關鍵設計說明與不變條件**：

1. **租戶隔離前提**：
   - 所有跨表關聯（`dij` ↔ `ag` ↔ `m` ↔ `d` ↔ `dua` ↔ `dv` ↔ `dsk` ↔ `ura` ↔ `vg`）皆以複合 `tenant_id` 鍵綁定，不可能把租戶 A 的解析工作對應到租戶 B 的文件、版本或向量授權。
   - 支援選填 `p_tenant_id` 進行單租戶範圍限定；`p_tenant_id IS NULL` 時僅回傳各有效租戶自身的 `(tenant_id, source_parse_job_id, parse_created_at)`，完全不回傳 `storage_key`、`actor_id`、`document_id`、`version_id`、`completion_hash` 或任何區塊內容。
2. **「無向量工作」定義與模型切換不重登**：
   - 因 `public.document_index_jobs` 具備 `UNIQUE (tenant_id, document_version_id)`（`0009`），單一文件版本最多僅對應一筆 `source_parse_job_id`。
   - `NOT EXISTS (SELECT 1 FROM vector_index.grants vg WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)` 刻意**不以 `vg.model_spec_hash = p_model_spec_hash` 限定**：只要該版本已存在任何模型（例如歷史 `dense_v1` 或先前的 `hybrid_v1`）或任何終態（`completed`/`failed`/`revoked`）之向量授權，即不再納入初始自動登錄，從 SQL 層面硬性防止模型規格切換時觸發全庫舊版本重登風暴。
3. **非權威快照原則（Advisory Only）**：
   - `list_initial_candidates` 僅為無鎖提示查詢，**不是授權線性化點**。
   - 真正具原子性的五維 epoch 鎖定、來源存活性檢查、`vector_initial_once` 唯一性保護與 `admission` 收據建立，一律由後續逐筆獨立交易中的 `vector_index.accept_initial()` 於共同鎖序下權威執行。
4. **查詢效能索引（共 3 個非破壞性索引）**：
   - 全庫局部索引（覆蓋 `tenant_id` 減少回表）：
     `CREATE INDEX idx_document_index_jobs_completed_created ON public.document_index_jobs (created_at, id) INCLUDE (tenant_id) WHERE status = 'completed';`
   - 單租戶局部索引（供 `p_tenant_id IS NOT NULL` 分支直接索引掃描）：
     `CREATE INDEX idx_document_index_jobs_tenant_completed_created ON public.document_index_jobs (tenant_id, created_at, id) WHERE status = 'completed';`
   - 向量授權反查索引（加速 `NOT EXISTS` 排除）：
     `CREATE INDEX idx_vector_grants_tenant_source_job ON vector_index.grants (tenant_id, source_parse_job_id);`

### 2.4 `0024_vector_initial_candidates` Migration 維護視窗、Preflight 與 Postflight 契約

`0024` 沿用 `0018`–`0023` 排空維護視窗單交易模式，支援含既有存量資料平滑向前升級；`downgrade()` 依慣例拋出例外禁止降版。

- **Preflight 執行順序與強制檢核**：
  1. `SET LOCAL search_path = pg_catalog, public, pg_temp;`
  2. **`SET LOCAL lock_timeout = '2000ms';` 與基礎 `SET LOCAL statement_timeout = '10000ms';` 必須置於 `SELECT pg_advisory_xact_lock(1201201);` 之前**，防止取全域維護鎖與 Preflight 檢核處於無上限等待。
  3. `SELECT pg_advisory_xact_lock(1201201);`
  4. **明確 `LOCK TABLE` 清單（嚴格依 `0018`／`0023` 慣例順序）**：
     ```sql
     LOCK TABLE public.document_index_jobs, index_auth_grant.accepted,
       vector_index.model_registry, vector_index.grants
       IN ACCESS EXCLUSIVE MODE NOWAIT;
     ```
  5. **維護視窗、10 核心角色與防重套檢查（`DO $$ ... $$`）**：
     - `transaction_isolation = 'read committed'`、`session_replication_role = 'origin'`、`current_user` 為 superuser、無 `pg_prepared_xacts`、無其他 `client backend`（`pid <> pg_backend_pid()`）。
     - `pg_default_acl` 檢查**同時涵蓋 `current_user` 與 `agent_vector_owner`**（`EXISTS (SELECT 1 FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole))`）。
     - **完整 10 核心角色屬性與兩兩零交叉檢核**：完整列舉 10 個核心角色（`agent_runtime`、`agent_vector_worker`、`agent_vector_owner`、`agent_upload_owner`、`agent_auth_epoch_owner`、`agent_index_owner`、`agent_index_broker`、`agent_index_writer`、`agent_index_runtime`、`agent_publication_owner`），逐一驗證全部皆存在、均為 `NOLOGIN` 且 `NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)`，且**任兩個不同核心角色（`r1.oid <> r2.oid`）之間皆不得存在 `pg_has_role(r1.oid, r2.oid, 'MEMBER')` 或 `pg_has_role(r1.oid, r2.oid, 'SET')`（兩兩零交叉）**；另檢核非 superuser 不得持有 5 個預定義高權角色（`pg_read_all_data`／`pg_write_all_data`／`pg_execute_server_program`／`pg_read_server_files`／`pg_write_server_files`）或對 `current_user` 之 `MEMBER`/`SET`。
     - 必要前置物件存在性：`to_regclass('vector_index.model_registry')`、`to_regclass('vector_index.grants')`、`to_regclass('public.document_index_jobs')`、`to_regclass('index_auth_grant.accepted')`、`to_regclass('public.document_upload_retired_keys')`、`to_regprocedure('vector_index.accept_initial(uuid,uuid,text,uuid)')` 皆非 `NULL`，且 `vector_index.model_registry` 具 `profile_version` 欄（確認 `0023` 已套用）。
     - **防重套檢查**：
       - `to_regprocedure('vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)') IS NOT NULL`
       - 或 `EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'vector_index' AND p.proname = 'list_initial_candidates')`
       - 或 `to_regclass('public.idx_document_index_jobs_completed_created') IS NOT NULL`
       - 或 `to_regclass('public.idx_document_index_jobs_tenant_completed_created') IS NOT NULL`
       - 或 `to_regclass('vector_index.idx_vector_grants_tenant_source_job') IS NOT NULL`
       任一成立即拋出例外中止。
  6. **建索引階段 `statement_timeout` 動態收放**：完成 Preflight 後，**建立 3 個索引前將敘述逾時調至 `SET LOCAL statement_timeout = '60000ms';`**（維護視窗已排空全部其他 client backend 且已鎖表，避免中等存量建索引誤超時），**3 個索引建置完成後立即恢復為 `SET LOCAL statement_timeout = '5000ms';`**，再執行 `CREATE FUNCTION`、授權與 Postflight（函式內部亦維持 `'5000ms'`）。
- **Postflight 強制驗證（`DO $$ ... $$`）**：
  1. **函式唯一性與簽名**：`SELECT count(*) = 1` 確認 `vector_index.list_initial_candidates` 僅有唯一多載，且 `oid = 'vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)'::regprocedure`。
  2. **函式安全屬性**：`proowner = 'agent_vector_owner'::regrole`、`prosecdef = true`、`proconfig = ARRAY['search_path=pg_catalog, pg_temp']`。
  3. **`aclexplode` 嚴格白名單**：對 `aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner)))` 檢查授權紀錄：
     - 除 `a.grantee = p.proowner`（`agent_vector_owner`）外，**僅允許 `a.grantee = 'agent_runtime'::regrole AND a.grantor = p.proowner AND a.privilege_type = 'EXECUTE' AND NOT a.is_grantable`**；
     - 並確認 `has_function_privilege('agent_runtime', p.oid, 'EXECUTE')` 為真、`has_function_privilege('public', p.oid, 'EXECUTE')` 與 `has_function_privilege('agent_vector_worker', p.oid, 'EXECUTE')` 皆為假。
  4. **索引有效性（`indisvalid`）**：核對 3 個新建索引於 `pg_class` JOIN `pg_index` 中均存在且 `indisvalid = true AND indisready = true`。
  5. **複驗 `pg_default_acl`**：再次確認 `NOT EXISTS (SELECT 1 FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole))`。
  6. **完整零權限閉包不退化（全量以 `c.oid` 核對，與 §2.2 一致）**：確認 `agent_runtime` 對以下所有受保護物件均維持零表級／零欄級權限：
     - `vector_index.*` 全部 14 張表（`grants`, `jobs`, `admission`, `worker_login_identities`, `worker_bindings`, `builds`, `leases`, `execution_blocks`, `stage_permits`, `manifests`, `manifest_chunks`, `model_registry`, `operations`, `candidate_heads`）；
     - `document_publication.*` 2 張表（`current_publications`, `hybrid_build_evidence`）；
     - `public` 敏感表與 View：`public.document_index_jobs`、`public.document_chunks`、`public.document_storage_keys`、**`public.document_upload_retired_keys`（View）**；
     - `index_auth_grant.accepted`、`upload_recovery.attempts`、`index_auth_epoch.history`、`index_auth_epoch.values_seq`（零 `USAGE,SELECT,UPDATE`）；
     - `index_worker.*` 全部 3 張表（`broker_bindings`, `broker_login_identities`, `stage_permits`）；
     - `public.document_versions`（採 `pg_attribute` 動態正面白名單補集檢查：白名單 5 欄以外全部欄位零 `SELECT,INSERT,UPDATE,REFERENCES`，白名單 5 欄零 `INSERT,UPDATE,REFERENCES`，表級零寫權）；
     - Schema 權限：`agent_runtime` 對 `index_worker`、`index_auth_grant`、`index_auth_epoch` 零 `'USAGE,CREATE'`，對 `public`、`vector_index`、`upload_recovery`、`document_publication` 零 `'CREATE'`；且 `agent_vector_owner` 對 `vector_index` Schema 無 `'CREATE'`。

---

## 3. `request_key` 決定性推導

### 3.1 契約動機

`vector_index.accept_initial(t, source_job, model_hash, request_key)` 的冪等機制依賴雙重約束（`0017` L41、L45；`0021` L259–290）：
- `UNIQUE (tenant_id, request_id)`：相同 `(tenant_id, request_key)` 且 `(kind, source_parse_job_id, model_spec_hash)` 相符 → 回傳 `outcome = 'replay'`（安全冪等）。
- `vector_initial_once`：`UNIQUE (tenant_id, source_parse_job_id, model_spec_hash) WHERE kind = 'initial'`：若以**不同** `request_key` 重覆登錄同一筆來源與模型 → 觸發 `unique_violation` 並拋出 `22023: 向量接受請求衝突`。

因此，若採隨機 `uuid4()`，在雙 Registrar 並行掃描或 commit-after-timeout 重試時，會將正常的冪等重播變成 `22023` 衝突。`request_key` 必須為 `(tenant_id, source_parse_job_id, model_spec_hash)` 的**決定性純函式**。

### 3.2 決定性推導演算法（RFC 4122 UUIDv5）

- **固定命名空間 UUID**（專案專屬常數，由固定 OID 名稱推導，寫入程式碼並以單元測試鎖定）：
  ```python
  VECTOR_INITIAL_REQUEST_NAMESPACE = uuid.uuid5(
      uuid.NAMESPACE_OID,
      "enterprise-ai-operations-agent:vector-initial-admission:v1",
  )
  # 固定值：UUID("a310cf47-4819-5694-b2b2-463679304d38")
  ```
- **正規化輸入字串**（固定版本標籤、固定操作類別、固定分隔符 `|`，防止欄位拼接歧義）：
  - `tenant_id`：驗證為 `UUID` 實例，正規化為小寫標準 36 字元字串（`str(tenant_id).lower()`）。
  - `source_parse_job_id`：驗證為 `UUID` 實例，正規化為小寫標準 36 字元字串（`str(source_parse_job_id).lower()`）。
  - `model_spec_hash`：驗證符合 `^[0-9a-f]{64}$`（拒絕大寫、空白或非法長度，避免同模型不同表示產生不同鍵）。
  - 推導公式：
    ```python
    payload = f"v1|initial|{str(tenant_id).lower()}|{str(source_parse_job_id).lower()}|{model_spec_hash}"
    request_key = uuid.uuid5(VECTOR_INITIAL_REQUEST_NAMESPACE, payload)
    ```
- **固定測試向量（供實作與跨語言回歸核對）**：
  - 輸入：`tenant_id = 11111111-1111-1111-1111-111111111111`、`source_parse_job_id = 22222222-2222-2222-2222-222222222222`、`model_spec_hash = 8907de79dd1c0c60e7593f3cd6b628f43cd4318ffe535136f89a81d34096725d`（`0023` 已登錄之 `hybrid_v1` BGE-M3）
  - 輸出：`b77a5946-610a-577b-beff-e1a74fb9bdc0`
- **安全性說明**：
  - `request_key` 僅作同租戶內之冪等識別鍵，不承載任何機密或授權憑證；所有授權與資料一致性均由 DB 端 `accept_initial` 的鎖與外鍵／唯一約束權威保障。
  - 輸入皆為系統產生的 UUID 與可信 64-hex 模型雜湊，非外部攻擊者可控之任意輸入，UUIDv5 122-bit 雜湊空間足以保證零實際碰撞，且使用 Python 標準函式庫無額外依賴。
  - 若有外部管理程式或測試先以隨機 `request_key` 建立同一 `(tenant, source_job, model_hash)`，`list_initial_candidates` 已直接排除該 `source_parse_job_id`；即使落在極窄競態窗口收到 `22023`，Registrar 亦會寫入單筆冷卻與告警，不假設下輪必然消失。

---

## 4. 失敗、重試與退避設計

### 4.1 交易切分與每筆顯式逾時原則

- **掃描與登錄分離**：`list_initial_candidates` 於獨立唯讀交易執行並立即釋放連線；取得候選清單後，**每一筆候選各自以獨立短交易（`with engine.begin() as db:`）呼叫 `vector_index.accept_initial`**。
- **每筆短交易顯式逾時**：因既有 `accept_initial`／`accept_internal` 無內建逾時設定，每筆短交易開頭必須先執行：
  ```sql
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  ```
  再呼叫 `SELECT grant_id, job_id, outcome, job_status FROM vector_index.accept_initial(:t, :source_job, :model_hash, :request_key)`。
- **單筆隔離與可中斷性**：單一候選失敗（例如 TOCTOU 撤權或單筆鎖逾時）僅回滾該筆短交易，不影響同批其餘合法候選；**每處理完一筆（進入下一筆交易前）必須檢查 `stop_event.is_set()`**，收到停止訊號即中斷本批剩餘項目並優雅結束。

### 4.2 錯誤分類矩陣（禁止把權限／組態錯誤當成暫時性錯誤無限空轉）

沿用 `vector_index_worker.py`（L41–74）的 SQLSTATE 萃取與分類規則（沿因果鏈最多 8 層取 `sqlstate`／`pgcode`，**不依賴解析中文例外訊息文字**）：

- **暫時性 DB 錯誤嚴格定義（對齊 `vector_index_worker.py:71-74`）**：
  僅當 `isinstance(exc, (OperationalError, InterfaceError))` **且** `(sqlstate is None or sqlstate[:2] in {"08", "53"} or sqlstate in _TRANSIENT_SQLSTATES)` 才歸類為暫時性連線／DB 錯誤，其中 `_TRANSIENT_SQLSTATES = frozenset({"40001", "40P01", "55P03", "57014", "57P01", "57P02", "57P03"})`（在單筆登錄階段，即使驅動將 `55P03`/`40001`/`40P01`/`57014` 封裝為 `DBAPIError`，仍依該 4 個 SQLSTATE 歸類為單筆鎖／查詢暫時性錯誤）。帶有永久性 SQLSTATE（如 `28xxx`、`3D000`、`3F000`、`42501`、`42883`、`42P01`）的 `OperationalError`／`InterfaceError` **嚴禁**誤判為暫時性錯誤。
- **致命組態／結構／權限 SQLSTATE 清單（啟動與掃描階段 Fail-Closed 退出）**：
  `42501`（權限／角色閉包／模型停用／非 `hybrid_v1`）、`22023`（非法參數或游標配對無效）、`28xxx`（身分驗證失敗）、`3D000`（資料庫不存在）、`3F000`（Schema 不存在）、`42883`（函式不存在或簽名不符）、`42P01`（資料表不存在）。

| 階段 | 結果 / SQLSTATE / 例外類別 | 語意判斷 | 處理動作 |
|---|---|---|---|
| **啟動探活** (`verify_ready`) | 設定不合法、`UnsafeWorkerConfiguration`、`42501`、`22023`、`28xxx`、`3D000`、`3F000`、`42883`、`42P01`，**或任何暫時性 DB 錯誤** | 連線不脫敏、角色權限閉包不符、模型無效／停用／非 `hybrid_v1`、資料庫物件缺漏，或啟動時 DB 不可達 | **Fail-Closed 立即拋出例外並以非零碼終止行程**（`verify_ready()` 不吞錯、不內建無限重試；常駐容器交由外部監管如 Compose／systemd 退避重啟），寫入去識別化 `CRITICAL` 日誌 |
| **輪詢掃描** (`list_initial_candidates`) | `42501`、`22023`、`28xxx`、`3D000`、`3F000`、`42883`、`42P01` | 執行期角色權限遭變更、模型已停用（`retired`）／非 `hybrid_v1`、憑證失效或 Schema／函式異常 | **Fail-Closed 中止輪詢並以非零碼退出**（交由監管告警與人工處置，避免無限空打） |
| **輪詢掃描** (`list_initial_candidates`) | 暫時性 DB 錯誤：`OperationalError`／`InterfaceError` 且 `(sqlstate is None 或屬 08xxx/53xxx/_TRANSIENT_SQLSTATES)` | 網路閃斷、DB 重啟、連線池飽和或維護窗口獨占鎖 | 進入**輪詢層指數退避**（見 §4.3），釋放損壞連線並於下輪重頭重試 |
| **單筆登錄** (`accept_initial`) | `outcome == 'accepted'` | 新建立 grant、pending job 與 admission 收據 | 記錄結構化 `INFO`（`tenant_id`、`source_parse_job_id`、`job_id`、`outcome=accepted`），移除該筆冷卻紀錄、**歸零批內連續 `55P03` 計數** |
| **單筆登錄** (`accept_initial`) | `outcome == 'replay'` | 同決定性 `request_key` 冪等重播（多實例並行或 commit-after-timeout 收斂） | 視為成功，記錄 `INFO`（`outcome=replay`），移除該筆冷卻紀錄、**歸零批內連續 `55P03` 計數** |
| **單筆登錄** (`accept_initial`) | `42501`（本輪 `list_initial_candidates` 剛成功） | TOCTOU 撤權／epoch 變更／來源失效（或輪中剛停用模型，將於下輪掃描被捕獲） | 記錄去識別化 `WARNING`，跳過該筆，並**寫入單筆記憶體內冷卻表**（防跨輪因未預期條件落差重複出現同一筆 `42501` 造成緊迴圈）；**批內連續 `55P03` 計數維持不歸零** |
| **單筆登錄** (`accept_initial`) | `22023` | 競態下已被不同 `request_key` 搶先登錄，或歷史衝突列 | 記錄去識別化 `WARNING`，跳過該筆，並**寫入單筆記憶體內冷卻表**（不可假設下輪必排除）；**批內連續 `55P03` 計數維持不歸零** |
| **單筆登錄** (`accept_initial`) | `55000` | 遇 `0017` 缺 `admission` 收據之歷史異常列 | 記錄去識別化 `ERROR`（需維運人工核查），跳過該筆，並**寫入單筆記憶體內冷卻表**（不可假設下輪必排除）；**批內連續 `55P03` 計數維持不歸零** |
| **單筆登錄** (`accept_initial`) | 單筆鎖／查詢暫時性錯誤：`55P03`、`40001`、`40P01`、`57014` | 單筆文件正被上傳／撤權交易鎖定或鎖逾時 | 記錄去識別化 `WARNING`，寫入**單筆記憶體內冷卻表**；若為 `55P03` 則遞增批內連續 `55P03` 計數，**連續達 3 筆 `55P03` 立即提早結束本輪並進入輪詢層指數退避**；若為 `40001`／`40P01`／`57014` 則**維持批內連續 `55P03` 計數不歸零**；未達 3 筆時繼續處理同批其餘候選，冷卻期過後以同 `request_key` 自動補登 |
| **單筆登錄** (`accept_initial`) | 連線級暫時性錯誤：`OperationalError`／`InterfaceError` 且 `(sqlstate is None 或屬 08xxx/53xxx/57P01/57P02/57P03)`（含 **commit-after-timeout**） | DB 斷線或提交回應遺失 | 記錄去識別化 `WARNING`，中斷本輪剩餘項目並進入**輪詢層指數退避**；下輪重頭以**相同決定性 `request_key`** 重掃，若前次已提交則自然收斂（已排除或回 `replay`） |
| **單筆登錄** (`accept_initial`) | 致命結構／憑證錯誤：`28xxx`、`3D000`、`3F000`、`42883`、`42P01` | 憑證失效或資料庫物件損毀 | **Fail-Closed 中止輪詢並以非零碼退出**，記錄去識別化 `CRITICAL` |
| **任意階段** | 其他未預期例外 | 程式錯誤或未知 DB 例外 | 記錄去識別化 `ERROR`（僅 `type(exc).__name__` 與 `sqlstate`），計入連續錯誤並進入輪詢層指數退避，避免緊迴圈 |

### 4.3 退避、冷卻、Keyset 單調翻頁與排空背壓參數

- **`run_once()` 與 `run_forever()` 統一職責分工**：
  - **`run_once(stop_event)`**：負責**單輪有界排空與單調 Keyset 翻頁**（自游標 `(NULL, NULL)` 起最多連續執行 `1..max_drain_batches` 批，含每筆 `SET LOCAL` 逾時、每筆間檢查 `stop_event`、單筆冷卻與連續 3 筆 `55P03` 提早結束），並回傳彙總整個輪次統計的 `RegistrationBatchReport`（內含 `batches_executed`、`early_backoff_triggered` 等欄位）。
  - **`run_forever(stop_event)`**：負責**外層常駐輪詢、休眠／指數退避與訊號處理**——反覆呼叫 `run_once(stop_event)`，依回傳結果（如 `early_backoff_triggered`）或拋出的暫時性例外管理 `consecutive_errors` 與退避休眠，並處理 `SIGINT`／`SIGTERM` 優雅停止。
- **正常輪詢間隔**：`poll_interval_seconds` 預設 `2.0s`（允許範圍 `0.5..300.0`），每次休眠附加 ±15% 隨機抖動（jitter），以錯開多實例查詢尖峰。
- **輪詢層指數退避（DB／系統暫時性異常或批內連續 3 筆 `55P03`）**：
  - 計算公式：`delay = min(max_backoff_seconds, base_backoff * (2 ** (consecutive_errors - 1))) * uniform(0.8, 1.2)`
  - 預設：`base_backoff = 1.0s`、`max_backoff_seconds = 30.0s`（允許上限 `300.0s`）。
  - 任一輪掃描成功且未觸發提早退避（含未遇連線級錯誤與未達連續 3 筆 `55P03`）即重置 `consecutive_errors = 0`。
- **批內連續 `55P03` 計數歸零規則**：
  - 僅於單筆 `accept_initial` 成功回傳 **`accepted` 或 `replay`** 時歸零批內連續 `55P03` 計數。
  - 遇非 `55P03` 單筆異常（`42501`、`22023`、`55000`、`40001`、`40P01`、`57014`）或命中冷卻表跳過時，**計數維持不歸零**（亦不遞增），避免系統性鎖爭用期間夾雜少數非 `55P03` 項目而使連續 3 筆 `55P03` 提早退避失效。
- **單筆記憶體內冷卻表（In-Memory Per-Job Cooldown）**：
  - 鍵：`(tenant_id, source_parse_job_id)`；值：`(fail_count, next_eligible_monotonic)`。
  - 納入冷卻之情境：單筆 `55P03`、`40001`、`40P01`、`57014`，以及 `22023`、`55000` 與單筆 `42501`（防歷史異常或未預期落差跨輪緊迴圈重打）。
  - 冷卻時間：`min(60.0, 2.0 * (2 ** (fail_count - 1)))` 秒。
  - 容量上限：`10,000` 筆（超過時優先淘汰已過期項目，再淘汰最早條目），避免長跑記憶體無界成長。
  - 冷卻中項目於本輪跳過，不阻塞同批其餘候選；不持久化至 DB，重啟即清空。
- **單輪 Keyset 單調翻頁與 Bounded Drain（防錯峰冷卻 HoLB 且防空轉）**：
  - 同一輪 `run_once()` 起始游標固定為 `(None, None)`，最多連續掃描 `max_drain_batches = 10` 批；達上限後強制結束本輪並由外層休眠一次 `poll_interval_seconds`。
  - **單調推進條件**：本批處理結束後，只要同時滿足以下全部 6 項條件：
    1. `candidates_fetched == batch_size`（滿批，後方可能仍有待處理候選）
    2. `batches_executed < max_drain_batches`（未達單輪批次上限）
    3. 本批無系統／連線級錯誤
    4. 未達批內連續 3 筆 `55P03` 提早退避
    5. 未收到 `stop_event`
    6. 且 **`(accepted + replayed > 0) OR (cooldown_skipped > 0)`**
    → **一律單調推進 Keyset 游標至本批最後一筆 `(parse_created_at, source_parse_job_id)`**（絕不於同一輪內重頭掃描），立即查詢下一頁並計入 `batches_executed`。此設計保證即使前段 `batch_size` 筆壞列冷卻到期時間錯峰（例如 49 筆冷卻中＋1 筆到期再敗），本輪仍能向後單調翻頁處理後方其他租戶合法候選，徹底消除錯峰 HoLB。
  - **提早結束本輪條件**：若本批出現 **`accepted + replayed == 0 AND cooldown_skipped == 0`**（整批皆為本輪新失敗／異常跳過，既無實質進展亦無任何冷卻跳過）→ **立即結束本輪進入休眠**，防止面對大量新異常時無意義翻頁與空轉。
  - **跨輪重置游標**：每一輪 `run_once()` 結束並經外層休眠後，**下一輪 `run_once()` 一律重新自游標 `(NULL, NULL)` 開始掃描**，確保前段冷卻到期或鎖釋放後立即補登。
- **優雅終止（Graceful Shutdown）**：
  - 監聽 `SIGINT`／`SIGTERM`，以可中斷等待（`threading.Event.wait`）取代阻塞 `time.sleep`。
  - **每筆候選之間檢查 `stop_event.is_set()`**，收到停止訊號後完成當前單筆短交易即跳出批次迴圈、乾淨退出並釋放 Engine 連線池。

---

## 5. 並行安全（Concurrency Safety）

### 5.1 多實例並行（雙 Registrar 同時執行）

系統刻意**不引入 Redis 或外部檔案分散式鎖**，完全以 PostgreSQL 既有交易序列化與決定性 `request_key` 保證並行安全：

1. **序列化點**：`vector_index.accept_internal`（`0021` L255–259）在交易內依序對目標 `public.document_index_jobs` 列取得 `FOR UPDATE`，再對 `hashtextextended('vector-admission:' || t || ':' || request_key, 0)` 取得交易級 `pg_advisory_xact_lock`。
2. **雙實例同時掃到同一候選時的執行軌跡**：
   - Registrar A 與 Registrar B 自 `list_initial_candidates` 同時取得同一 `(t, source_job)`，並推導出**完全相同**的 `request_key`。
   - Registrar A 先取得 `document_index_jobs FOR UPDATE` 與 `advisory lock`，驗證 5 維 epoch 後插入 `grants`、`jobs`、`admission` 並 `COMMIT` → 回傳 `('accepted', 'pending')`。
   - Registrar B 隨即取得鎖，於 `READ COMMITTED` 下讀到 A 已提交的 `vector_index.grants` 與 `vector_index.admission` → 命中 `existing` 分支，驗證 `(kind, source_parse_job_id, model_spec_hash)` 一致 → 回傳 `('replay', job_status)`。
   - **結果不變條件**：資料庫中恰好僅有一筆 `grant`、一筆 `job`、一筆 `admission`，且兩個實例皆正常收斂、不報錯。
3. **高爭用逾時情況**：因每筆短交易開頭均顯式執行 `SET LOCAL lock_timeout = '2000ms'`，若其中一方等待鎖超過 `2000ms` 即於 2 秒內收到 `55P03`，歸類為單筆暫時性錯誤並寫入單筆冷卻表，同批其餘未受鎖候選不受阻塞；若批內連續 3 筆 `55P03` 則提早結束本輪進入輪詢退避。下一輪掃描時已成功之筆不再回傳，未成功之筆於釋鎖與冷卻到期後自動補登收斂。

### 5.2 全域鎖序相容性與無死鎖證明

| 操作 | 取得鎖清單與順序 | 與既有系統相容性 |
|---|---|---|
| `vector_index.list_initial_candidates` | 僅 `pg_advisory_xact_lock_shared(1201201)`；**零表列鎖** | 獨立唯讀交易，絕不與任何表列鎖形成循環等待 |
| `vector_index.accept_initial` | 既有 `0018`/`0021` 共同鎖序：`1201201 (shared)` → `users (SHARE)` → `tenants (SHARE)` → `memberships (SHARE)` → `documents (SHARE)` → `document_user_acl (SHARE)` → `document_versions (SHARE)` → `document_storage_keys (SHARE)` → `upload_recovery.attempts (SHARE)` → `document_index_jobs (UPDATE)` → `vector-admission advisory lock` → `vector_index.jobs (SHARE)`（由呼叫端於交易開頭加掛 `SET LOCAL lock_timeout='2000ms'`、`statement_timeout='5000ms'`） | 與上傳（`upload_recovery.*`）、解析（`index_worker.*`）、向量領用（`vector_index.claim` 等）、發布（`document_publication.*`）鎖序完全單調一致，零反向鎖序 |

### 5.3 Commit-After-Timeout 安全

- 若 `accept_initial` 已於 PostgreSQL 端 `COMMIT`，但網路斷線導致用戶端收到逾時／斷線例外，Registrar 不假定成功亦不假定失敗；於退避後重頭重掃並使用**同一決定性 `request_key`**。
- 若前次已提交，DB 端要嘛已於 `list_initial_candidates` 排除該筆，要嘛於 `accept_initial` 回傳 `replay`；若前次已回滾，則此次正常建立並回傳 `accepted`。最終維持單一業務效果。

---

## 6. 威脅模型（Threat Model）

| 編號 | 威脅情境 | 影響 | 防禦控制與驗證方式 |
|---|---|---|---|
| **T1** | 跨租戶候選混配或跨租戶中繼資料外洩 | 租戶 A 觸發或窺探租戶 B 文件與向量工作 | `list_initial_candidates` 全部 JOIN／EXISTS 以複合 `tenant_id` 鍵綁定；僅回傳 `(tenant_id, source_parse_job_id, parse_created_at)`；支援可選 `p_tenant_id` 過濾（空字串 Fail-Closed）；`accept_initial` 鎖下重驗同租戶完整關聯；跨租戶整合測試 P6 覆蓋 |
| **T2** | 權限擴散或破壞 Worker 隔離邊界 | `agent_runtime` 取得 `vector_index.*`／`document_index_jobs`／`document_chunks`／`document_upload_retired_keys` 讀權，或 `agent_vector_worker` 取得登錄權，或透過間接角色／`admin_option`／預定義角色／`document_versions` 新增欄位繞過檢查 | 維持 `agent_runtime` 對所有受保護表／檢視表（含 `public.document_upload_retired_keys`）／序列零權限、`public.document_versions` 採 `pg_attribute` 動態正面白名單補集檢查、`index_worker`/`index_auth_grant`/`index_auth_epoch` 禁 `USAGE,CREATE`、不修改 `agent_vector_worker` 與 `index_worker`；`list_initial_candidates` 展開完整遞移角色閉包（10 核心角色＋5 預定義角色＋`admin_option`＋`session_replication_role`＋`c.oid` 全量物件檢查）；`0024` Postflight `aclexplode` 白名單與 P2 角色閉包矩陣測試驗證 |
| **T3** | 未登錄、已停用或錯誤 `model_spec_hash`（含 active `dense_v1`）注入，或惡意 manifest 檔（symlink／NTFS reparse point／大檔／NaN／bool 冒充 int） | 產生無法發布的 `dense_v1` 工作、對停用模型建立無效工作或讀取任意本機檔案／引發解析異常 | 僅由部署設定／本機唯讀 manifest 提供，不接受外部 API 參數；manifest 以 POSIX `O_NOFOLLOW`/`O_CLOEXEC` 或 Windows `lstat`＋`FILE_ATTRIBUTE_REPARSE_POINT`＋`(st_dev, st_ino)` 核對＋失敗必 `os.close(fd)`、`<=64KiB`、拒 `NaN`/`Infinity`、`type(val) is int` 讀取並**硬性強制 `profile_version == 'hybrid_v1'`（不可停用）**；DB 端 `list_initial_candidates` 硬性強制 `mr.profile_version = 'hybrid_v1' AND mr.state = 'active'`，否則 `42501` Fail-Closed；U2／U5／P4 驗證 |
| **T4** | 撤權後登錄（TOCTOU）、撤權列或錯峰冷卻／鎖定列造成隊頭阻塞（DoS） | 已撤銷權限之文件仍被建立向量工作，或永久卡住 `LIMIT` 前段阻斷其他租戶 | `list_initial_candidates` 預濾五維存活性與五維 `auth_epoch` 消除撤權列隊頭阻塞；同一輪 `run_once()` 滿足 `(accepted + replayed > 0 OR cooldown_skipped > 0)` 即以 Keyset 游標單調推進翻頁繞過冷卻列（含 49 冷卻＋1 到期再敗錯峰情境），僅整批新失敗才提早結束，下輪重置 `(NULL, NULL)`；TOCTOU 窗口由 `accept_initial` 鎖下重驗五維 epoch 拋 `42501` 攔截；`42501`/`22023`/`55000`/`55P03` 均受單筆冷卻保護；U4／P5／P7／P8 驗證 |
| **T5** | 解析未完成、解析失敗或無入隊授權快照（`0014` 前孤兒列）誤登錄 | 無效或未授權資料進入向量計算管線 | `list_initial_candidates` 強制 `status = 'completed' AND completion_hash IS NOT NULL` 並 `INNER JOIN index_auth_grant.accepted`；`accept_initial` 二次鎖下驗證；P3 實測無 grant 孤兒列必排除 |
| **T6** | 模型規格切換觸發未規劃的全庫自動重登風暴 | 舊版文件被大量重算、耗盡資源或繞過 `accept_rebuild` 的 Owner Session 驗權 | `list_initial_candidates` 排除所有已存在**任一** `vector_index.grants` 之 `source_parse_job_id`；Registrar 永不呼叫 `accept_rebuild`；P4 驗證 |
| **T7** | SQL Injection、日誌／traceback 外洩連線密碼、SQLAlchemy `AUTOCOMMIT` 繞過 `SET LOCAL` 或誤載入 API 共用設定 | 憑證或文件資訊外洩至應用程式日誌，或 `SET LOCAL` 逾時失效，或誤用超級使用者 `DATABASE_URL` | 全靜態參數化查詢與固定 `search_path = pg_catalog, pg_temp`；嚴禁匯入 `src.settings`／`src.db`、不讀 `.env`；`RegistrarConfig` URL `field(repr=False)`、無效 URL 例外不內嵌原值、`create_engine` 失敗 `from None` 截斷、CLI `main()` 最外層捕非 `SystemExit` 例外禁印含密碼 traceback、日誌嚴禁輸出 `str(exc)`；SQLAlchemy 2.x 實測有效之 `_assert_safe_engine`（`base_engine.pool.echo`、`_on_connect_isolation_level`、5 Logger 禁 DEBUG）＋`verify_ready()` 連線端驗 `autocommit=False`、`in_transaction()` 與 `SET LOCAL lock_timeout='2000ms'` 實測回 `'2s'`；U2／U5／P2 驗證 |
| **T8** | 無界查詢、無逾時鎖等待、generic plan 退化或緊迴圈重試導致 DB 過載 DoS | 拖垮線上 API 資料庫連線池與鎖資源 | `p_limit` 強制 `1..200`；Engine 連線層＋每筆短交易開頭雙重強制 `lock_timeout=2000ms`、`statement_timeout=5000ms`；連線池上限 `pool_size=2, max_overflow=2`；批內連續 3 筆 `55P03` 提早退避（非 `55P03` 單筆異常不歸零計數）；單輪 Keyset 單調翻頁受 `max_drain_batches` 約束且整批新失敗立即停輪；強制 2×2 無 `OR` 靜態分支命中雙局部索引；U4／P8 驗證 2 秒內觸發 `55P03` |
| **T9** | 位於 `agent_runtime` TCB 內的行程越界呼叫發布或重建函式 | 若 Registrar 行程本身遭入侵，DB 層 `agent_runtime` 角色仍具發布／重建／上傳等函式執行權 | **誠實風險定位**：Registrar 位於多租戶 `agent_runtime` TCB 內，「僅呼叫 `list_initial_candidates` 與 `accept_initial`、不呼叫 `accept_rebuild`、不更動發布狀態」為**應用層節制**；以四項**補償控制**降低入侵面與爆炸半徑：(1) 獨立非 root 背景行程、零 HTTP 與零連接埠；(2) 不接受任何外部輸入參數；(3) 零外部系統憑證（無 MinIO／Qdrant／Ollama／JWT）；(4) 專屬 `LOGIN` 角色 `agent_vector_registrar` 供 `admission.issuer_name` 與 DB 稽核獨立追蹤。若未來需 DB 層硬切離 `agent_runtime`，另列獨立安全強化工作包 |

---

## 7. 部署與啟動接線規劃（M2-05-3）

### 7.1 模組與 CLI 介面

- 模組路徑：`apps/api/src/vector_job_registrar.py`（規劃中，嚴禁匯入 `src.settings` 與 `src.db`）
- 公開介面：
  - `derive_initial_request_key(tenant_id: UUID, source_parse_job_id: UUID, model_spec_hash: str) -> UUID`
  - `RegistrarConfig`（凍結 dataclass；`database_url: str = field(repr=False)`；驗證參數邊界、無效 URL 例外不內嵌原值、硬性強制 `hybrid_v1` 與 `model_spec_hash`、明確區隔 `TENANT_ID` 空字串 Fail-Closed 與模型／選填數值空字串視為未提供而純空白拒絕）
  - `load_registrar_config_from_env(environ: Mapping[str, str] | None = None) -> RegistrarConfig`（僅讀取 `os.environ`，不讀 `.env`）
  - `build_registrar_engine(config: RegistrarConfig) -> Engine`（強制 `echo=False`、`echo_pool=False`、`hide_parameters=True`、`isolation_level="READ COMMITTED"`、`pool_size=2`、`max_overflow=2`、`pool_pre_ping=True`、`connect_args={"connect_timeout": 5, "options": "-c lock_timeout=2000ms -c statement_timeout=5000ms"}`；失敗時 `from None` 截斷例外）
  - `RegistrationBatchReport`（凍結 dataclass，統計單輪 `run_once()` 累計結果：`batches_executed`、`candidates_fetched`、`accepted`、`replayed`、`skipped_revoked`、`skipped_conflict`、`skipped_invalid_state`、`transient_errors`、`cooldown_skipped`、`early_backoff_triggered`）
  - `VectorJobRegistrar(db_engine: Engine, config: RegistrarConfig)`：
    - `verify_ready() -> None`（啟動探活：先強制 `_assert_safe_engine`，再於 `with engine.begin() as db:` 內驗證 `SHOW transaction_isolation = 'read committed'`、底層 DBAPI `not getattr(db.connection.driver_connection, "autocommit", False)` 且 `db.in_transaction()` 為真、實測 `SET LOCAL lock_timeout = '2000ms'` 後 `SHOW lock_timeout` 回傳 `'2s'`，並試呼 `list_initial_candidates`；**遇永久性或暫時性錯誤皆 Fail-Closed 拋出例外**）
    - `run_once(stop_event: threading.Event | None = None) -> RegistrationBatchReport`（負責**單輪有界排空與單調 Keyset 翻頁**，最多 `max_drain_batches` 批，含每筆顯式 `SET LOCAL` 逾時、每筆間檢查 `stop_event`、單筆冷卻與連續 3 筆 `55P03` 提早結束，回傳含 `batches_executed` 之輪次報告，供整合測試、全鏈測試、`--once` 排程與 `run_forever()` 呼叫）
    - `run_forever(stop_event: threading.Event | None = None) -> None`（負責**外層常駐輪詢、休眠／輪詢層指數退避與訊號優雅停止**，反覆呼叫 `run_once(stop_event)`）
- CLI 執行入口：`python -m src.vector_job_registrar [--once]`
  - 啟動時依序載入設定、建構安全 Engine、執行 `verify_ready()`，通過後依 `--once` 呼叫 `run_once()` 或常駐呼叫 `run_forever()`。
  - **`main()` 最外層例外防護**：必須捕捉所有非 `SystemExit` 例外（對 `KeyboardInterrupt` 乾淨結束），僅記錄去識別化 `CRITICAL` 日誌（`type(exc).__name__`、`sqlstate`、階段名稱）後以非零結束碼退出，**嚴禁輸出含連線密碼或 SQL 參數之 traceback**。

### 7.2 環境變數設定契約

| 環境變數 | 必填 | 預設值 | 空字串 `""` / 純空白語意與檢核 |
|---|---|---|---|
| `VECTOR_REGISTRAR_DATABASE_URL` | 是 | 無 | 專用受限 `agent_runtime` LOGIN（`agent_vector_registrar`）連線字串；嚴禁使用超級使用者，不自動回退 `DATABASE_URL`，不讀 `.env`；未設定、空字串或純空白皆 Fail-Closed 拒絕，且**無效 URL 例外訊息絕不得內嵌原始 URL**；非本機連線建議強制 `sslmode=verify-full` |
| `VECTOR_REGISTRAR_MODEL_SPEC_HASH` | 二擇一 | 無 | 64 位小寫 hex，須已於 `vector_index.model_registry` 登錄且硬性強制 `profile_version = 'hybrid_v1' AND state = 'active'`；**空字串 `""` 視為未提供**，**純空白非空字串拒絕** |
| `VECTOR_REGISTRAR_MODEL_MANIFEST_PATH` | 二擇一 | 無 | 指向唯讀本機模型 manifest JSON（安全讀取：POSIX `O_NOFOLLOW`/`O_CLOEXEC` 或 Windows `lstat`＋`FILE_ATTRIBUTE_REPARSE_POINT`＋`(st_dev, st_ino)` 核對＋失敗必 `os.close(fd)`、`<=64KiB`、拒 `NaN`/`Infinity`、`type(val) is int`），由 `ModelSpec.spec_hash` 計算並**硬性強制 `profile_version == "hybrid_v1"`（不可停用）**；若與 `HASH` 同時設定須相符；**空字串 `""` 視為未提供**，**純空白非空字串拒絕** |
| `VECTOR_REGISTRAR_TENANT_ID` | 否 | 未設定（`None`，全部有效租戶） | 可選 UUID，限定單租戶掃描範圍；**設定為空字串 `""` 或純空白時一律 Fail-Closed 拒絕啟動**（僅鍵完全不存在時代表全庫有效租戶） |
| `VECTOR_REGISTRAR_POLL_INTERVAL_SECONDS` | 否 | `2.0` | 範圍 `0.5..300.0`；**空字串 `""` 視為未提供（採預設值）**，**純空白非空字串拒絕** |
| `VECTOR_REGISTRAR_BATCH_SIZE` | 否 | `50` | 範圍 `1..200`；**空字串 `""` 視為未提供（採預設值）**，**純空白非空字串拒絕** |
| `VECTOR_REGISTRAR_MAX_BACKOFF_SECONDS` | 否 | `30.0` | 範圍 `1.0..300.0`；**空字串 `""` 視為未提供（採預設值）**，**純空白非空字串拒絕** |

### 7.3 獨立 Compose Override、`.env.example` 與正式資料庫建角策略

- **獨立 Compose Override（不動主 [docker-compose.yml](../../docker-compose.yml)，新增 `docker-compose.workers.yml`）**：
  - **為何不動主 `docker-compose.yml`**：實測確認 Docker Compose 變數插值早於 `profiles` 過濾；M1 CI（`.github/workflows/m1-build.yml`）會直接以 `.env.example` 執行預設 `docker compose config --quiet` 與 `docker compose pull minio`。將 `vector-registrar` 獨立於 `docker-compose.workers.yml` 可**完全不影響預設 `docker compose` 與 M1 CI**，同時在啟用 Workers override 時保留 Compose 層 `${VECTOR_REGISTRAR_DATABASE_URL:?...}` Fail-Closed 檢查。
  - `docker-compose.workers.yml` 服務安全基線（`services.vector-registrar`）：
    - `profiles: ["workers"]`
    - `build: { context: ./apps/api }`
    - `command: ["python", "-m", "src.vector_job_registrar"]`
    - **零 `ports`**（不暴露任何對外或本機連接埠）。
    - **非 root 執行**：明確設定 `user: "65532:65532"`（對應容器非特權 UID/GID）與 `stop_grace_period: 15s`。
    - **最小環境變數注入**（僅注入 `VECTOR_REGISTRAR_*` 與 `PYTHONDONTWRITEBYTECODE: "1"`，避免非 root 嘗試寫入 `/app/__pycache__`；嚴禁注入 `DATABASE_URL`、`AGENT_DB_*`、`JWT_SIGNING_KEY`、`MINIO_*`、`REDIS_URL`、`QDRANT_*`、`OLLAMA_*`）：
      - `PYTHONDONTWRITEBYTECODE: "1"`
      - 必填連線字串使用 `${VECTOR_REGISTRAR_DATABASE_URL:?請設定專用受限 agent_runtime 連線字串}`（Compose 層即 Fail-Closed）。
      - 模型與輪詢參數：`VECTOR_REGISTRAR_MODEL_SPEC_HASH: ${VECTOR_REGISTRAR_MODEL_SPEC_HASH:-}`、`VECTOR_REGISTRAR_MODEL_MANIFEST_PATH: ${VECTOR_REGISTRAR_MODEL_MANIFEST_PATH:-}`（若採 manifest 並另行掛載唯讀檔）、`VECTOR_REGISTRAR_POLL_INTERVAL_SECONDS: ${VECTOR_REGISTRAR_POLL_INTERVAL_SECONDS:-}`、`VECTOR_REGISTRAR_BATCH_SIZE: ${VECTOR_REGISTRAR_BATCH_SIZE:-}`、`VECTOR_REGISTRAR_MAX_BACKOFF_SECONDS: ${VECTOR_REGISTRAR_MAX_BACKOFF_SECONDS:-}`（展開之空字串 `""` 依 §7.2 視為未提供）。
      - `VECTOR_REGISTRAR_TENANT_ID` **預設不注入**（避免空字串觸發 Fail-Closed；單租戶部署時由部署端明確指定環境變數）。
    - `depends_on`: `agent-migrate` (`condition: service_completed_successfully`)、`agent-db` (`condition: service_healthy`)；僅掛載 `networks: [internal]`。
  - 啟用指令範例：`docker compose -f docker-compose.yml -f docker-compose.workers.yml --profile workers up -d vector-registrar`。
- **`.env.example` 規範**：
  - 僅預留空鍵（`VECTOR_REGISTRAR_DATABASE_URL=`、`VECTOR_REGISTRAR_MODEL_SPEC_HASH=`、`VECTOR_REGISTRAR_MODEL_MANIFEST_PATH=`、`VECTOR_REGISTRAR_POLL_INTERVAL_SECONDS=`、`VECTOR_REGISTRAR_BATCH_SIZE=`、`VECTOR_REGISTRAR_MAX_BACKOFF_SECONDS=`），不填寫預設密碼或可誤用憑證；亦不預設填入 `VECTOR_REGISTRAR_TENANT_ID=` 空值以免誤觸 Fail-Closed。
- **正式環境專用資料庫角色建立方式**：
  ```sql
  CREATE ROLE agent_vector_registrar
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD '<由外部機密管理系統注入的高強度密碼>';
  GRANT agent_runtime TO agent_vector_registrar
    WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
  ```
  - 明確禁止使用籠統的 `IN ROLE` 省略 `SET FALSE, ADMIN FALSE`；完整正式主機隔離與三帳號驗證維持列於[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)。

---

## 8. 測試矩陣（Test Matrix）

所有測試均要求實際執行、**0 skipped**（隔離測試須於真實 PostgreSQL／Qdrant／BGE-M3 環境完整執行並綁定最終程式快照）。

| 類別 | 案例編號 | 測試情境 | 預期結果 | 對應工作包 |
|---|---|---|---|---|
| **單元** | U1 | `derive_initial_request_key` 決定性與測試向量 | 同輸入輸出與固定向量 `b77a5946-...` 完全一致；任一欄位（租戶／工作／模型雜湊）變更則輸出不同；非 64-hex 小寫拒絕 | M2-05-1 |
| **單元** | U2 | 安全 Engine（SQLAlchemy 2.x 實測）、逾時建置與設定邊界檢核 | 以真實 `create_engine(..., echo=True)`、**`create_engine(..., echo_pool=True)`、`create_engine(..., echo_pool="debug")`**、`hide_parameters=False`、**`create_engine(..., isolation_level="AUTOCOMMIT")`**、`execution_options(isolation_level="AUTOCOMMIT")`、未顯式設 `"READ COMMITTED"`（或設為其他隔離等級）、`sqlalchemy.engine`/`sqlalchemy.engine.Engine`/`sqlalchemy.pool`/`base_engine.logger`/`base_engine.pool.logger` DEBUG 驗證 `_assert_safe_engine` 均 Fail-Closed 拒絕；非法 `model_spec_hash`、`batch_size` 越界、非 `hybrid_v1` manifest 或兩設定不一致均拒絕；`build_registrar_engine` 強制 `pool_size=2`、`max_overflow=2`、`pool_pre_ping=True`、`READ COMMITTED` 與 `connect_args` 逾時；無效 URL 例外訊息不內嵌原始 URL、`create_engine` 失敗以 `from None` 截斷不洩漏密碼；`RegistrarConfig` `repr()` 隱藏 URL | M2-05-1 |
| **單元** | U3 | 錯誤分類、退避與冷卻表 | 對齊 `vector_index_worker.py:71-74` 判定暫時性 DB 錯誤（帶 `28xxx`/`3D000`/`3F000`/`42883`/`42P01`/`42501` 的 `OperationalError` 必 Fail-Closed 退出）；`verify_ready()` 遇永久性或暫時性錯誤皆 Fail-Closed 拋例外非零退出；`accepted`/`replay` 歸零退避與批內連續 `55P03` 計數；單筆 `42501`/`22023`/`55000`/`55P03`/`40001`/`40P01`/`57014` 均納入單筆冷卻與去識別化告警；**遇非 `55P03` 單筆異常或冷卻跳過時批內連續 `55P03` 計數維持不歸零**，連續達 3 筆 `55P03` 提早結束本輪進輪詢退避；日誌嚴禁輸出 `str(exc)` 與機密 | M2-05-2 |
| **單元** | U4 | 優雅停止、單輪 Keyset 單調翻頁與錯峰冷卻防 HoLB | 收到 `stop_event` 時不卡住休眠且每筆間即時中止；同一輪 `run_once()` 滿足滿批、`batches_executed < max_drain_batches`、無系統錯誤、未達連續 3 筆 `55P03`、未停且 `(accepted + replayed > 0 OR cooldown_skipped > 0)` 時一律單調推進 Keyset 游標（絕不於輪內重頭掃描），回傳正確 `batches_executed`；**驗證「49 冷卻＋1 到期再敗」錯峰混合批仍能單調翻頁處理後方租戶**；驗證整批新失敗（`accepted + replayed == 0 AND cooldown_skipped == 0`）提早結束本輪，下一輪重置游標為 `(NULL, NULL)`；`run_forever()` 負責外層輪詢與退避 | M2-05-2 |
| **單元／組態** | U5 | CLI 獨立環境載入、Manifest 安全與雙 Compose 組態驗證 | 不匯入 `src.settings`/`src.db`、不自動讀 `.env`；僅設 `DATABASE_URL` 而未設 `VECTOR_REGISTRAR_DATABASE_URL` 必 Fail-Closed 失敗；`VECTOR_REGISTRAR_TENANT_ID=""` 或 `"   "` 必 Fail-Closed 拒絕；`MODEL_SPEC_HASH`、`MODEL_MANIFEST_PATH` 與 3 個選填數值變數收到 `""` 視為未提供、收到 `"   "` 拒絕；CLI `main()` 最外層捕捉非 `SystemExit` 例外記去識別化 `CRITICAL` 且不印含密碼 traceback；manifest 拒絕 symlink（POSIX `O_NOFOLLOW`／Windows `lstat`＋`FILE_ATTRIBUTE_REPARSE_POINT`＋`(st_dev, st_ino)` 核對＋失敗必 `os.close(fd)`）、拒絕 `>64KiB`、拒絕 `NaN`/`Infinity`、拒絕 `bool` 冒充 `int`（`type(val) is int`）；**Compose 驗證**：(1) 預設 `docker compose config --quiet`（以 `.env.example`）通過且不含 `vector-registrar`；(2) `docker compose -f docker-compose.yml -f docker-compose.workers.yml --profile workers config` 缺必填變數失敗、完整變數通過且具 `user: "65532:65532"`、`build: { context: ./apps/api }`、`PYTHONDONTWRITEBYTECODE: "1"`、零 `ports`、僅注 `VECTOR_REGISTRAR_*`（加 `PYTHONDONTWRITEBYTECODE`） | M2-05-1（環境與 Manifest）／ M2-05-3（CLI 與 Compose） |
| **PG 整合** | P1 | `0024` 向前升級、Preflight／Postflight 與降版禁止 | 含存量資料自 `0023` 升級至 `0024` 成功；Preflight 驗證先設 `lock_timeout='2000ms'` 與基礎 `statement_timeout='10000ms'` 再取 1201201 鎖、`LOCK TABLE` 依 `0018`/`0023` 慣例順序、10 核心角色屬性與兩兩零交叉、重複套用（`to_regprocedure`／`to_regclass`）拒絕、存在 `pg_default_acl`（`current_user` 或 `agent_vector_owner`）拒絕、建 3 索引前調至 `'60000ms'` 建完恢復 `'5000ms'`；`downgrade` 拋例外；Postflight 驗證 `aclexplode` 白名單僅 `agent_vector_owner` 與 `agent_runtime`（`NOT is_grantable`）、`count(*)=1`、`search_path`、3 個索引 `indisvalid = true`、複驗 `pg_default_acl` 與含 `public.document_upload_retired_keys` 之完整零權限閉包 | M2-05-1 |
| **PG 整合** | P2 | 完整遞移角色權限閉包矩陣與 `verify_ready()` 連線實證 | `agent_runtime`（專屬 `agent_vector_registrar`）可執行 `list_initial_candidates` 與 `accept_initial`，對受保護全量表／檢視表／序列與 `document_versions` 白名單外欄位仍零權限；`verify_ready()` 實測驗證 `SHOW transaction_isolation='read committed'`、DBAPI `autocommit=False`、`in_transaction()` 為真與 `SET LOCAL lock_timeout='2000ms'` → `SHOW lock_timeout='2s'`；`PUBLIC`/`agent_vector_worker`/`agent_index_broker`/`agent_index_writer` 呼叫 `list_initial_candidates` 遭 `42501`（補強未改 `scope()` 之取捨）；遞移繼承 10 核心角色（含 `agent_publication_owner`）、5 個預定義角色（`pg_read_all_data` 等）、`pg_auth_members.admin_option`、`session_replication_role` 參數權限、敏感表／View／欄（`public.document_index_jobs`、**`public.document_upload_retired_keys`（誤授必遭 `42501` 拒絕）**、`index_auth_epoch.{history,values_seq}`、`index_worker.*`、**`public.document_versions` 白名單 5 欄以外任意欄（含 `storage_key_state`、`upload_operation`）**、`document_publication`/`public` `CREATE`、**`index_worker`/`index_auth_grant`/`index_auth_epoch` `USAGE` 或 `CREATE`**）、`SET ROLE`、非 `READ COMMITTED` 或缺少 `accept_initial` `EXECUTE` 均遭 `42501`；呼叫者無隔離 Schema `USAGE` 時正常執行（`c.oid` 模式不誤報）；`pg_default_acl` 檢查驗證；`agent_vector_worker` 既有流程不受影響 | M2-05-1（基礎）／ M2-05-2（完整） |
| **PG 整合** | P3 | 候選過濾正確性、無 grant 孤兒列與 2×2 靜態分支 | `pending`/`processing`/`failed` 解析工作不入列；缺少 `index_auth_grant.accepted` 之 `completed` 孤兒列必被排除；合法 `completed` 列入列並成功登錄為 `pending` 向量工作且含 `admission` 收據（`issuer_name = 'agent_vector_registrar'`）；2×2 無 `OR` 靜態分支四象限（有無 `p_tenant_id` × 有無 Keyset 游標）皆正確回傳，單邊 `NULL` 拋 `22023` | M2-05-1 |
| **PG 整合** | P4 | 硬性 `hybrid_v1` 強制與模型切換邊界 | 未登錄、`retired`、以及**狀態為 `active` 的 `dense_v1` 模型雜湊**均必遭 `42501` 拒絕；已有 `dense_v1` 或其他任何 `vector_index.grants`（含 `completed`/`failed`/`revoked`）之版本不再入列（不自動重登） | M2-05-2 |
| **PG 整合** | P5 | 五維撤權與防隊頭阻塞 | 使用者停用、租戶停用、會員撤銷／降權、文件停用／改 owner、直接 ACL 撤銷任一發生時，該筆不入列且不阻塞後方合法版本登錄 | M2-05-2 |
| **PG 整合** | P6 | 跨租戶隔離 | `p_tenant_id` 限定租戶 A 時絕不見租戶 B；多租戶掃描各歸各租戶；跨租戶偽造參數呼叫 `accept_initial` 遭 `42501` | M2-05-2 |
| **PG 整合** | P7 | 雙路徑 `replay`、TOCTOU、異常冷卻與 commit-after-timeout | (1) 同決定性 `request_key` 直接重呼回 `replay` 且無重複列；(2) 併發競爭下後到方於 `READ COMMITTED` 命中既有收據回 `replay`（雙路徑 `replay` 覆蓋）；掃描後撤銷 ACL 觸發 `42501` 跳過並寫入冷卻且同批後續成功；遇 `22023`／`55000` 納入單筆冷卻與告警；模擬提交後連線錯誤下輪自動收斂 | M2-05-2 |
| **PG 整合** | P8 | 真實並行雙 Registrar、2 秒內 `55P03` 與錯峰冷卻無 HoLB 驗證 | 兩個真實 DB 連線並行執行 `run_once()` 處理同一批多租戶候選 → 每來源恰好 1 筆 `grant`/`job`/`admission`、0 死鎖、0 未預期例外；外部交易暫鎖前段 `document_index_jobs` 時，因每筆顯式 `SET LOCAL lock_timeout='2000ms'`，必於 **2 秒內（含調度餘裕 ≤ 3s）** 觸發 `55P03` 並寫入冷卻，且同批後方未受鎖合法候選立即成功登錄（驗證無 HoLB）；**驗證「49 冷卻＋1 到期再敗」錯峰混合批仍能透過單調 Keyset 翻頁登錄後方其他租戶批次**；批內連續 3 筆 `55P03`（即使夾雜非 `55P03` 單筆跳過亦不歸零計數）觸發提早退避；釋鎖後下輪自動補登成功 | M2-05-2 |
| **全鏈 E2E** | E1 | 真實 PDF 上傳到可檢索（獨立測試檔，無測試代登錄） | 新增獨立測試檔（如 `apps/api/tests/test_m2_05_registrar_e2e.py`，**不得修改既有 `apps/api/tests/m2_04_d_pipeline.py`**）：HTTP 上傳 → Docker 無網路 Parser → **`VectorJobRegistrar.run_once()`（產品程式）** → 真實 BGE-M3 `VectorIndexWorker` → Owner HTTP 發布 → Search／Ask 命中正確摘錄與引用 | M2-05-3 |
| **全鏈 E2E** | E2 | 多租戶全鏈隔離＋M2-04-D 回歸（獨立測試檔） | 於獨立測試檔中驗證租戶 A／B 同時上傳經 Registrar 自動登錄與各自 Worker 建置後跨租戶零洩漏；既有預設單元與 `m2_04_d_pipeline.py` 回歸原封不動全過不退化 | M2-05-3 |

---

## 9. 工作包與驗收條件

| 工作包 | 交付物與範圍 | 驗收條件 |
|---|---|---|
| **M2-05-0 前置設計與審查** | 完成 [M2-05-DESIGN.md](M2-05-DESIGN.md)、同步更新 [M2-05-PLAN.md](M2-05-PLAN.md) 與歸檔 [DESIGN_REVIEW_LOG.md](../reviews/m2-05/DESIGN_REVIEW_LOG.md) | `architect` 與 `security-reviewer`（高階唯讀模型，以 `hc` 核對模型與唯讀證據）皆判定 **PASS**；P0–P2 = 0 |
| **M2-05-1 Migration 與登錄核心** | 新增 `apps/api/migrations/versions/0024_vector_initial_candidates.{py,sql}`、`apps/api/src/vector_job_registrar.py`（設定獨立載入、Manifest 安全讀取、SQLAlchemy 2.x 安全 Engine 建置與 `verify_ready` 連線期實證、`derive_initial_request_key` 與基礎 `run_once`）與單元／基礎 PG 整合測試 | 測試 U1、U2、U5（環境與 Manifest）、P1、P2（基礎）、P3 全部通過，0 skipped；`agent_runtime` 對所有受保護表／View／序列與 `document_versions` 白名單外欄位維持零直接讀寫權限 |
| **M2-05-2 冪等、狀態機、失敗與隔離強化測試** | 補齊 `VectorJobRegistrar` 完整錯誤分類／退避／冷卻／連續 3 筆 `55P03` 提早退避／單輪 Keyset 單調翻頁（含錯峰冷卻防 HoLB）／優雅停止狀態機與完整真實 PostgreSQL 整合測試套件 | 測試 U3、U4、P2（完整閉包，含 `document_upload_retired_keys` 與動態白名單）、P4（含 active `dense_v1` 拒絕）、P5、P6、P7（雙路徑 `replay`）、P8（2s 內 `55P03` 與錯峰冷卻無 HoLB）全部通過，0 skipped；雙實例並行零重複建單、零死鎖 |
| **M2-05-3 部署接線與真實全鏈驗證** | CLI 入口（最外層去識別化例外防護）、**獨立 `docker-compose.workers.yml`（不動主 `docker-compose.yml`；保留 `profiles: ["workers"]`、`${VECTOR_REGISTRAR_DATABASE_URL:?...}` Fail-Closed、零 `ports`、`user: "65532:65532"`、`build: { context: ./apps/api }`、`PYTHONDONTWRITEBYTECODE: "1"`、僅注 `VECTOR_REGISTRAR_*`）**、`.env.example` 留空鍵與**獨立全鏈測試檔**（不修改 `apps/api/tests/m2_04_d_pipeline.py`） | 測試 U5（CLI、預設 `docker compose config --quiet` 與 `-f docker-compose.yml -f docker-compose.workers.yml --profile workers config`）、E1、E2 通過（不由測試代呼叫 `accept_initial`）；預設套件與 M2-04-D 回歸全過；依最終 Git Diff 完成 `architect`＋`security-reviewer` 差異審查 **PASS**、Gitleaks 掃描通過 |
| **M2-05-4 文件與結案** | 更新 `CURRENT_STATE.md`、`PROGRESS.md`、`TEST_EVIDENCE.md`、`ACCEPTANCE.md`，關閉 [M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md](issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md) | 所有證據綁定最終程式快照（commit/tree hash）；使用者核准結案 |

---

## 10. 任務風險評分與命中的強制條件

依 [AGENTS.md](../../AGENTS.md#任務風險評分與模型分流強制) 進行初評（實作完成、提交前將依完整 Git Diff 重評）：

- **預定變更範圍**：向前 Migration `0024_vector_initial_candidates`（新增 `SECURITY DEFINER` 唯讀函式 `vector_index.list_initial_candidates` 與 3 個非破壞性查詢索引）、新獨立登錄模組 `apps/api/src/vector_job_registrar.py`、獨立 `docker-compose.workers.yml`（不動主 `docker-compose.yml`）／`.env.example` 接線與單元／整合／獨立全鏈測試。
- **命中的強制條件（任一即升級）**：
  1. **Tenant Isolation（租戶隔離）與安全授權架構**：新增跨租戶掃描之 `SECURITY DEFINER` SQL 函式並授予 `agent_runtime`，且須維持 `agent_runtime`、`agent_vector_owner` 與 `agent_vector_worker` 既有多角色完整遞移權限閉包（含 `public.document_versions` `pg_attribute` 動態正面白名單與 `public.document_upload_retired_keys` View）。
  2. **Concurrency（並行競態）、Idempotency（冪等性）、Recovery（復原）與背景任務重試**：多實例並行登錄、決定性 `request_key` 雙路徑重播、commit-after-timeout 恢復、2 秒鎖逾時退避、單輪 Keyset 單調翻頁防錯峰 HoLB 與 TOCTOU 撤權處理。
  3. **Migration（資料庫遷移）**：新增 `0024_vector_initial_candidates` 向前 Migration（須遵守維護視窗、`pg_default_acl`、10 核心角色兩兩零交叉、`aclexplode` 白名單與 `indisvalid` Postflight 契約）。
- **加分項計分**：
  - 修改 Migration 或資料約束：**+2**（新增向前 Migration `0024`；未修改既有資料約束）
  - 影響至少三個模組或修改重要 API Contract：**0**（不變更對外 HTTP API Contract；若最終差異同時涵蓋 Migration、`vector_job_registrar.py`、`docker-compose.workers.yml`／`.env.example` 等三處以上，提交前重評將依實際 Diff 計算）
  - 規格不明或錯誤難以重現：**0**
  - **初評總分**：**2 分**（且已命中 3 項強制條件）→ **強制升級**。
- **執行模型與審查安排**：
  - **設計前置審查（M2-05-0）**：由高階唯讀模型（Codex `gpt-6.1-sol / high` 或 AGY `pro`）分角色審查（歷次審查與主管決議詳見 [DESIGN_REVIEW_LOG.md](../reviews/m2-05/DESIGN_REVIEW_LOG.md)）：
    - `architect`：2×2 無 `OR` 靜態分支與雙局部索引、單輪 Keyset 單調翻頁與錯峰防 HoLB、`request_key` 推導、SQLAlchemy 2.x `_assert_safe_engine` 與雙層交易逾時並行安全、錯誤分類／退避狀態機、獨立 `docker-compose.workers.yml` 與測試覆蓋。
    - `security-reviewer`：`0024` `SECURITY DEFINER` 完整遞移角色閉包（10 核心角色＋5 預定義角色＋`c.oid`＋`pg_attribute` 動態白名單＋`public.document_upload_retired_keys` View＋內部 Schema `USAGE,CREATE`）、`aclexplode` Postflight、租戶隔離、硬性 `hybrid_v1` 驗證、Manifest 安全讀取、TCB 誠實界定與威脅模型。
  - **實作與測試（M2-05-1～M2-05-3）**：前置審查 PASS 後由中階模型執行實作與真實測試。
  - **實作後差異審查（提交前）**：依最終 Git Diff（納入所有新增檔案）重評風險，交由 `architect`＋`security-reviewer`（高階唯讀，經 `hc` 核對模型與唯讀證據）獨立審查差異並通過後方可提交。
