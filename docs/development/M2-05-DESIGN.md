# M2-05 設計規格：向量工作自動登錄（VectorJobRegistrar）

- **狀態：設計 v3.1（v3 精簡版）——第 3 輪差異覆審 architect、security 皆 PASS（同模型獨立審查（備援）），已補正審查提出的 P3；M2-05-0 設計放行，尚未實作**，工作分支 `dev/m2-05`。
- **來源缺陷**：[M2-04 向量工作登錄沒有產品呼叫端](issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md)（部署前阻斷，建議 P2）。
- **關聯文件**：[M2-05 規劃](M2-05-PLAN.md)、[設計審查與決議歸檔](../reviews/m2-05/DESIGN_REVIEW_LOG.md)、[M2-03 I/O 契約](M2-03-IO-CONTRACT.md)、[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)。
- **實作狀態**：本文所述 Migration `0024_vector_initial_candidates`、`vector_index.list_initial_candidates`、`apps/api/src/vector_job_registrar.py`、`docker-compose.workers.yml` 與測試均**已實作並測試**（M2-05-1～M2-05-3，2026-12-07 開發結案；部署前項目見 ACCEPTANCE §13）；`0012`–`0023`、`accept_initial`、兩支既有 Worker 為已實作現況。

## 0. 文件範圍與 v3.1 精簡說明

v3（commit `465f8cc`，91 KB）把大量實作層細節寫進設計，導致設計審查不收斂（見審查歸檔 §7.1）。v3.1 依使用者 2026-12-07 核准調整：

1. **本文只寫設計契約**：資料流、信任邊界、SQL 函式契約、冪等鍵、錯誤分類、翻頁狀態機、並行、威脅模型、部署邊界與測試矩陣。這些是第 3 輪審查標的。
2. **實作細節移到[附錄 A 實作檢核清單](#附錄-a實作檢核清單實作後驗收不屬設計審查標的)**：SQLAlchemy 屬性、Manifest 開檔、CLI 例外處理、Migration Postflight 逐項清單等，於實作後由對應測試與最終 Diff 審查驗收，不在設計階段反覆審查。**v3（`465f8cc`）全文所列的每一項要求仍然有效**；本文摘要若與 v3 有出入，以較嚴格的一方為準，實作時須逐條落實，不因精簡而降低要求。
3. **前兩輪已關閉的決議全部保留**（DEC-1～DEC-7、硬性 `hybrid_v1`、TCB 誠實界定、雙層交易逾時、獨立 Compose override 等），v3.1 未新增或移除任何設計決策。

已拍板決策（DEC-1～DEC-7，詳見審查歸檔 §1）：選項 B 獨立 Registrar；不納入 `accept_rebuild`／模型切換重登；不納入 Ask 回答語言；不改 `vector_index.scope()`；部署前必要驗收維持在部署階段；不動主 `docker-compose.yml`，改用 `docker-compose.workers.yml`；全鏈測試使用新檔，不改 `m2_04_d_pipeline.py`。

---

## 1. 架構與信任邊界

### 1.1 資料流

```text
[1] Upload API (agent_runtime) ─ upload_recovery.* → document_index_jobs(pending) + index_auth_grant.accepted
[2] PDF Parser Worker (agent_index_broker/writer) ─ index_worker.finish → document_index_jobs.status='completed'
[3] VectorJobRegistrar【M2-05 新增】(LOGIN agent_vector_registrar ∈ agent_runtime)
      (a) 唯讀掃描 vector_index.list_initial_candidates(model_hash, limit, tenant_id, after_created_at, after_job_id)
      (b) request_key = derive_initial_request_key(tenant_id, source_parse_job_id, model_hash)
      (c) 逐筆短交易：SET LOCAL lock_timeout/statement_timeout → vector_index.accept_initial(...)
[4] VectorIndexWorker (agent_vector_worker) ─ claim → embedding → Qdrant → complete_build（不自動發布）
[5] Owner Publish API → Search／Ask
```

### 1.2 信任邊界（不變條件）

- **TCB 誠實界定**：`agent_vector_registrar` 以 `GRANT agent_runtime TO agent_vector_registrar WITH INHERIT TRUE, SET FALSE, ADMIN FALSE` 取得權限，**與 FastAPI 同位於多租戶 `agent_runtime` TCB 內**，DB 層仍具 `agent_runtime` 既有函式執行權（含 `upload_recovery.*`、`accept_rebuild`、`document_publication.*`）與既有有限表權限。「只呼叫 `list_initial_candidates` 與 `accept_initial`」是**應用層節制**，不是 DB 層隔離。
- **補償控制**：(1) 獨立行程與連線池；(2) 零 HTTP 端點、零連接埠、不接受外部參數；(3) 零外部憑證（無 MinIO／Qdrant／Ollama／JWT／模型權重）；(4) 專屬 LOGIN，`admission.issuer_name` 與 DB 稽核可區分。DB 層硬切離 `agent_runtime` 若有需要，另立安全強化工作包。
- **DB 層強制**：`agent_runtime` 維持既有零直接存取閉包（受保護物件清單見附錄 A.1），只新增 `list_initial_candidates` 的 `EXECUTE`。
- **既有 Worker 零修改**：PDF Parser Worker、VectorIndexWorker 的角色與程式不變，且絕不取得 `agent_runtime`、`list_initial_candidates` 或 `accept_initial` 權限。
- **不放進 FastAPI 行程**：避免多個 uvicorn worker 重複排程，也避免與請求延遲互相干擾。

### 1.3 設定與連線原則（契約層）

- **獨立設定**：Registrar 不匯入 `src.settings`／`src.db`，只讀 `os.environ`，不讀 `.env`；連線只用 `VECTOR_REGISTRAR_DATABASE_URL`，不回退 `DATABASE_URL`。
- **防注入**：Registrar 的所有 SQL 一律使用 bind 參數；`list_initial_candidates` 是靜態 plpgsql，不使用動態 SQL（`EXECUTE format(...)`）。
- **不外洩憑證**：URL、連線例外、traceback、日誌都不得帶出連線字串或 SQL 參數；日誌只記例外類別名、SQLSTATE、UUID、階段與耗時。
- **交易語意**：Engine 必須是 `READ COMMITTED`、非 autocommit（否則 `SET LOCAL` 會失效）、不輸出 SQL 與參數日誌、連線池有上限。啟動時 `verify_ready()` 以實際連線證明上述條件成立，不只檢查設定值。
- **雙層逾時**：既有 `accept_initial`／`accept_internal` 沒有內建逾時，Registrar 在連線層和每筆短交易開頭都設定 `lock_timeout=2000ms`、`statement_timeout=5000ms`。
- **模型規格**：`model_spec_hash` 只能來自部署設定（hash 或本機唯讀 manifest，兩者並存時必須一致），**硬性要求 `profile_version == 'hybrid_v1'`，不提供停用開關**（M2-04 發布契約只為 `hybrid_v1` 寫入 `hybrid_build_evidence`）。
- 具體實作與驗證方式見附錄 A.2～A.4。

---

## 2. 候選查詢與 Migration `0024`

### 2.1 為何需要新函式

`agent_runtime` 不能讀取 `public.document_index_jobs`、`index_auth_grant.accepted`、`vector_index.*`。`accept_internal()`（`0021`）在執行期會強制檢查這個零權限閉包，直接開放表或檢視會讓 `accept_initial` 失效。`document_versions` 只開放 5 欄給 `agent_runtime`，且 `indexing_status` 在解析完成後仍是 `pending`。既有授予 `agent_runtime` 的 9 支函式都不能列出待登錄工作。

因此新增唯讀 `SECURITY DEFINER` 函式 `vector_index.list_initial_candidates`（擁有者 `agent_vector_owner`，它已具備全部所需表的 `SELECT`，**不新增任何表權限**），並以向前 Migration `0024` 建立。不新增表、不改既有欄位、約束或函式。

> **已審可接受取捨（DEC-4）**：不修改 `vector_index.scope()`；改由 `0024` Postflight 的 `aclexplode` 白名單，以及測試 P2（`agent_vector_worker` 呼叫時遭 `42501`）補強。

### 2.2 函式契約

```sql
vector_index.list_initial_candidates(
  p_model_spec_hash text, p_limit integer DEFAULT 50, p_tenant_id uuid DEFAULT NULL,
  p_after_created_at timestamptz DEFAULT NULL, p_after_job_id uuid DEFAULT NULL)
RETURNS TABLE (tenant_id uuid, source_parse_job_id uuid, parse_created_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
```

- **權限**：擁有者為 `agent_vector_owner`；先 `REVOKE ALL FROM PUBLIC, agent_vector_worker`，再只 `GRANT EXECUTE TO agent_runtime`。
- **鎖與逾時**：函式內的 `SET LOCAL statement_timeout` 對**當次呼叫不生效**（只作縱深防禦），有效上限由呼叫端保證：Registrar 在掃描交易開頭 `SET LOCAL lock_timeout='2000ms'`、`statement_timeout='5000ms'`，正式 Engine 另以連線 options 設定（M2-05-2 審查 D01 修訂）；`lock_timeout` 在取鎖時讀取，函式內設定有效。只取 `pg_advisory_xact_lock_shared(1201201)`（與維護視窗序列化），**不取任何列鎖**。
- **呼叫者閉包檢查**（比照 `0021`／`0022`／`0023 scope()` 既有模式；任一不符即 `42501`）：
  1. 會話前提：`READ COMMITTED`、`session_replication_role='origin'`、`role='none'`；`session_user` 可登入且不具高權屬性；屬於 `agent_runtime` 且具 `accept_initial` 的 `EXECUTE`。
  2. 除 `agent_runtime` 外，不得歸屬其他 9 個核心角色。
  3. 對 `session_user` 遞移角色閉包內的每個角色，檢查高權屬性、5 個預定義高權角色、`admin_option`、`session_replication_role` 參數權限、Schema 權限，以及受保護物件零權限。物件一律以 `c.oid` 查詢，避免呼叫者沒有 Schema `USAGE` 時誤報。受保護物件清單見附錄 A.1。
  4. `public.document_versions` 採**動態正面白名單**：白名單 5 欄以外（含未來新增欄）零權限，白名單 5 欄零寫權，表層級零寫權。
- **參數**：hash 必須是 64 位小寫 hex；`p_limit` 介於 1..200；游標兩欄必須同為 NULL 或同時有值；不符一律 `22023`。
- **硬性 `hybrid_v1`**：`model_registry` 中必須有 `model_spec_hash = p AND profile_version='hybrid_v1' AND state='active'`，否則 `42501`。啟動探活即可偵測無效、`retired` 或 `dense_v1` 模型。

### 2.3 候選條件

查詢主體（概念 SQL；實作拆成 2×2 靜態分支，見下）：

```sql
SELECT dij.tenant_id, dij.id, dij.created_at
FROM public.document_index_jobs dij
JOIN index_auth_grant.accepted ag                          -- 必須有入隊授權快照（排除 0014 前孤兒列）
  ON (ag.tenant_id, ag.job_id, ag.version_id) = (dij.tenant_id, dij.id, dij.document_version_id)
JOIN public.users u ON u.id = ag.actor_id AND u.status='active' AND u.auth_epoch = ag.user_epoch
JOIN public.tenants tn ON tn.id = dij.tenant_id AND tn.status='active' AND tn.auth_epoch = ag.tenant_epoch
JOIN public.memberships m ON (m.tenant_id, m.user_id) = (dij.tenant_id, ag.actor_id)
  AND m.role IN ('admin','manager','staff') AND m.auth_epoch = ag.membership_epoch
JOIN public.documents d ON (d.tenant_id, d.id, d.owner_id, d.status) = (dij.tenant_id, ag.document_id, ag.actor_id, 'active')
  AND d.auth_epoch = ag.document_epoch
JOIN public.document_user_acl dua ON (dua.tenant_id, dua.document_id, dua.user_id) = (dij.tenant_id, ag.document_id, ag.actor_id)
  AND dua.auth_epoch = ag.acl_epoch
JOIN public.document_versions dv ON (dv.tenant_id, dv.document_id, dv.id) = (dij.tenant_id, ag.document_id, ag.version_id)
  AND dv.recovery_managed AND dv.storage_status = 'stored'
  AND (dv.storage_namespace, dv.active_storage_key, dv.storage_generation) = (ag.namespace, ag.storage_key, ag.generation)
WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
  AND EXISTS (SELECT 1 FROM public.document_storage_keys dsk
    WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
        = (ag.namespace, ag.storage_key, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, 'live'))
  AND EXISTS (SELECT 1 FROM upload_recovery.attempts ura
    WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id, ura.generation, ura.storage_key, ura.actor_id, ura.state)
        = (ag.attempt_id, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, ag.storage_key, ag.actor_id, 'stored'))
  AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                  WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)
ORDER BY dij.created_at, dij.id
LIMIT p_limit;
```

不變條件：

1. **租戶隔離**：所有關聯都以複合 `tenant_id` 綁定；只回傳 `(tenant_id, source_parse_job_id, parse_created_at)`，不回傳任何儲存鍵、actor、文件或內容。
2. **模型切換不重登（DEC-2）**：`NOT EXISTS vg` 刻意**不以 model hash 限定**。只要版本有任何模型、任何狀態的向量授權，就不再自動登錄。
3. **只是提示，不是授權線性化點**：本查詢無鎖；五維 epoch 鎖定、唯一性與 `admission` 收據一律由後續 `accept_initial` 在共同鎖序下權威處理。預濾五維存活性只用來避免撤權列阻塞佇列。
4. **2×2 靜態分支（強制）**：依 `p_tenant_id` 有無 × 游標有無拆成 4 個無 `OR` 的 `RETURN QUERY` 分支，避免 generic plan 放棄局部索引；游標謂詞為 `(dij.created_at, dij.id) > (p_after_created_at, p_after_job_id)`。
5. **3 個索引**：
   - `document_index_jobs (created_at, id) INCLUDE (tenant_id) WHERE status='completed'`
   - `document_index_jobs (tenant_id, created_at, id) WHERE status='completed'`
   - `vector_index.grants (tenant_id, source_parse_job_id)`

### 2.4 Migration `0024` 契約

- 沿用 `0018`–`0023` 的排空維護視窗單交易模式，`.py` + 同名 `.sql`，`downgrade()` 以例外禁止降版。
- **Preflight**：在取 `pg_advisory_xact_lock(1201201)` 前先設定 `lock_timeout` 與基礎 `statement_timeout`；`LOCK TABLE` 依既有慣例順序並用 `NOWAIT`；檢查維護視窗條件（superuser、無其他 client backend、無 prepared xacts）、`pg_default_acl`、10 個核心角色屬性且兩兩零交叉、前置物件存在；**防重套**（函式或任一索引已存在即中止）。建索引期間暫時放寬 `statement_timeout`，完成後恢復。
- **Postflight**：函式唯一、擁有者與 `SECURITY DEFINER`、`search_path` 正確；`aclexplode` 白名單只允許 owner 與 `agent_runtime EXECUTE`（不可轉授）；3 個索引 `indisvalid`；`pg_default_acl` 複驗；`agent_runtime` 零權限閉包不退化。
- 逐項數值與清單見附錄 A.5。

---

## 3. `request_key` 決定性推導

`accept_initial` 的冪等依賴兩個唯一約束：`UNIQUE (tenant_id, request_id)` 遇相同鍵時回傳 `replay`；`vector_initial_once (tenant_id, source_parse_job_id, model_spec_hash) WHERE kind='initial'` 遇不同鍵登錄同一來源時拋出 `22023`。若用隨機鍵，並行或逾時重試會把冪等重播變成衝突，因此 `request_key` 必須是 `(tenant_id, source_parse_job_id, model_spec_hash)` 的決定性純函式：

```python
VECTOR_INITIAL_REQUEST_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_OID, "enterprise-ai-operations-agent:vector-initial-admission:v1")
# = a310cf47-4819-5694-b2b2-463679304d38
payload = f"v1|initial|{str(tenant_id).lower()}|{str(source_parse_job_id).lower()}|{model_spec_hash}"
request_key = uuid.uuid5(VECTOR_INITIAL_REQUEST_NAMESPACE, payload)
```

- 輸入必須是 `UUID` 實例與 64 位小寫 hex；固定測試向量：`(1111…, 2222…, 8907de79…725d)` → `b77a5946-610a-577b-beff-e1a74fb9bdc0`。
- 鍵不承載機密；授權與一致性由 `accept_initial` 權威保障。極窄競態下若外部先以其他鍵登錄而收到 `22023`，該筆進入冷卻並告警。

---

## 4. 失敗、重試與退避

### 4.1 交易切分

掃描使用獨立唯讀交易；每筆候選各自開一個短交易：開頭 `SET LOCAL` 兩個逾時，再呼叫 `accept_initial`。單筆失敗只回滾該筆；每處理完一筆就檢查 `stop_event`。

### 4.2 錯誤分類

SQLSTATE 萃取沿用 `vector_index_worker.py`（沿因果鏈取 `sqlstate`／`pgcode`，不解析訊息文字）。**暫時性錯誤**必須同時符合：例外為 `OperationalError`／`InterfaceError`，**且** `sqlstate is None`、屬於 `08`／`53` 類，或在 `{40001, 40P01, 55P03, 57014, 57P01, 57P02, 57P03}` 內。帶永久性 SQLSTATE 的 `OperationalError` 不得視為暫時性。**單筆登錄階段例外**：`55P03`、`40001`、`40P01`、`57014` 即使被驅動包成其他 `DBAPIError` 子類別，仍依 SQLSTATE 歸為單筆暫時性錯誤（進入單筆冷卻），實際包裝類別於 U3／P8 確認。

| 階段 | 結果 | 處理 |
|---|---|---|
| 啟動 `verify_ready` | 任何錯誤（設定、閉包、模型、結構，或 DB 不可達） | Fail-Closed 非零退出，由外部監管重啟 |
| 掃描 | `42501`、`22023`、`28xxx`、`3D000`、`3F000`、`42883`、`42P01` | Fail-Closed 非零退出 |
| 掃描 | 暫時性錯誤 | 輪詢層指數退避，下輪重頭 |
| 單筆 | `accepted`／`replay` | INFO；清除該筆冷卻；連續 `55P03` 計數歸零 |
| 單筆 | `42501`（TOCTOU）、`22023`（衝突）、`55000`（歷史異常列） | 告警並跳過；寫入單筆冷卻；計數不歸零 |
| 單筆 | `55P03`、`40001`、`40P01`、`57014` | 告警並寫入單筆冷卻；`55P03` 計數加 1，**連續 3 筆就提早結束本輪並退避**；其他錯誤與命中冷卻而跳過時，計數不歸零也不增加 |
| 單筆 | 連線層級暫時性錯誤（含 commit-after-timeout） | 中斷本輪、退避；下輪用同一 `request_key` 自然收斂 |
| 單筆 | `28xxx`、`3D000`、`3F000`、`42883`、`42P01` | Fail-Closed 非零退出 |
| 任意 | 未預期例外 | 只記錄類別名與 SQLSTATE，計入連續錯誤並退避 |

### 4.3 輪次狀態機

- **職責**：`run_once(stop_event)` 負責單輪有界排空與 Keyset 翻頁，回傳 `RegistrationBatchReport`；`run_forever(stop_event)` 負責外層輪詢、退避與優雅停止；**訊號處理（SIGTERM／SIGINT → `stop_event`）屬 M2-05-3 的 CLI**。`max_drain_batches` 必須介於 1 到 1000，否則建構時拒絕。
- **參數**：輪詢間隔 2.0s（0.5..300，±15% 抖動）；退避為 `min(max, 1.0·2^(n-1))·U(0.8,1.2)`，預設上限 30s（≤300）；任一輪掃描成功且未觸發提早退避，就把 `consecutive_errors` 歸零；單輪最多 `max_drain_batches=10` 批。
- **單筆冷卻表**（記憶體內，重啟即清空）：鍵為 `(tenant_id, source_parse_job_id)`，冷卻時間 `min(60, 2·2^(k-1))` 秒，上限 10,000 筆（先淘汰已過期的，仍超過上限時再淘汰最早的條目）。冷卻中的項目在本輪跳過，不阻塞其他項目。
- **Keyset 翻頁（防錯峰冷卻造成 HoLB）**：每輪從游標 `(NULL, NULL)` 開始。本批滿批、未達批數上限、無系統錯誤、未觸發連續 3 筆 `55P03`、未收到停止訊號，且 `accepted + replayed > 0 OR cooldown_skipped > 0` 時，**游標單調推進到本批最後一筆**並繼續下一批，同一輪內不重頭掃。若 `accepted + replayed == 0 AND cooldown_skipped == 0`，就提早結束本輪。
- **跨輪游標（M2-05-2 修訂，Q1）**：本輪因達到 `max_drain_batches` 而結束時，游標**保留到下一輪**續掃，避免前方超過 `batch_size × max_drain_batches` 筆冷卻中的候選使後方永遠排不到。以下情況重置為 `(NULL, NULL)`：掃到尾端（非滿批）、整批新失敗、提早退避、收到停止訊號、任何例外。限制：排在最前面、持續 `55P03` 的候選會因「連續 3 筆提早退避」而重置游標；這屬於鎖爭用退避的既定語意，冷卻到期後自然重試。另有兩種**只影響延遲、不影響正確性**的情況（M2-05-2 審查 D03，接受並記錄）：(1) 新候選持續以高於每輪處理量（預設 500 筆／約 2 秒）的速度進入時，游標長期走不到尾端，游標前方冷卻到期的候選要等積壓消化後才重試；(2) `parse_created_at` 早於游標、但交易較晚提交才可見的候選，也要等游標重置後才會被看到。若實務上出現長延遲，再加「連續 N 輪保留後強制從頭掃」（待辦 W14）。

---

## 5. 並行安全

- **不引入外部分散式鎖**。序列化點在 `accept_internal`：先對 `document_index_jobs` 列取 `FOR UPDATE`，再對 `(tenant, request_key)` 取 advisory lock。雙 Registrar 掃到同一筆時推導出相同的鍵：先到者回 `accepted`，後到者在 `READ COMMITTED` 下讀到已提交收據而回 `replay`。最終恰好只有一組 grant、job、admission。
- **鎖序**：`list_initial_candidates` 只取共享 advisory 1201201、零列鎖；`accept_initial` 沿用既有 `0018`/`0021` 共同鎖序，與上傳、解析、向量領用、發布維持單調一致，沒有反向鎖序。
- **高爭用**：每筆在 2 秒內得到 `55P03`，進入冷卻，同批其他項目不受影響。
- **Commit-after-timeout**：不假設成功或失敗；下輪用同一個鍵重掃。若前次已提交，該筆會被排除或回 `replay`；若前次已回滾，就正常 `accepted`。

---

## 6. 威脅模型

| 編號 | 威脅 | 主要控制 | 驗證 |
|---|---|---|---|
| T1 | 跨租戶混配或中繼資料外洩 | 複合 `tenant_id` 關聯；只回傳 3 個識別欄；`accept_initial` 在鎖下重驗 | P6、E2 |
| T2 | 權限擴散、破壞 Worker 隔離 | 遞移角色閉包、受保護物件零權限、`document_versions` 動態白名單、Postflight `aclexplode` | P1、P2 |
| T3 | 錯誤或惡意模型規格／manifest | 只接受部署設定；硬性 `hybrid_v1` + `active`；manifest 安全讀取 | U2、U5、P4 |
| T4 | 撤權後登錄（TOCTOU）、隊頭阻塞 | 五維預濾；Keyset 單調翻頁；`accept_initial` 鎖下重驗；單筆冷卻 | U4、P5、P7、P8 |
| T5 | 未完成或無授權快照的解析工作被登錄 | `completed` + `completion_hash` + `INNER JOIN accepted` | P3 |
| T6 | 模型切換引發全庫重登 | 有任一 grant 即排除；永不呼叫 `accept_rebuild` | P4 |
| T7 | SQL Injection、憑證外洩、`SET LOCAL` 失效、誤用共用設定 | bind 參數與靜態 plpgsql、固定 `search_path`；獨立設定、去識別化、安全 Engine 與連線期實證 | U2、U5、P2 |
| T8 | 無界查詢、無逾時等待、緊迴圈造成 DB 過載 | `p_limit ≤ 200`、雙層逾時、連線池上限、連續 `55P03` 退避、2×2 分支命中索引 | U4、P8 |
| T9 | Registrar 被入侵後越界呼叫發布或重建 | **已知接受風險**：位於 `agent_runtime` TCB 內，以 §1.2 補償控制縮小影響範圍 | 部署審查 |

---

## 7. 部署與接線（M2-05-3）

### 7.1 模組介面

`apps/api/src/vector_job_registrar.py`：

- `derive_initial_request_key(tenant_id, source_parse_job_id, model_spec_hash) -> UUID`
- `RegistrarConfig`（凍結 dataclass，URL 欄位不出現在 `repr`）／`load_registrar_config_from_env(environ=None)`
- `build_registrar_engine(config) -> Engine`
- `RegistrationBatchReport`（`batches_executed`、`candidates_fetched`、`accepted`、`replayed`、各類 skipped、`transient_errors`、`cooldown_skipped`、`early_backoff_triggered`）
- `VectorJobRegistrar(db_engine, config)`：`verify_ready()`、`run_once(stop_event)`、`run_forever(stop_event)`
- CLI：`python -m src.vector_job_registrar [--once]`；最外層攔截例外，去識別化後以非零碼退出。

### 7.2 環境變數

| 變數 | 必填 | 預設 | 語意 |
|---|---|---|---|
| `VECTOR_REGISTRAR_DATABASE_URL` | 是 | — | 專屬受限 LOGIN；未設、空字串或空白一律拒絕；不回退 `DATABASE_URL`；非本機連線建議 `sslmode=verify-full`，最低不得低於 `require` |
| `VECTOR_REGISTRAR_MODEL_SPEC_HASH` | 二擇一 | — | 64 位小寫 hex；`""` 視為未提供，純空白拒絕 |
| `VECTOR_REGISTRAR_MODEL_MANIFEST_PATH` | 二擇一 | — | 本機唯讀 manifest；與 hash 並存時必須一致；`""` 視為未提供，純空白拒絕 |
| `VECTOR_REGISTRAR_TENANT_ID` | 否 | 不設定＝全部有效租戶 | **鍵存在但為 `""` 或空白一律拒絕**（避免漏填時擴大為全租戶） |
| `VECTOR_REGISTRAR_POLL_INTERVAL_SECONDS` | 否 | 2.0 | 0.5..300；`""` 視為未提供，純空白拒絕 |
| `VECTOR_REGISTRAR_BATCH_SIZE` | 否 | 50 | 1..200；同上 |
| `VECTOR_REGISTRAR_MAX_BACKOFF_SECONDS` | 否 | 30.0 | 1..300；同上 |

### 7.3 Compose 與建角（DEC-6）

- **不動主 `docker-compose.yml`**：Compose 的變數插值早於 `profiles` 過濾，若把服務放在主檔，M1 CI 以 `.env.example` 執行 `docker compose config --quiet` 會失敗。
- 新增 `docker-compose.workers.yml` 的 `vector-registrar`：`profiles: ["workers"]`、`build: ./apps/api`、零 `ports`、`user: "65532:65532"`、只接專用的 `registrar-db` 網路（`internal: true` 加 `inhibit_ipv4`，成員只有 Registrar 與 agent-db；2026-12-08 W19 修訂，原為主檔的一般 bridge `internal`）、依賴 migrate 與 db health；環境變數只注入 `VECTOR_REGISTRAR_*` 與 `PYTHONDONTWRITEBYTECODE=1`，必填 URL 用 `${…:?}` 讓 Compose 層就 Fail-Closed，`TENANT_ID` 預設不注入。
- `.env.example` 只留空鍵（不含 `TENANT_ID`），不放任何憑證。
- 正式建角：`CREATE ROLE agent_vector_registrar LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`，再 `GRANT agent_runtime … WITH INHERIT TRUE, SET FALSE, ADMIN FALSE`（禁止使用 `CREATE ROLE … IN ROLE`：它固定建立 `SET TRUE` 的成員關係；0024 的啟動檢查不檢查這一點，部署時以 `pg_auth_members` 查核 `t|f|f`）。

---

## 8. 測試矩陣

全部實際執行、0 skipped，證據綁定最終程式快照。附錄 A 的實作檢核項目分別由下列案例覆蓋。

| 編號 | 範圍 | 驗收重點 | 工作包 |
|---|---|---|---|
| U1 | `request_key` | 固定測試向量；任一輸入改變則輸出改變；非法 hash 拒絕 | 1 |
| U2 | 安全 Engine 與設定邊界 | 附錄 A.2、A.3 全部項目 | 1 |
| U3 | 錯誤分類、退避、冷卻 | §4.2 表格逐列；`55P03` 計數規則；日誌不含 `str(exc)` | 2 |
| U4 | 停止訊號與 Keyset 狀態機 | §4.3；「49 筆冷卻 + 1 筆到期後再失敗」的錯峰批仍能翻頁；整批新失敗時提早停輪；下輪重置游標 | 2 |
| U5 | 環境變數、manifest、CLI、Compose | 附錄 A.3、A.4；預設 `docker compose config --quiet` 不含 registrar；workers override 缺變數時失敗、齊全時通過且符合 §7.3 | 1／3 |
| P1 | `0024` 升級 | 含既有存量資料升級成功；附錄 A.5 的 Preflight／Postflight；防重套；禁止降版 | 1 |
| P2 | 角色閉包矩陣與連線實證 | registrar 可呼叫兩支函式；§2.2 第 1、2 項會話前提逐項違規（`SET ROLE`、非 READ COMMITTED、`session_replication_role` 非 origin、缺 `accept_initial` EXECUTE、具高權屬性的 LOGIN、歸屬其他核心角色）與附錄 A.1 每類違規都遭 `42501`；`PUBLIC`／`agent_vector_worker`／index 角色遭拒；沒有 Schema `USAGE` 時不誤報；`verify_ready` 實證 | 1／2 |
| P3 | 候選過濾 | 非 completed 不入列；孤兒列排除；合法列登錄且 `issuer_name` 正確；2×2 四個分支結果正確；游標單邊 NULL 拋 `22023` | 1 |
| P4 | `hybrid_v1` 與模型切換 | 未登錄、retired、active `dense_v1` 都遭 `42501`；已有任一 grant 的版本不入列 | 2 |
| P5 | 五維撤權 | 任一維撤權後不入列，且不阻塞後方 | 2 |
| P6 | 跨租戶 | 限定單租戶時看不到其他租戶；偽造參數遭 `42501` | 2 |
| P7 | 冪等與復原 | 兩條 `replay` 路徑；TOCTOU 時跳過並冷卻；`22023`／`55000` 冷卻；commit-after-timeout 收斂 | 2 |
| P8 | 真實並行 | 雙 Registrar 執行後每個來源各只有 1 組資料、0 死鎖；外部鎖時 ≤3s 得到 `55P03`，後方照常登錄；錯峰批能翻頁；連續 3 筆時退避 | 2 |
| E1 | 全鏈 | 新測試檔：上傳 → 解析 → **產品 `run_once()`** → BGE-M3 → 發布 → Search／Ask 命中 | 3 |
| E2 | 多租戶全鏈與回歸 | 跨租戶零洩漏；`m2_04_d_pipeline.py` 原封不動且全過 | 3 |

---

## 9. 工作包與驗收

| 工作包 | 交付 | 驗收 |
|---|---|---|
| M2-05-0 | 本設計 v3.1、PLAN、審查歸檔 | 第 3 輪差異覆審 PASS（規則見審查歸檔 §7） |
| M2-05-1 | `0024`、Registrar 核心（設定、Engine、`verify_ready`、`request_key`、基礎 `run_once`） | U1、U2、U5（設定與 manifest）、P1、P2（基礎）、P3 |
| M2-05-2 | 完整錯誤分類、冷卻、Keyset 狀態機、停止流程與完整 PG 測試 | U3、U4、P2（完整）、P4～P8 |
| M2-05-3 | CLI、`docker-compose.workers.yml`、`.env.example`、新全鏈測試檔 | U5（CLI 與 Compose）、E1、E2；最終 Diff 由 `architect` 與 `security-reviewer` 審查 PASS；Gitleaks 通過 |
| M2-05-4 | 更新 CURRENT_STATE、PROGRESS、TEST_EVIDENCE、ACCEPTANCE；關閉 Known Issue | 使用者核准結案 |

## 10. 風險評分

- 命中強制條件：租戶隔離與授權（新增 `SECURITY DEFINER` 函式並授予 `agent_runtime`）；並行、冪等、復原與背景重試；Migration `0024`。
- 加分：Migration +2；初評 2 分，但已命中強制條件，**必須升級**。
- 審查：設計由 `architect`（狀態機、並行、Migration、測試覆蓋）與 `security-reviewer`（閉包、隔離、`hybrid_v1`、TCB、威脅模型）審查；實作後依最終 Diff 再做雙角色審查。依專案分工由 Codex `gpt-6.1-sol / high` 經 `hc` 執行；不可用時依全域備援規則改由 Claude 唯讀子代理執行，並標「同模型獨立審查（備援）」。

---

## 附錄 A：實作檢核清單（實作後驗收，不屬設計審查標的）

以下項目已在前兩輪審查中提出並由主管裁決納入，實作時**必須逐條落實**；原文以 v3（commit `465f8cc`）**全文**為準，摘要與原文有出入時以較嚴格者為準。它們在實作後由所列測試與最終 Diff 審查驗收；設計審查不再逐條審查實作寫法。

### A.1 受保護物件與角色閉包（P1、P2）

- **核心角色（10 個）**：`agent_runtime`、`agent_vector_worker`、`agent_vector_owner`、`agent_upload_owner`、`agent_auth_epoch_owner`、`agent_index_owner`、`agent_index_broker`、`agent_index_writer`、`agent_index_runtime`、`agent_publication_owner`。
- **閉包內每個角色禁止**：superuser、createrole、createdb、replication、bypassrls 屬性；`pg_read_all_data`、`pg_write_all_data`、`pg_execute_server_program`、`pg_read_server_files`、`pg_write_server_files` 的 MEMBER 或 SET；`admin_option`；`session_replication_role` 的 SET 或 ALTER SYSTEM。
- **Schema**：`vector_index`、`document_publication`、`public`、`upload_recovery` 不得有 `CREATE`；`index_worker`、`index_auth_grant`、`index_auth_epoch` 不得有 `USAGE` 或 `CREATE`。
- **零表層級與欄層級權限**：`vector_index` 全部 14 張表；`document_publication.{current_publications, hybrid_build_evidence}`；`public.{document_index_jobs, document_chunks, document_storage_keys}`；View `public.document_upload_retired_keys`；`index_auth_grant.accepted`；`upload_recovery.attempts`；`index_auth_epoch.history`；`index_worker` 全部 3 張表；序列 `index_auth_epoch.values_seq` 不得有 `USAGE`、`SELECT`、`UPDATE`。
- **`document_versions` 白名單**：`tenant_id`、`document_id`、`version`、`storage_status`、`indexing_status`；以 `pg_attribute`（`attnum > 0 AND NOT attisdropped`）動態取得白名單以外的欄位。

### A.2 安全 Engine 與 `verify_ready`（U2、P2）

- 建立參數：`echo=False`、`echo_pool=False`、`hide_parameters=True`、`isolation_level="READ COMMITTED"`、`pool_size=2`、`max_overflow=2`、`pool_pre_ping=True`、`connect_args={"connect_timeout":5,"options":"-c lock_timeout=2000ms -c statement_timeout=5000ms"}`；建立失敗時以 `from None` 截斷例外鏈。
- `_assert_safe_engine`（v3 L83-97），在建構時、啟動探活時、每次巡檢前都要執行：
  - 先以 `base_engine = getattr(db_engine, "engine", db_engine)` 取得底層 Engine（相容 OptionEngine）。
  - 斷言 `base_engine.echo is False`、`pool.echo` 為假，以及 `hide_parameters is True`。SQLAlchemy 2.x 的 `echo_pool` 實際存在 `engine.pool.echo`。
  - 隔離等級同時檢查兩處：`db_engine.get_execution_options().get("isolation_level")`，以及 `create_engine(isolation_level=…)` 實際存放的 `dialect._on_connect_isolation_level`。兩處都不得是 AUTOCOMMIT；只要有設定值，就不得是 READ COMMITTED 以外的等級；且至少一處必須明確設為 READ COMMITTED。
  - `sqlalchemy.engine`、`sqlalchemy.engine.Engine`、`sqlalchemy.pool`、`base_engine.logger`、`base_engine.pool.logger` 都不得開啟 DEBUG。
- `verify_ready`：在 `engine.begin()` 內實證 `transaction_isolation = read committed`、DBAPI `autocommit` 為 False、`in_transaction()` 為真，且 `SET LOCAL lock_timeout='2000ms'` 後 `SHOW` 回傳 `'2s'`；再試呼叫 `list_initial_candidates`。

### A.3 設定與去識別化（U2、U5）

- `RegistrarConfig.database_url` 使用 `field(repr=False)`；URL 無效時的例外訊息不得含原值；日誌禁止 `str(exc)`；`main()` 最外層攔截所有非 `SystemExit` 例外（`KeyboardInterrupt` 正常結束），記錄 `CRITICAL` 後以非零碼退出，不印 traceback。
- 空字串與空白的語意依 §7.2。

### A.4 Manifest 安全讀取（U5）

- POSIX：`O_RDONLY|O_NOFOLLOW|O_CLOEXEC`，以 `fstat` 確認 `S_ISREG` 且 ≤64 KiB；最多讀 65537 bytes 雙重確認。
- Windows：`lstat` 拒絕符號連結與 `FILE_ATTRIBUTE_REPARSE_POINT`，開檔後 `fstat` 複驗 `S_ISREG`、檔案 ≤64 KiB，且 `(st_dev, st_ino)` 與 `lstat` 一致。
- 兩個平台在驗證失敗或例外時都必須 `os.close(fd)`；解析 JSON 時拒絕 `NaN` 與 `Infinity`；頂層必須是 dict；整數欄位用 `type(v) is int` 檢查，字串欄位用 `type(v) is str` 檢查；`profile_version` 必須是 `"hybrid_v1"`。

### A.5 `0024` Preflight／Postflight 逐項（P1）

- 順序：`SET LOCAL search_path = pg_catalog, public, pg_temp` → `lock_timeout='2000ms'` 與 `statement_timeout='10000ms'` → `pg_advisory_xact_lock(1201201)` → `LOCK TABLE public.document_index_jobs, index_auth_grant.accepted, vector_index.model_registry, vector_index.grants IN ACCESS EXCLUSIVE MODE NOWAIT` → `DO` 檢查 → 建索引前 `statement_timeout='60000ms'`，建完恢復 `'5000ms'` → 建函式與授權 → Postflight。
- Preflight：`READ COMMITTED`、`session_replication_role = origin`、`current_user` 為 superuser、無 `pg_prepared_xacts`、無其他 client backend；`current_user` 與 `agent_vector_owner` 都沒有 `pg_default_acl`；10 個核心角色都存在、都是 NOLOGIN、無高權屬性且兩兩不得有 MEMBER 或 SET 關係；非 superuser 不得持有 5 個預定義高權角色；前置物件存在（含 `model_registry.profile_version` 欄與 retired View）；函式或 3 個索引任一已存在就中止。
- Postflight：函式只有一個多載且簽名正確；`proowner`、`prosecdef`、`proconfig` 正確；`aclexplode` 白名單（除 owner 外只允許 `grantee = agent_runtime AND grantor = proowner AND privilege_type = 'EXECUTE' AND NOT is_grantable`）；`agent_runtime` 可執行，`PUBLIC` 與 `agent_vector_worker` 不可；3 個索引 `indisvalid AND indisready`；`pg_default_acl` 複驗；A.1 零權限閉包全部複驗；`agent_vector_owner` 對 `vector_index` 沒有 `CREATE`。
