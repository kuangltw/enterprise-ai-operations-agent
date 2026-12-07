# M2-05-0 設計審查與主管決議歸檔

- **工作包**：M2-05-0（向量工作自動登錄 `VectorJobRegistrar` 前置設計與審查）
- **工作分支**：`dev/m2-05`
- **日期**：2026-12-07
- **審查標的**：
  - [docs/development/M2-05-DESIGN.md](../../development/M2-05-DESIGN.md)
  - [docs/development/M2-05-PLAN.md](../../development/M2-05-PLAN.md)
- **目前狀態**：**第 3 輪差異覆審 architect、security 皆 PASS（同模型獨立審查（備援），見 §8），M2-05-0 設計放行；尚未進入 M2-05-1 實作**

---

## 1. 主管拍板決策摘要

| 編號 | 決策主題 | 主管裁決結論 | 理由與補強措施 |
|---|---|---|---|
| **DEC-1** | 架構方案 | 採用**選項 B（獨立登錄 Worker：`VectorJobRegistrar`）** | 以專屬 `agent_runtime` 登入（`agent_vector_registrar`，`WITH INHERIT TRUE, SET FALSE, ADMIN FALSE`）掃描後呼叫既有 `vector_index.accept_initial`，不破壞已通過多輪審查的 PDF Parser／Vector Worker 權限隔離邊界與既有授權函式契約。 |
| **DEC-2** | `accept_rebuild` 與模型規格切換 | **不納入 M2-05** | `list_initial_candidates` 排除已有任一 `vector_index.grants` 的來源解析工作，避免模型切換引發未規劃的全庫重登風暴。 |
| **DEC-3** | Ask 回答語言與中文題目 | **不納入 M2-05** | [M2-04-ASK-ANSWER-LANGUAGE.md](../../development/issues/M2-04-ASK-ANSWER-LANGUAGE.md) 留待後續獨立排程處理。 |
| **DEC-4** | `vector_index.scope()` 是否修改 | **不修改既有 `vector_index.scope()`**（已審可接受取捨） | 維持既有授權函式零變動；由 `0024` Migration Postflight（`aclexplode` 嚴格白名單）與整合測試 **P2**（實測 `agent_vector_worker` 呼叫 `list_initial_candidates` 遭 `42501` 拒絕）共同補強。 |
| **DEC-5** | 部署前必要驗收項目 | **維持留在部署階段** | Qdrant Token Broker 三帳號隔離、uvicorn＋Nginx、`systemd --system` Parser 與 Ollama 項目不納入 M2-05。 |
| **DEC-6** | Compose 與 CI 隔離（v3 新增裁決） | **不動主 `docker-compose.yml`，新增獨立 `docker-compose.workers.yml`** | 實測確認 Docker Compose 變數插值早於 `profiles` 過濾，將 `vector-registrar` 獨立於 override 檔可兼顧 M1 CI 預設 `docker compose config --quiet` 與 `.env.example` 留空鍵相容，並維持 Compose 層 `${VECTOR_REGISTRAR_DATABASE_URL:?...}` Fail-Closed。 |
| **DEC-7** | 全鏈測試檔案邊界 | **新增獨立全鏈測試檔，不修改既有 `apps/api/tests/m2_04_d_pipeline.py`** | 保持 M2-04-D 回歸基準原封不動，於獨立測試檔驗證上傳→解析→Registrar 自動登錄→Build→發布→Search／Ask。 |

---

## 2. 歷次審查與修訂總覽

| 輪次 | 標的版次 | 角色／任務 | `hc` 終端（名稱） | 實際模型／推理等級 | 權限模式 | 結論 | 缺陷計數（P0 / P1 / P2 / P3） |
|---|---|---|---|---|---|---|---|
| 初始設計 | v1 | 設計撰寫（唯一寫入者） | `t6s`（`m205-design`） | Gemini 4 Neon（High） | 僅改設計與規劃檔 | 完成初稿 | — |
| 第 1 輪 | v1 | `architect` 獨立審查 | `t6t`（`m205-arch`） | Gemini 4 Neon（XHigh） | 唯讀（`--mode plan`） | **FAIL** | 0 / 1 / 4 / 3 |
| 第 1 輪 | v1 | `security-reviewer` 獨立審查 | `t6v`（`m205-sec`） | Gemini 4 Neon（XHigh） | 唯讀（`--mode plan`） | **FAIL** | 0 / 3 / 4 / 1 |
| 第 1 輪修訂 | v1 → v2 | 設計修訂（唯一寫入者） | `t6z`（`m205-design-r1`） | Gemini 4 Neon（High） | 僅改設計與規劃檔 | 完成修訂 | — |
| 第 2 輪 | v2 | `architect` 獨立複驗 | `t70`（`m205-arch-r2`） | Gemini 4 Neon（XHigh） | 唯讀（`--mode plan`） | **FAIL** | 0 / 1 / 3 / 4 |
| 第 2 輪 | v2 | `security-reviewer` 獨立複驗 | `t71`（`m205-sec-r2`） | Gemini 4 Neon（XHigh） | 唯讀（`--mode plan`） | **FAIL** | 0 / 0 / 3 / 4 |
| 第 2 輪修訂 | v2 → v3 | 設計修訂與歸檔（唯一寫入者） | `t73`（`m205-design-r2`） | Gemini 4 Neon（High） | 僅改設計、規劃與本歸檔檔 | 完成修訂，待第 3 輪覆審 | — |

---

## 3. 第 1 輪設計審查紀錄（v1 → FAIL）

- **設計者**：`m205-design`（AGY Gemini 4 Neon High，終端 `t6s`）
- **產出**：`docs/development/M2-05-DESIGN.md`（v1）、`docs/development/M2-05-PLAN.md`

### 3.1 `architect`（終端 `t6t` / `m205-arch`）

- **結論**：**FAIL**（P0: 0、P1: 1、P2: 4、P3: 3）
- **對照實證**：已核對 Migration `0001`–`0023`、`vector_index_worker.py`、`document_index_worker.py`、`docker-compose.yml`、`.github/workflows/m1-build.yml` 與 Python UUIDv5 實算（命名空間與測試向量吻合）；表名、欄位與 `agent_vector_owner` 既有 `SELECT` 權限皆與現況一致。
- **缺陷摘要**：
  - **P1-1（交易逾時）**：既有 `accept_initial`/`accept_internal`（`0018`/`0021`）未設 `lock_timeout`/`statement_timeout`，與設計宣稱 2 秒觸發 `55P03` 矛盾，遇鎖將無限等待。
  - **P2-1（未強制 `hybrid_v1`）**：`list_initial_candidates` 僅檢核 `mr.state = 'active'`，純 `HASH` 組態可注入 active `dense_v1` 並永久鎖死自動登錄。
  - **P2-2（錯誤分類與退避）**：暫時性 DB 錯誤誤寫為「或」而非對齊 `vector_index_worker.py:71-74` 之嚴格 `and`（`28xxx`/`3D000` 等永久 `OperationalError` 會無限重試）；致命結構錯誤未全列 Fail-Closed；Bounded Drain 條件過寬。
  - **P2-3（無游標 HoLB 與維護鎖級聯等待）**：無 Keyset 游標時，前段冷卻列將永久阻塞後方租戶；維護視窗中段取鎖若逐筆等滿 2 秒會卡死整輪。
  - **P2-4（Compose/CI 與測試矩陣缺口）**：`docker-compose.yml` 使用 `:?` 與 `.env.example`／M1 CI 衝突；缺 CLI／環境載入／Compose 驗證案例，且 P3 缺無 grant 孤兒列、P7 缺雙路徑 `replay`。
  - **P3-1～P3-3**：建議補齊 `0024` Preflight／Postflight 細則、全庫局部索引加 `INCLUDE (tenant_id)`、跨平台 manifest 開檔與工作包對齊、獨立 E1/E2 測試檔。

### 3.2 `security-reviewer`（終端 `t6v` / `m205-sec`）

- **結論**：**FAIL**（P0: 0、P1: 3、P2: 4、P3: 1）
- **缺陷摘要**：
  - **P1-1（角色閉包漏遞移展開與受保護物件）**：未展開 `r.oid = session_user::regrole OR pg_has_role(session_user, r.oid, 'MEMBER')`；漏檢 `agent_publication_owner`、5 個預定義高權角色、`pg_auth_members.admin_option`、`session_replication_role` 參數權限、`accept_initial` `EXECUTE` 檢核，以及 `public.document_index_jobs`、`index_auth_epoch.{history,values_seq}`、`index_worker.*`、`public.document_versions` 敏感欄、`document_publication`/`public` `CREATE`，且跨 Schema 須改用 `pg_class JOIN pg_namespace` 傳 `c.oid` 避免無 Schema `USAGE` 觸發 `42501`。
  - **P1-2（未硬性強制 `hybrid_v1`）**：同 `architect` P2-1，且 §1.3／§6／§7.2 不可保留「預設」可停用語意。
  - **P1-3（交易逾時與隔離等級缺防線）**：`accept_initial` 短交易未強制 `SET LOCAL lock_timeout`/`statement_timeout` 與 `READ COMMITTED`。
  - **P2-1（信任邊界 T9 與建角權限）**：§1.2 與 T9 須誠實界定 Registrar 位於多租戶 `agent_runtime` TCB 內（僅呼叫兩支函式為應用層節制，輔以四項補償控制）；建角須明確使用 `GRANT agent_runtime TO agent_vector_registrar WITH INHERIT TRUE, SET FALSE, ADMIN FALSE`。
  - **P2-2（多重 HoLB 與歷史退化）**：無 Keyset 游標、`22023` 未納入冷卻、歷史掃描 O(N) 退化與單租戶缺局部索引。
  - **P2-3（`0024` 維護視窗 Preflight／Postflight）**：`0024` Migration 維護視窗、索引建置逾時、`pg_default_acl`（涵蓋 `current_user` 與 `agent_vector_owner`）與 Postflight `aclexplode` 白名單不完整。
  - **P2-4（獨立設定、脫敏與 Manifest 安全）**：設定載入嚴禁匯入 `src.settings`/`src.db`（不讀 `.env`）；URL／例外脫敏（`field(repr=False)`、`from None`、禁 `str(exc)`、`echo_pool`）；Manifest 安全開啟（`O_NOFOLLOW`/`S_ISREG`/`<=64KiB`/拒 `NaN`/`type(val) is int`）與 `TENANT_ID` 空字串 Fail-Closed。
  - **P3-1**：時序資訊最小化、連線池上限與 TLS、Compose 隔離契約、維持不改 `vector_index.scope()` 為可接受已知取捨。

### 3.3 第 1 輪主管裁決與 v2 修訂

主管裁決全數修正上述 8 大項 P1/P2（並納入 P3 建議），由 `t6z`（`m205-design-r1`）產出設計草案 v2 後送第 2 輪雙角色獨立複驗。

---

## 4. 第 2 輪設計複驗紀錄（v2 → FAIL）

### 4.1 `architect`（終端 `t70` / `m205-arch-r2`）

- **結論**：**FAIL**（P0: 0、P1: 1、P2: 3、P3: 4）
- **實證依據**：對照本機 Docker Compose v5.7.0 與 SQLAlchemy 2.1.8 實測。
- **缺陷摘要**：
  - **D1（P1：Compose `:?` 與 `.env.example`／CI 衝突）**：v2 於主 `docker-compose.yml` 使用 `${VECTOR_REGISTRAR_DATABASE_URL:?...}`，但實測 Docker Compose 變數插值早於 `profiles` 過濾，導致 `.github/workflows/m1-build.yml` 以 `.env.example` 執行 `docker compose config --quiet` 與 `docker compose pull minio` 以 exit code 1 失敗，且與 U5 測試預期矛盾。
  - **D2（P2：`_assert_safe_engine` 與 SQLAlchemy 2.x API 不符）**：SQLAlchemy 2.1.8 的 `Engine` 無 `echo_pool` 屬性（實際存於 `engine.pool.echo` 與 `engine.pool.logger`），故 `not getattr(engine, "echo_pool", False)` 永遠為真；`create_engine(..., isolation_level="AUTOCOMMIT")` 存於 `engine.dialect._on_connect_isolation_level` 而非 `get_execution_options()`；且 psycopg 3 在 autocommit 下 `SHOW transaction_isolation` 仍回傳 `'read committed'` 卻使 `SET LOCAL` 逾時靜默失效。
  - **D3（P2：`document_versions` 黑名單漏欄與內部 Schema 權限）**：靜態敏感欄黑名單漏列既有 `storage_key_state`（`0011`）與 `upload_operation`（`0022`）；另對 `index_worker`、`index_auth_grant`、`index_auth_epoch` 僅查 `CREATE` 未查 `'USAGE,CREATE'`。
  - **D4（P2：Keyset 翻頁與 `run_once`/`run_forever` 職責不一致）**：同一輪內應單調推進 Keyset 游標至本批尾筆而非重頭掃描，且須統一 `run_once()`（單輪有界排空與翻頁）與 `run_forever()`（外層輪詢與退避）職責界線。
  - **D5～D8（4 項 P3）**：2×2 無 `OR` 靜態分支升格為強制、Compose 空字串參數語意、`0024` Preflight／Postflight 10 核心角色與表清單補齊、遇非 `55P03` 單筆錯誤時批內連續 `55P03` 計數規則明定。

### 4.2 `security-reviewer`（終端 `t71` / `m205-sec-r2`）

- **結論**：**FAIL**（P0: 0、P1: 0、P2: 3、P3: 4）
- **首輪 7 項重點複驗狀態**：
  - 已關閉（PASS）：不可停用之 `profile_version = 'hybrid_v1'`；信任邊界 §1.2／T9 誠實界定與建角 `GRANT ... WITH INHERIT TRUE, SET FALSE, ADMIN FALSE`。
  - 未完全關閉／新實測問題：見下方 P2-1～P2-3 與 P3-1～P3-4。
- **缺陷摘要**：
  - **P2-1（SQLAlchemy 2.x `echo_pool` 與 `AUTOCOMMIT` 偵測）**：與 `architect` D2 一致，實證 `engine.pool.echo`、`engine.dialect._on_connect_isolation_level` 與連線端 `autocommit=False`／`SET LOCAL lock_timeout` 實測皆不可缺。
  - **P2-2（錯峰冷卻導致永久 HoLB）**：v2 僅於嚴格 100% 全批冷卻才翻頁；若前段 `batch_size` 筆壞列冷卻到期時間錯峰（如 49 冷卻＋1 到期再敗），每輪皆走「無進展停輪」並於下輪歸零游標，造成跨租戶永久 HoLB。
  - **P2-3（動態白名單與 `public.document_upload_retired_keys` View 漏檢）**：`public.document_versions` 應改採 `pg_attribute` 動態正面白名單補集檢查（白名單 5 欄以外零任何權限、對未來加欄 Fail-Closed）；同時漏檢 `0011` 建立之 superuser View `public.document_upload_retired_keys`（直接暴露退役 `storage_key`），須納入 `c.oid` 閉包、Postflight 與 P2 測試。
  - **P3-1（`0024` Preflight／Postflight 收緊）**：維護鎖前先設基礎 `statement_timeout = '10000ms'`（建索引前調至 `'60000ms'`、建完恢復 `'5000ms'`）、完整檢核 10 核心角色屬性與兩兩零交叉、Postflight 複驗 `pg_default_acl` 與完整零權限表清單。
  - **P3-2（2×2 無 `OR` 靜態分支）**：升格為強制實作規範，避免 generic plan 放棄局部索引掃描。
  - **P3-3（CLI 與 Windows manifest 收緊）**：CLI `main()` 最外層捕捉非 `SystemExit` 例外並抑制含密碼 traceback、無效 URL 例外不內嵌原值；Windows manifest 補 `FILE_ATTRIBUTE_REPARSE_POINT`、`(st_dev, st_ino)` 核對與失敗必 `os.close(fd)`。
  - **P3-4（環境變數空字串契約對齊）**：明確區隔模型／選填數值變數空字串 `""` 視為未提供（純空白拒絕）與 `VECTOR_REGISTRAR_TENANT_ID` 空字串及空白皆 Fail-Closed。

---

## 5. 主管第 2 輪裁決與 v3 修訂對應總表

主管第 2 輪裁決：
- 採納 Architect D1 **方案 (a)**：不動主 `docker-compose.yml`，將 `vector-registrar` 移至獨立 override 檔 `docker-compose.workers.yml`。
- 全部納入上述 P1/P2 與 P3-1～P3-4／D5～D8，指派 `m205-design-r2`（`t73`）進行 v3 修訂，並將完整審查歷史歸檔於 `docs/reviews/m2-05/DESIGN_REVIEW_LOG.md`，**於通過 v3 複驗後以本地 `git commit` 鎖定基準**：

| 修訂編號 | 對應第 2 輪缺陷 | v3 修訂內容摘要 | 修訂文件與章節 | 對應驗證案例 |
|---|---|---|---|---|
| **v3-1（P1）** | `arch` D1、`sec` P3-4 | 不動主 `docker-compose.yml`，將 `vector-registrar` 移至獨立 `docker-compose.workers.yml`（保留 `${VECTOR_REGISTRAR_DATABASE_URL:?...}` Fail-Closed、`profiles: ["workers"]`、零 `ports`、`user: "65532:65532"`、`build: { context: ./apps/api }`、`PYTHONDONTWRITEBYTECODE: "1"`、僅注 `VECTOR_REGISTRAR_*`）；明定模型與選填數值變數空字串 `""` 視為未提供（純空白拒絕），`TENANT_ID` 維持 `""` 與空白皆 Fail-Closed | `M2-05-DESIGN.md`（前言、§1.3、§7.2、§7.3、§8 U5、§9、§10）；`M2-05-PLAN.md`（§4 M2-05-3、§6、§7） | U5（預設 `docker compose config --quiet` 與 `-f docker-compose.yml -f docker-compose.workers.yml --profile workers config`） |
| **v3-2（P2）** | `arch` D2、`sec` P2-1 | `_assert_safe_engine` 改為 SQLAlchemy 2.x 實測寫法：`base_engine = getattr(db_engine, "engine", db_engine)`、驗 `base_engine.echo is False`、`not getattr(getattr(base_engine, "pool", None), "echo", False)`、`base_engine.hide_parameters is True`、5 個 Logger 皆禁 DEBUG；同時檢核 `get_execution_options().get("isolation_level")` 與 `dialect._on_connect_isolation_level` 禁 `AUTOCOMMIT` 且必顯式為 `"READ COMMITTED"`；`verify_ready()` 於 `with engine.begin() as db:` 實證 `SHOW transaction_isolation='read committed'`、DBAPI `autocommit=False`、`db.in_transaction()` 為真，以及 `SET LOCAL lock_timeout='2000ms'` → `SHOW lock_timeout='2s'` | `M2-05-DESIGN.md`（§1.3、§6 T7、§7.1、§8 U2/P2、§9） | U2（真實 `create_engine(..., echo_pool=True/"debug", isolation_level="AUTOCOMMIT")`）、P2（連線實證） |
| **v3-3（P2）** | `arch` D4/D5/D8、`sec` P2-2/P3-2 | 同輪 `run_once()`（`1..max_drain_batches`）內，滿足滿批、未達上限、無系統錯誤、未達連續 3 筆 `55P03`、未停且 `(accepted + replayed > 0 OR cooldown_skipped > 0)` 一律單調推進 Keyset 游標至本批尾筆；僅 `accepted + replayed == 0 AND cooldown_skipped == 0` 時提早停輪，下輪重置 `(NULL, NULL)`；統一 `run_once()`／`run_forever()` 職責；2×2 無 `OR` 靜態分支升格強制規範；明訂非 `55P03` 單筆異常不歸零連續 `55P03` 計數（僅 `accepted`/`replay` 歸零） | `M2-05-DESIGN.md`（§2.3、§4.2、§4.3、§6 T4/T8、§7.1、§8 U3/U4/P3/P8、§9）；`M2-05-PLAN.md`（§4） | U3、U4（49 冷卻＋1 到期再敗錯峰翻頁）、P3（2×2 四象限）、P8（錯峰冷卻無 HoLB） |
| **v3-4（P2）** | `arch` D3、`sec` P2-3 | `list_initial_candidates` 對 `public.document_versions` 改採 `pg_attribute` 動態正面白名單補集檢查（5 欄外全部 `attnum > 0 AND NOT attisdropped` 欄零 `SELECT,INSERT,UPDATE,REFERENCES`、白名單 5 欄零 `INSERT,UPDATE,REFERENCES`、表級零寫權）；將 `public.document_upload_retired_keys`（View）納入 `c.oid` 閉包與 Postflight；`index_worker`、`index_auth_grant`、`index_auth_epoch` Schema 檢查升級為 `'USAGE,CREATE'` | `M2-05-DESIGN.md`（§1.2、§2.2、§2.4、§6 T2、§8 P1/P2、§9、§10）；`M2-05-PLAN.md`（§4） | P1（Postflight）、P2（誤授 Retired View、白名單外欄位與內部 Schema `USAGE` 必遭 `42501`） |
| **v3-5（P3）** | `arch` D6/D7、`sec` P3-1/P3-3 | `0024` Preflight 先設基礎 `statement_timeout='10000ms'` 再取 1201201 鎖、`LOCK TABLE` 依 `0018`/`0023` 慣例順序（`document_index_jobs, index_auth_grant.accepted, vector_index.model_registry, vector_index.grants`）、完整 10 核心角色屬性與兩兩零交叉、建 3 索引前調至 `'60000ms'` 建完恢復 `'5000ms'`；Postflight 複驗 `pg_default_acl` 並補齊完整零權限閉包清單；CLI `main()` 最外層捕捉非 `SystemExit` 例外記去識別化 `CRITICAL` 非零退出（禁印含密碼 traceback，無效 URL 例外不內嵌原值）；Windows manifest 補 `FILE_ATTRIBUTE_REPARSE_POINT`、`(st_dev, st_ino)` 核對與失敗必 `os.close(fd)` | `M2-05-DESIGN.md`（§1.3、§2.4、§6 T3/T7、§7.1、§7.2、§8 U2/U5/P1） | U2、U5、P1 |
| **v3-6（歸檔）** | 主管要求 | 新增本審查與決議歸檔文件，完整記錄第 1 輪與第 2 輪雙角色結論、缺陷摘要、主管裁決與 v3 修訂對應 | `docs/reviews/m2-05/DESIGN_REVIEW_LOG.md` | 人工與第 3 輪覆審核對 |

---

## 6. 放行條件（M2-05-0 結案門檻）

- 須經第 3 輪 `architect` 與 `security-reviewer`（高階唯讀模型，經 `hc` 核對實際模型與唯讀證據）獨立覆審設計草案 v3 與本歸檔文件，**雙方結論皆為 `PASS`（P0–P2 = 0）** 後，始得放行進入 **M2-05-1（Migration 與登錄核心實作）**。
- （2026-12-07 更新）第 3 輪的審查範圍與放行門檻改依 §7。

---

## 7. 前兩輪不收斂檢討、v3.1 精簡與第 3 輪審查規則（使用者 2026-12-07 核准）

### 7.1 檢討

前兩輪由 AGY 包辦主管、設計與審查，共執行 6 個高推理 session（審查用 XHigh），額度耗盡時第 3 輪尚未開始。原因如下：

1. **設計寫到程式碼層級**：v3 共 91 KB（M2-04-D 設計只有 36 KB），內容包含 SQLAlchemy 內部屬性、Windows 開檔旗標、CLI 例外處理等。審查範圍隨之擴大，每輪都能挑出新的 P2／P3。
2. **P3 全數納入，部分升格為強制**：審查面每輪擴大，違反「額外改善列入待辦、不得自行增加阻斷性驗收條件」。
3. **缺陷數量未收斂**：P1 從 4 降到 1，但 P2 只從 8 降到 6，P3 反而從 4 增加到 8；新缺陷多半來自上一輪修訂新增的內容。
4. **每輪都全文重審**：每個審查 session 都從頭重讀 `0001`–`0023` 並實測，也沒有設輪數上限。
5. **未依專案分工**：專案規定設計與實作由 Claude Code 主導，高階審查交由 Codex sol high；本次全程由 AGY 執行。

### 7.2 v3.1 精簡（Claude Code，2026-12-07）

- v3 原文以 commit `465f8cc` 保存。
- `M2-05-DESIGN.md` 改寫為 v3.1（約 31 KB）：本文只保留設計契約；實作層檢核項目移到**附錄 A 實作檢核清單**，實作時仍須逐條落實，於實作後由 U2、U5、P1、P2 與最終 Diff 審查驗收。
- **未新增、未移除任何設計決策**：DEC-1～DEC-7 與前兩輪已關閉的項目（硬性 `hybrid_v1`、TCB 界定、雙層逾時、獨立 Compose、Keyset 單調翻頁、動態白名單、retired View 閉包等）全部保留。

### 7.3 第 3 輪審查規則

1. **審查者**：依專案分工，交由 Codex `gpt-6.1-sol / high` 經 `hc` 唯讀執行；Codex 不可用時，依全域備援規則改由 Claude 唯讀子代理（`architect`／`security-auditor`）執行，並標「同模型獨立審查（備援）」。
2. **只審差異**：
   - 審查第 2 輪 P1、P2 缺陷（arch D1～D4、sec P2-1～P2-3）在 v3.1 中是否已關閉；
   - 確認 v3.1 精簡沒有遺失或弱化任何既有安全契約（可對照 `465f8cc`）。
   - 不重做全文審查。
3. **放行門檻**：
   - 審查範圍內 P0～P2 = 0 即為 PASS。
   - 範圍外新發現的 P2／P3，以及純實作寫法的問題，列入附錄 A 或待辦，不阻斷設計通過。
   - 若發現 P0／P1，或可重現的安全問題，仍然阻斷。
4. **輪數上限**：設計審查最多再進行 2 輪（第 3、4 輪）。仍未通過時停止，向使用者回報阻礙，不再自動重試。

---

## 8. 第 3 輪差異覆審紀錄（v3.1 → PASS）

- **日期**：2026-12-07；**固定候選**：`69644ea`（對照 v3 `465f8cc`）。
- **審查者**：Codex 目前停用（`EM_CODEX=off`），依全域備援規則改由 Claude Code 唯讀子代理執行。實際模型為 Claude Opus 5.5（`claude-opus-5-5`），與主代理同模型，標示為 **同模型獨立審查（備援）**。兩位審查者各自獨立的 session，未參與 v3.1 撰寫，全程唯讀，證據皆為 STATIC 文件對照，未實測。
- AGY 先前開啟的第 3 輪終端 `t74`（`m205-arch-r3`）、`t76`（`m205-sec-r3-fb`）皆中途被中斷，沒有結論，不採用。

| 角色 | 結論 | 範圍內 P0/P1/P2/P3 | 第 2 輪缺陷複驗 |
|---|---|---|---|
| `architect`（備援） | **PASS** | 0 / 0 / 0 / 3（A1～A3）；範圍外 P3 2 項（A4、A5） | D1～D4 皆 VERIFIED 關閉 |
| `security-reviewer`（備援，`security-auditor`） | **PASS** | 0 / 0 / 0 / 5（N1～N5） | P2-1～P2-3 皆 VERIFIED 關閉 |

- 兩位審查者都認為 v3.1 未弱化 DEC-1～DEC-7 與主要安全契約。所提的 P3 都是精簡時摘要漏寫，根本原因是附錄 A 引用保留 v3 的範圍只涵蓋部分章節。

### 8.1 P3 處理（主代理於 v3.1 直接補正）

| 編號 | 內容 | 處理 |
|---|---|---|
| 架構備註 | 單筆階段 `55P03` 等錯誤被包成 `DBAPIError` 時，仍依 SQLSTATE 歸類（v3 有這句，v3.1 漏寫） | 補回 §4.2，並於 U3／P8 確認實際包裝類別 |
| A1 | `consecutive_errors` 歸零條件 | 補回 §4.3 |
| A2 | 冷卻表淘汰最早條目；命中冷卻而跳過時，`55P03` 計數不變 | 補回 §4.3 與 §4.2 表格 |
| A3／N2 | P2 測試要涵蓋會話前提的反例 | 補進 §8 的 P2 |
| A4、A5 | PLAN 版次與章節引用不一致 | 已修正 |
| N1 | SQL Injection 與參數化查詢契約 | 補進 §1.3 與 T7 |
| N3 | `_assert_safe_engine` 完整項目 | 補全附錄 A.2 |
| N4 | 兩個 EXISTS 子查詢的完整欄位對齊 | 補回 §2.3 概念 SQL |
| N5 | TCB 權限列舉、`aclexplode` grantor、TLS 下限、manifest `str` 與 Windows 大小檢查、A.5 `search_path` | 全部補回 |
| 根本原因 | 附錄 A 只引用 v3 部分章節 | §0 與附錄 A 改為「v3 全文仍然有效，有出入時以較嚴格者為準」 |

以上皆屬純文件補正，未改變任何設計決策，因此依 §7.3 不另開審查輪次。

### 8.2 列入待辦（範圍外，不阻斷）

- **Q1（security 疑慮）**：排序在前、持續失敗的候選若超過 `batch_size × max_drain_batches`（預設 500 筆）且都在冷卻中，後方的合法候選可能長期排不到。v3 也是同樣的設計，實際觸發需要預濾與權威檢查之間出現落差。M2-05-2 實作 U4／P8 時加入「前方 501 筆持續失敗」案例驗證；若問題成立，改為達批數上限時保留游標到下一輪。
