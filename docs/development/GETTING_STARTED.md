# M1 開發環境啟動與驗證

> M1-01 已於 2026-11-12 在 Windows Docker Desktop 執行基礎環境驗證。實際指令與結果見 [驗證紀錄](M1-01-VERIFICATION.md)；完整 M1 與後續里程碑尚未驗收。

## 環境需求

- Docker Engine 與 Docker Compose Plugin（組合服務工具）
- 可用的 Docker Build 網路（首次下載映像檔與套件）
- 本機測試可使用 WSL2（Windows Linux 子系統）

## 啟動

```bash
git clone https://github.com/kuangltw/enterprise-ai-operations-agent.git
cd enterprise-ai-operations-agent
cp .env.example .env
# 編輯 .env，替換所有 change- 開頭的密碼；.env 已由 Git 忽略
docker compose run --rm agent-migrate
# 進入此專案的本機資料庫，使用 .env 所填的管理員與資料庫名稱。
docker compose exec agent-db psql -U agent_app -d agent_ops
# 在 psql 中執行下列三行，再把登入密碼填入 AGENT_RUNTIME_DATABASE_URL。
# CREATE ROLE agent_api LOGIN IN ROLE agent_runtime;
# \password agent_api
# \q
docker compose up --build -d
docker compose ps
```

預設服務：
- React 前端：`http://127.0.0.1:5173`（登入、選擇租戶、營運助理）
- FastAPI：`http://127.0.0.1:8000/docs`（Swagger API 文件）
- FastAPI Liveness（存活檢查）：`http://127.0.0.1:8000/health/live`
- FastAPI Readiness（就緒檢查）：`http://127.0.0.1:8000/health/ready`
- ASP.NET Core Liveness：`http://127.0.0.1:8080/health/live`
- ASP.NET Core Readiness：`http://127.0.0.1:8080/health/ready`

PostgreSQL（兩個實例）、Redis、Qdrant、MinIO 預設只在 Compose 內部網路提供服務。資料庫使用獨立 Volume（資料卷）。

API 以獨立的 `AGENT_RUNTIME_DATABASE_URL` 登入。首次布建使用上述步驟，若名稱與預設不同，調整指令及連線字串對應的名稱，密碼中的 URI 特殊字元須編碼。已有 0011 資料的環境須先依 [換鍵 ADR](../architecture/ADR-M2-01-KEY-ROTATION.md) 完成清退與換憑證，再啟用上傳。

## 啟用向量工作登錄器（M2-05 Registrar）

Registrar 會掃描「解析完成、還沒有向量工作」的文件版本並自動登錄，定義在獨立的 `docker-compose.workers.yml`（`workers` profile）。它只接專用的 `registrar-db` 網路（`internal: true` 加 `inhibit_ipv4`），只連得到 agent-db。設計見 [M2-05-DESIGN](M2-05-DESIGN.md)。

1. 先完成上方「啟動」中的 `agent-migrate`，資料庫版本需為 `0028_vector_candidate_queue_scan`（較舊的版本在資料量大時會逾時，見第 7 點）。
2. 以資料庫管理員帳號（`.env` 的 `AGENT_DB_USER`）建立專屬受限登入。屬性必須照設計文件，**不得使用 `CREATE ROLE … IN ROLE agent_runtime`**：它固定建立 `SET TRUE` 的成員關係，Registrar 因此可以 `SET ROLE agent_runtime`，違反設計。**Registrar 的啟動檢查不會擋下這種錯誤設定**（0024 只檢查連線當下是否已執行 `SET ROLE`），所以務必照下列 SQL 建立，並以下方的查核 SQL 確認。

   ```sql
   CREATE ROLE agent_vector_registrar LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
   \password agent_vector_registrar
   GRANT agent_runtime TO agent_vector_registrar WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
   ```

   查核成員選項，結果必須是 `t|f|f`（inherit、set、admin）：

   ```sql
   SELECT inherit_option, set_option, admin_option FROM pg_auth_members
   WHERE roleid = 'agent_runtime'::regrole AND member = 'agent_vector_registrar'::regrole;
   ```

3. 以同一個管理員帳號取得 `hybrid_v1` 的模型規格雜湊（公開識別值，不是機密）。`vector_index.model_registry` 只授權給 `agent_vector_owner`，一般登入讀不到：

   ```sql
   SELECT model_spec_hash FROM vector_index.model_registry
   WHERE profile_version = 'hybrid_v1' AND state = 'active';
   ```

4. 在 `.env` 設定 `VECTOR_REGISTRAR_DATABASE_URL`（以 `agent_vector_registrar` 登入，不得共用 API 或 migrate 的連線字串）與 `VECTOR_REGISTRAR_MODEL_SPEC_HASH`。其他 `VECTOR_REGISTRAR_*` 可以留空，使用預設值。
5. 啟動並確認：

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.workers.yml --profile workers up -d --build
   docker compose -f docker-compose.yml -f docker-compose.workers.yml --profile workers ps vector-registrar
   ```

   Registrar 遇到設定錯誤或權限不符時，會以非零碼退出，而且刻意不自動重啟（Fail-Closed）。如果狀態是 `exited`，查看 `logs vector-registrar` 的 `stage=` 與 `sqlstate=`。
6. **選用：限定單一租戶。** 預設處理全部有效租戶。只有需要限定時，才加上 `-f docker-compose.workers.tenant.yml`，並設定 `VECTOR_REGISTRAR_TENANT_ID`。加了這個檔案卻沒設定時，Compose 會直接失敗。
7. **啟用前與啟用後都要查核「授權已失效的待登錄列數」。** 待登錄量本身已不是限制（Migration 0028，實測 100 萬筆待登錄時取一頁約 7～9 ms）。限制改為佇列中**授權已失效**的列：成員、使用者、租戶、文件或文件存取清單任一筆資料被更新時（例如變更成員角色——改成相同角色也算、移除或停用成員、發布同一文件的其他版本），相關的已上傳未登錄工作就會失效（發布造成失效是依程式路徑推論，尚未實測）。失效的工作不會被登錄，也不會自動離開佇列，Registrar 每次輪詢都要走過它們。[說明](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)
   - **門檻**（開發機、熱快取、失效原因為成員世代不符的實測，每列約 0.1 ms）：全佇列失效列 **1 萬筆為警戒值**（每次輪詢約 1 秒）、**2 萬筆為上限**（約 2 秒）。實測 5 萬筆時 5.3～6.2 秒，已超過 5 秒逾時。
   - **這是持續的負擔**：沒有新文件時 Registrar 仍每 2 秒輪詢一次，每次都走過全部失效列。1 萬筆約長期占用三分之一個資料庫 CPU 核心，2 萬筆約半個核心。
   - **其他失效原因更慢**：量測的失效原因在授權檢查中段就結束（每列 18～21 頁）。檢查走到最後才失敗的原因（例如儲存鍵或上傳紀錄狀態）每列成本接近合法列（約 40 頁、0.14～0.18 ms），估計 2 萬筆約 3～3.6 秒，仍低於逾時但餘裕較小；冷快取會更慢。正式主機須重新量測，並加量一種檢查走到最後才失敗的原因。
   - **症狀**：日誌持續出現 `scan_failed … sqlstate=57014`，登錄停止且不會自行恢復。全庫模式下任一租戶的失效列會影響所有租戶；限定租戶模式只受該租戶影響。
   - **查核時機**：啟用前；啟用後每週一次；大量成員異動或 Registrar 停機之後。
   - **快速查核**（Registrar 正常運作且已追上進度時，停留超過 10 分鐘的列幾乎都是失效列）：`SELECT count(*) FROM vector_index.initial_candidate_queue WHERE parse_created_at < now() - interval '10 minutes';`
   - **精確查核**（唯讀，由資料庫管理員執行；條件與函式的授權檢查相同。佇列很大時較慢，請在離峰執行並自行設定 `statement_timeout`）：

   ```sql
   SELECT q.tenant_id, count(*) AS invalid_rows
   FROM vector_index.initial_candidate_queue q
   WHERE NOT EXISTS (
         SELECT 1
         FROM public.document_index_jobs dij
         JOIN index_auth_grant.accepted ag
           ON (ag.tenant_id, ag.job_id, ag.version_id) = (dij.tenant_id, dij.id, dij.document_version_id)
         JOIN public.users u ON u.id = ag.actor_id AND u.status = 'active' AND u.auth_epoch = ag.user_epoch
         JOIN public.tenants tn ON tn.id = dij.tenant_id AND tn.status = 'active' AND tn.auth_epoch = ag.tenant_epoch
         JOIN public.memberships m ON (m.tenant_id, m.user_id) = (dij.tenant_id, ag.actor_id)
          AND m.role IN ('admin', 'manager', 'staff') AND m.auth_epoch = ag.membership_epoch
         JOIN public.documents d ON (d.tenant_id, d.id, d.owner_id, d.status) = (dij.tenant_id, ag.document_id, ag.actor_id, 'active')
          AND d.auth_epoch = ag.document_epoch
         JOIN public.document_user_acl dua ON (dua.tenant_id, dua.document_id, dua.user_id) = (dij.tenant_id, ag.document_id, ag.actor_id)
          AND dua.auth_epoch = ag.acl_epoch
         JOIN public.document_versions dv ON (dv.tenant_id, dv.document_id, dv.id) = (dij.tenant_id, ag.document_id, ag.version_id)
          AND dv.recovery_managed AND dv.storage_status = 'stored'
          AND (dv.storage_namespace, dv.active_storage_key, dv.storage_generation) = (ag.namespace, ag.storage_key, ag.generation)
         WHERE (dij.tenant_id, dij.id, dij.created_at) = (q.tenant_id, q.source_parse_job_id, q.parse_created_at)
           AND dij.status = 'completed' AND dij.completion_hash IS NOT NULL
           AND EXISTS (SELECT 1 FROM public.document_storage_keys dsk
             WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
                 = (ag.namespace, ag.storage_key, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, 'live'))
           AND EXISTS (SELECT 1 FROM upload_recovery.attempts ura
             WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id, ura.generation, ura.storage_key, ura.actor_id, ura.state)
                 = (ag.attempt_id, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, ag.storage_key, ag.actor_id, 'stored'))
           AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                           WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)
   )
   GROUP BY q.tenant_id ORDER BY invalid_rows DESC;
   ```

   - **超過門檻時**：目前沒有自動清除，也沒有受支援的手動清除程序。可先調高輪詢間隔（`VECTOR_REGISTRAR_POLL_INTERVAL_SECONDS`，0.5～300 秒）降低持續負擔，但單次掃描超過 5 秒時無效；或改用限定租戶的 Registrar（第 6 點）優先恢復一個未受影響的租戶（一個 Registrar 只服務一個租戶；同時執行多個 Registrar 未經驗證）。清除機制為待決定的提案（[W5-0025 設計](W5-0025-DESIGN.md) 提案 P1）。
8. **升級 0025 失敗於鎖定時可直接重試。** Migration 0025 以 `LOCK TABLE … NOWAIT` 鎖表，autovacuum 正在處理相關資料表時會以 `LockNotAvailable` 立即失敗；整個 Migration 會回復，不留殘餘。大量寫入後先等 autovacuum 結束（或手動 `VACUUM ANALYZE`）再升級。回填 100 萬筆時約持有鎖 5 秒。
9. 部署到新的主機或 Engine 版本時，以 `RUN_M2_05_COMPOSE_TESTS=1`、`RUN_M2_05_COMPOSE_RUNTIME_TESTS=1` 重跑 `apps/api/tests/test_m2_05_cli_compose.py`，確認網路隔離仍然成立（W19）。

## 啟用營運助理（M3 Agent Worker）

Worker 與本機模型定義在獨立的 `docker-compose.agent.yml`。**此 Compose 可使用 ERP 分析；SOP 問題需要 Qdrant Token Broker 與查詢向量模型，目前會回覆「知識庫暫時無法使用」。**

1. **升級前檢查 ERP 既有資料。** 新 Migration 會加上約束，違規時停止升級，不會自動修改資料。以下查詢都應沒有結果：

   ```sql
   SELECT * FROM erp_inventory WHERE "OnHand" < 0 OR "Reserved" < 0 OR "Reserved" > "OnHand";
   SELECT "Id", "Sku" FROM erp_products WHERE "Sku" !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$';
   ```

2. 執行 `docker compose run --rm agent-migrate`，資料庫版本需為 `0028_vector_candidate_queue_scan`（Worker 相關的是 `0027_agent_worker_privilege`）。升級時不得有其他資料庫連線。

   由 0026 升級時，若既有 Worker 登入屬於 `agent_runtime`，須先執行 `REVOKE agent_runtime FROM agent_worker;` 並關閉該連線，否則升級會中止。
3. 以資料庫管理員建立 Worker 專用登入，不得與 API 共用，也不得使用 `IN ROLE`：

   ```sql
   CREATE ROLE agent_worker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
   \password agent_worker
   GRANT agent_run_worker TO agent_worker WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
   ```

   Worker 登入只能屬於 `agent_run_worker`；具有其他角色、直接授權或物件時，Worker 會拒絕啟動。若需限制 `CONNECT`，請授給 `agent_run_worker` 角色，不要直接授給登入。除 `CONNECT` 外，不要再授予此角色任何權限；多出資料表、欄位、函式或 `CREATE` 權限時，Worker 同樣拒絕啟動。

   授權給 `PUBLIC` 也算在內，因此擴充套件可能使 Worker 拒絕啟動，錯誤訊息會列出物件名稱。標準部署不需要任何擴充套件；若要安裝，請放在獨立 Schema 且不要給 `PUBLIC` 該 Schema 的 `USAGE`。`pg_stat_statements` 等含有公開檢視的套件，另須撤銷 `PUBLIC` 對檢視的權限。

4. 在 `.env` 設定 `AGENT_WORKER_DATABASE_URL`、`ERP_SERVICE_SIGNING_KEY`（至少 32 位元組的隨機值，不得與 `JWT_SIGNING_KEY` 相同）、`OLLAMA_MODEL` 與 `OLLAMA_MODEL_DIGEST`。
5. 把模型載入資料卷。`ollama` 服務不能連外，因此使用可連外的暫時容器：

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.agent.yml create ollama
   docker run -d --rm --name ollama-pull -v enterprise-ai-operations-agent_ollama_models:/root/.ollama ollama/ollama:0.32.14
   docker exec ollama-pull ollama pull qwen3.5:latest
   docker stop ollama-pull
   ```

6. 啟動，並選擇是否建立合成資料：

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.agent.yml up -d --build
   docker compose run --rm demo-erp seed-demo   # 只能用於空的 Demo ERP 資料庫
   ```

7. 以 `python -m src.register_warehouse` 把 ERP 的倉庫代碼登錄到租戶（合成資料為 `WH-001`、`WH-002`），再由租戶管理者授權給成員。登入前端並選擇租戶，即可使用「營運助理」。

`agent-worker` 遇到設定或權限錯誤時最多重試 5 次；Docker 重新啟動後不會自動拉起，請重新執行上述 `up` 指令。

沒有顯示卡時，模型可能超過時限，問題會以「AI 模型暫時無法使用」失敗。

## 驗證 Migration

```bash
docker compose logs agent-migrate
docker compose logs demo-erp
docker compose exec agent-db psql -U "${AGENT_DB_USER}" -d "${AGENT_DB_NAME}" -c '\dt'
docker compose exec erp-db psql -U "${ERP_DB_USER}" -d "${ERP_DB_NAME}" -c '\dt'
```

注意：`docker compose exec` 指令中的變數需由目前 Shell 提供；執行前可先 `set -a; source .env; set +a` 匯出，或改用具體的本機測試帳號與資料庫名稱。

預期 Agent DB 含 `tenants`、`users`、`memberships`、`alembic_version`；ERP DB 含 `erp_products`、`erp_warehouses`、`erp_inventory`、`__EFMigrationsHistory`。

## M1-01 已執行驗證

2026-11-12 已從本專案尚無 Compose Volume 的狀態執行 `docker compose config --quiet`、`docker compose build` 與 `docker compose up -d`。Alembic 套用 `0001_identity`，EF Core 套用 `202611120001_InitialErp`；重跑 Migration 後版本維持不變。FastAPI 與 Demo ERP 的 `/health/live`、`/health/ready` 均回應 HTTP 200。Python 測試為 3 passed；C# Release Build 為 0 警告、0 錯誤；React 由 Docker Build 完成 TypeScript 與 Vite 建置。EF Core `has-pending-model-changes` 回報沒有未記錄的模型變動。詳見 [可查證的指令與結果](M1-01-VERIFICATION.md)。

## 關閉及清除

```bash
docker compose down
# 以下指令會永久刪除本機 Volume 及資料，請確認後使用
docker compose down -v
```

## 已知限制與 M1 待辦

- 目前提供健康檢查、登入、目前使用者、登出及本人可存取的租戶讀取端點；租戶 admin 可建立新 User 與非 admin Membership，並變更或撤銷這些成員的角色與資格。使用前須在本機 `.env` 設定至少 32 bytes 的隨機 `JWT_SIGNING_KEY`。未設定或仍為 `change-` 範例值時，登入會回傳 503。首次建立管理員與租戶可在空白資料庫執行 `docker compose run --rm --no-deps agent-migrate python -m src.bootstrap_identity`，依終端機提示輸入 Email、租戶名稱與密碼；密碼不應放在指令參數。資料庫已有 User 或 Tenant 時此指令會拒絕重做。公開註冊、完整 RBAC（角色式存取控制）及新 Tenant 寫入 API 仍未實作。
- 全域 User 停權僅供有 Agent 資料庫操作權限者執行：`docker compose run --rm --no-deps agent-migrate python -m src.disable_user`。依提示輸入 Email 並確認；指令會在同筆交易停權 User 及撤銷其所有 Session。租戶 admin API 僅能撤銷其租戶 Membership，無法停用全域帳號。執行前應依組織的操作程序核對身分與影響範圍。
- 新租戶僅供有 Agent 資料庫操作權限者建立：`docker compose run --rm --no-deps agent-migrate python -m src.create_tenant`。依提示輸入租戶名稱、**既有且啟用**的管理員 User Email，再輸入 `CREATE` 確認。租戶與首位 admin Membership 在同筆交易建立；不接受停權帳號。租戶 admin 無權透過 API 自行建立新租戶。
- 登錄倉庫代碼僅供資料庫操作員執行：`docker compose run --rm --no-deps agent-migrate python -m src.register_warehouse`。操作員須先在 ERP 核對倉庫代碼及實際租戶歸屬，再輸入啟用租戶 ID、代碼及 `REGISTER` 確認。資料庫會拒絕同一代碼登錄至其他租戶；此指令本身無法跨資料庫驗證 ERP 資料，禁止把未核實的代碼當成已授權倉庫。
- C# Demo ERP 提供庫存、銷售、未到貨與補貨資料的唯讀內部 API；採購寫入留待 M4。
- EF Core 的啟動自動 Migration 只用於本機 Demo；正式環境改以專用部署 Job 執行。
- React 前端已提供登入、登出、租戶選擇及受保護工作區入口；API 透過同源 Nginx `/api/` 代理呼叫。JWT 只保留在頁面記憶體，重新整理需重新登入。營運助理可查詢與分析；採購核准與執行監控仍標示規劃中。
- 跨服務 Contract Test（契約測試）、完整身分驗證驗收、租戶隔離與安全測試仍未執行；GitHub Actions CI 尚未在遠端執行驗證。
