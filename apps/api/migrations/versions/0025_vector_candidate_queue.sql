-- W5-0025 0025：以待登錄佇列驅動 vector_index.list_initial_candidates，成本不再隨已登錄的 completed 存量成長。
--
-- 設計理由（詳見 docs/development/W5-0025-DESIGN.md v4）：
--   * 0024 每次輪詢都從最舊的 completed 工作掃起，再以 NOT EXISTS grants 排除已登錄者，成本為 O(completed 總量)
--     （W5 量測：10 萬筆約 1.6 秒，約 31 萬筆碰到 5 秒 statement_timeout）。
--   * 新表 vector_index.initial_candidate_queue 只存「completed 且尚無任何 grant」的工作識別欄位：
--     工作變成 completed 時由觸發器入列，建立任何 grant 時由觸發器出列；查詢改由佇列驅動。
--   * 佇列只是提示，不是授權來源：函式仍保留 0024 的全部授權 JOIN、epoch 條件與防禦性 NOT EXISTS grants，
--     權威檢查仍由 accept_initial 在鎖序下處理。成本模型為 O(待處理＋授權已失效而不會登錄的工作)。
--   * 沿用 0018–0024 的排空維護視窗單交易模式；downgrade 由 .py 以例外禁止。

-- ========== Preflight ==========
SET LOCAL search_path = pg_catalog, public, pg_temp;
-- 逾時必須先於取得全域維護鎖與 LOCK TABLE，避免維護視窗準備階段無上限等待。
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '10000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.document_index_jobs, index_auth_grant.accepted,
  vector_index.model_registry, vector_index.grants
  IN ACCESS EXCLUSIVE MODE NOWAIT;

DO $$ BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_prepared_xacts)
     OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()) THEN
    RAISE EXCEPTION '0025 維護窗口前置條件不符（隔離等級、replication role、superuser、prepared xact 或其他連線）';
  END IF;

  -- default ACL 會讓新建物件在建立當下就帶有未審查的授權，必須在建函式前排除。
  IF EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole)) THEN
    RAISE EXCEPTION '0025 前置條件不符：current_user 或 agent_vector_owner 存在 pg_default_acl';
  END IF;

  IF (SELECT count(*) FROM pg_roles WHERE rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')) <> 10
     OR EXISTS (SELECT FROM pg_roles WHERE rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')
       AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls))
     OR EXISTS (SELECT FROM pg_roles r1 JOIN pg_roles r2 ON r1.oid <> r2.oid
       WHERE r1.rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner') AND r2.rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')
         AND (pg_has_role(r1.oid, r2.oid, 'MEMBER') OR pg_has_role(r1.oid, r2.oid, 'SET'))) THEN
    RAISE EXCEPTION '0025 前置條件不符：10 個核心角色缺漏、屬性不符或存在交叉歸屬';
  END IF;

  IF EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
       AND (pg_has_role(r.oid, current_user::regrole, 'MEMBER') OR pg_has_role(r.oid, current_user::regrole, 'SET')))
     OR EXISTS (SELECT FROM pg_roles r JOIN pg_roles p ON p.rolname IN ('pg_read_all_data', 'pg_write_all_data', 'pg_execute_server_program', 'pg_read_server_files', 'pg_write_server_files') AND p.oid <> r.oid
       WHERE NOT r.rolsuper AND (pg_has_role(r.oid, p.oid, 'MEMBER') OR pg_has_role(r.oid, p.oid, 'SET'))) THEN
    RAISE EXCEPTION '0025 前置條件不符：非 superuser 角色持有高權角色或可轉為 current_user';
  END IF;

  -- 防重套：不使用 IF NOT EXISTS，已存在即視為版本漂移而中止。必須排在「0024 已套用」檢查之前：
  -- 0025 套用後兩個 0024 局部索引已刪除，若順序相反，重套會被誤報為「0024 尚未套用」。
  IF to_regclass('vector_index.initial_candidate_queue') IS NOT NULL
     OR EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'vector_index' AND p.proname IN ('enqueue_initial_candidate', 'dequeue_initial_candidate')) THEN
    RAISE EXCEPTION '0025 防重套：待登錄佇列或其觸發函式已存在';
  END IF;

  -- 0024 必須已套用：本 Migration 重建 0024 的函式並刪除其兩個局部索引。
  IF to_regprocedure('vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)') IS NULL
     OR to_regclass('public.idx_document_index_jobs_completed_created') IS NULL
     OR to_regclass('public.idx_document_index_jobs_tenant_completed_created') IS NULL
     OR to_regclass('vector_index.idx_vector_grants_tenant_source_job') IS NULL
     OR to_regprocedure('vector_index.accept_initial(uuid,uuid,text,uuid)') IS NULL THEN
    RAISE EXCEPTION '0025 前置條件不符：缺少必要物件或 0024 尚未套用';
  END IF;

  -- 受保護清單在建表前只能斷言 0024 的 26 筆（佇列表尚未建立）。
  IF (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      JOIN (VALUES
         ('vector_index', 'grants'),
         ('vector_index', 'jobs'),
         ('vector_index', 'admission'),
         ('vector_index', 'worker_login_identities'),
         ('vector_index', 'worker_bindings'),
         ('vector_index', 'builds'),
         ('vector_index', 'leases'),
         ('vector_index', 'execution_blocks'),
         ('vector_index', 'stage_permits'),
         ('vector_index', 'manifests'),
         ('vector_index', 'manifest_chunks'),
         ('vector_index', 'model_registry'),
         ('vector_index', 'operations'),
         ('vector_index', 'candidate_heads'),
         ('document_publication', 'current_publications'),
         ('document_publication', 'hybrid_build_evidence'),
         ('public', 'document_index_jobs'),
         ('public', 'document_chunks'),
         ('public', 'document_storage_keys'),
         ('public', 'document_upload_retired_keys'),
         ('index_auth_grant', 'accepted'),
         ('upload_recovery', 'attempts'),
         ('index_auth_epoch', 'history'),
         ('index_worker', 'broker_bindings'),
         ('index_worker', 'broker_login_identities'),
         ('index_worker', 'stage_permits')
      ) AS pt(nsp, rel) ON (pt.nsp, pt.rel) = (n.nspname, c.relname)) <> 26 THEN
    RAISE EXCEPTION '0025 前置條件不符：0024 受保護物件解析數量不符（物件改名或遺失）';
  END IF;
END $$;

-- ========== 結構 ==========
-- 維護視窗已排空其他連線並鎖表，放寬逾時只為百萬筆回填與建索引不誤超時；建完立即恢復。
-- 回填耗時記錄於 TEST_EVIDENCE（W5-0025）。
SET LOCAL statement_timeout = '600000ms';

DROP FUNCTION vector_index.list_initial_candidates(text, integer, uuid, timestamptz, uuid);
-- 0024 的兩個 completed 局部索引只供舊版全表掃描使用；新函式由佇列驅動，留著只增加熱表寫入成本。
-- idx_vector_grants_tenant_source_job 保留：防禦性 NOT EXISTS 與出列觸發器使用。
DROP INDEX public.idx_document_index_jobs_completed_created;
DROP INDEX public.idx_document_index_jobs_tenant_completed_created;

-- 只存識別欄位（不含儲存鍵、actor 或內容）。parse_created_at 是 document_index_jobs.created_at 的副本，
-- 供佇列索引排序；查詢以 JOIN 等式保證與原表一致。
CREATE TABLE vector_index.initial_candidate_queue (
  tenant_id uuid NOT NULL,
  source_parse_job_id uuid NOT NULL,
  parse_created_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id, source_parse_job_id)
);

-- 回填：completed 且尚無任何 grant 的工作。不加 model hash 條件，與 0024 的 NOT EXISTS 一致（DEC-2）。
-- 視窗已排空並鎖表，回填與下方觸發器建立之間沒有遺漏或重複窗口。先回填再建次要索引以縮短時間。
INSERT INTO vector_index.initial_candidate_queue (tenant_id, source_parse_job_id, parse_created_at)
SELECT dij.tenant_id, dij.id, dij.created_at
FROM public.document_index_jobs dij
WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                  WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id);

-- 對應 2x2 分支：全庫（分支 1、2）與單租戶（分支 3、4）的有序掃描。
CREATE INDEX idx_initial_candidate_queue_created
  ON vector_index.initial_candidate_queue (parse_created_at, source_parse_job_id);
CREATE INDEX idx_initial_candidate_queue_tenant_created
  ON vector_index.initial_candidate_queue (tenant_id, parse_created_at, source_parse_job_id);

ALTER TABLE vector_index.initial_candidate_queue OWNER TO agent_vector_owner;
REVOKE ALL ON TABLE vector_index.initial_candidate_queue FROM PUBLIC;

-- ========== 觸發器 ==========
-- 觸發函式只含固定的 INSERT／DELETE，表名完全限定、search_path 固定；以擁有者身分寫入佇列，
-- 呼叫端（0015 finish()、0018／0021 accept_internal）不需要也不得取得佇列權限。
CREATE FUNCTION vector_index.enqueue_initial_candidate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  INSERT INTO vector_index.initial_candidate_queue (tenant_id, source_parse_job_id, parse_created_at)
  VALUES (NEW.tenant_id, NEW.id, NEW.created_at)
  ON CONFLICT DO NOTHING;
  RETURN NULL;
END $$;

-- 出列不限 kind、不限 model hash：0024 的 NOT EXISTS grants 也不分；若只認 initial，
-- 只有 rebuild grant 的工作會永遠留在佇列（防禦性 NOT EXISTS 會擋住回傳，但每次輪詢都要重掃）。
CREATE FUNCTION vector_index.dequeue_initial_candidate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  DELETE FROM vector_index.initial_candidate_queue
  WHERE tenant_id = NEW.tenant_id AND source_parse_job_id = NEW.source_parse_job_id;
  RETURN NULL;
END $$;

ALTER FUNCTION vector_index.enqueue_initial_candidate() OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.dequeue_initial_candidate() OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.enqueue_initial_candidate() FROM PUBLIC;
REVOKE ALL ON FUNCTION vector_index.dequeue_initial_candidate() FROM PUBLIC;

-- 產線唯一的完成路徑是 0015 finish() 的 UPDATE；條件寫在 WHEN，非完成的狀態更新不呼叫函式。
-- completed 必有 completion_hash（0015 ck_index_job_lease），因此 WHEN 不需另加雜湊條件。
CREATE TRIGGER enqueue_initial_candidate_on_completion
  AFTER UPDATE OF status ON public.document_index_jobs
  FOR EACH ROW WHEN (NEW.status = 'completed' AND OLD.status IS DISTINCT FROM 'completed')
  EXECUTE FUNCTION vector_index.enqueue_initial_candidate();
CREATE TRIGGER dequeue_initial_candidate_on_grant
  AFTER INSERT ON vector_index.grants
  FOR EACH ROW EXECUTE FUNCTION vector_index.dequeue_initial_candidate();
-- 沿用 0017 保護觸發器的慣例：session_replication_role=replica 時也必須觸發。
ALTER TABLE public.document_index_jobs ENABLE ALWAYS TRIGGER enqueue_initial_candidate_on_completion;
ALTER TABLE vector_index.grants ENABLE ALWAYS TRIGGER dequeue_initial_candidate_on_grant;

SET LOCAL statement_timeout = '5000ms';

-- ========== 候選查詢函式 ==========
-- 不變條件：
--   * 只讀、不取任何列鎖，只取共享 advisory lock 1201201 與維護視窗序列化；
--   * 只回傳 (tenant_id, source_parse_job_id, parse_created_at)，不外洩儲存鍵、actor、文件或內容；
--   * 結果僅為提示，不是授權線性化點：五維 epoch、唯一性與 admission 收據一律由後續
--     accept_initial 在共同鎖序下權威處理；
--   * NOT EXISTS grants 刻意不以 model hash 限定（DEC-2：模型切換不重登）；0025 起由佇列驅動，
--     NOT EXISTS 保留為防禦（佇列多出的列不會被回傳）；
--   * ORDER BY 與游標一律用佇列欄位 (parse_created_at, source_parse_job_id)：改用 dij.created_at 時
--     無法走佇列索引的有序掃描，LIMIT 無法提早結束，成本會回到 O(佇列)；
--   * 靜態 plpgsql、無 EXECUTE 動態 SQL；2x2 分支皆無 OR，避免 generic plan 放棄佇列索引的有序掃描；
--   * 函式內的 SET LOCAL statement_timeout 對「當次呼叫」不生效（逾時在語句開始時就已決定），
--     只影響同交易之後的語句；實際上限來自呼叫端：連線層 options（-c statement_timeout=…）或
--     交易開頭的 SET LOCAL。lock_timeout 則因取鎖時才讀取，函式內設定對本次呼叫有效。
CREATE FUNCTION vector_index.list_initial_candidates(
  p_model_spec_hash text,
  p_limit integer DEFAULT 50,
  p_tenant_id uuid DEFAULT NULL,
  p_after_created_at timestamptz DEFAULT NULL,
  p_after_job_id uuid DEFAULT NULL
) RETURNS TABLE (tenant_id uuid, source_parse_job_id uuid, parse_created_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';

  IF p_model_spec_hash IS NULL OR p_model_spec_hash !~ '^[0-9a-f]{64}$'
     OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 200
     OR (p_after_created_at IS NULL) <> (p_after_job_id IS NULL) THEN
    RAISE EXCEPTION '向量候選查詢參數無效' USING ERRCODE = '22023';
  END IF;

  -- 呼叫者閉包檢查（比照 0021 accept_internal、0022、0023 scope）：任一不符即 42501。
  -- 物件一律以 c.oid 查詢，避免呼叫者沒有 Schema USAGE 時文字解析失敗而誤報。
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR current_setting('role') <> 'none'
     OR NOT EXISTS (SELECT FROM pg_roles r WHERE r.rolname = session_user AND r.rolcanlogin
       AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
     OR NOT pg_has_role(session_user, 'agent_runtime', 'USAGE')
     OR NOT has_function_privilege(session_user, 'vector_index.accept_initial(uuid,uuid,text,uuid)', 'EXECUTE')
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname IN ('agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')
       AND (pg_has_role(session_user, r.oid, 'MEMBER') OR pg_has_role(session_user, r.oid, 'SET')
         OR pg_has_role(session_user, r.oid, 'USAGE')))
     OR EXISTS (SELECT FROM pg_roles r
       WHERE (r.oid = session_user::regrole OR pg_has_role(session_user, r.oid, 'MEMBER'))
         AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
           OR EXISTS (SELECT FROM pg_roles pr WHERE pr.rolname IN ('pg_read_all_data', 'pg_write_all_data', 'pg_execute_server_program', 'pg_read_server_files', 'pg_write_server_files')
             AND (pg_has_role(r.oid, pr.oid, 'MEMBER') OR pg_has_role(r.oid, pr.oid, 'SET')))
           OR EXISTS (SELECT FROM pg_auth_members am WHERE am.member = r.oid AND am.admin_option)
           OR has_parameter_privilege(r.oid, 'session_replication_role', 'SET,ALTER SYSTEM')
           OR EXISTS (SELECT FROM pg_namespace n
             WHERE (n.nspname IN ('vector_index', 'document_publication', 'public', 'upload_recovery')
                    AND has_schema_privilege(r.oid, n.oid, 'CREATE'))
                OR (n.nspname IN ('index_worker', 'index_auth_grant', 'index_auth_epoch')
                    AND has_schema_privilege(r.oid, n.oid, 'USAGE,CREATE')))
           OR EXISTS (
             SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             JOIN (VALUES
         ('vector_index', 'grants'),
         ('vector_index', 'jobs'),
         ('vector_index', 'admission'),
         ('vector_index', 'worker_login_identities'),
         ('vector_index', 'worker_bindings'),
         ('vector_index', 'builds'),
         ('vector_index', 'leases'),
         ('vector_index', 'execution_blocks'),
         ('vector_index', 'stage_permits'),
         ('vector_index', 'manifests'),
         ('vector_index', 'manifest_chunks'),
         ('vector_index', 'model_registry'),
         ('vector_index', 'operations'),
         ('vector_index', 'candidate_heads'),
         ('vector_index', 'initial_candidate_queue'),
         ('document_publication', 'current_publications'),
         ('document_publication', 'hybrid_build_evidence'),
         ('public', 'document_index_jobs'),
         ('public', 'document_chunks'),
         ('public', 'document_storage_keys'),
         ('public', 'document_upload_retired_keys'),
         ('index_auth_grant', 'accepted'),
         ('upload_recovery', 'attempts'),
         ('index_auth_epoch', 'history'),
         ('index_worker', 'broker_bindings'),
         ('index_worker', 'broker_login_identities'),
         ('index_worker', 'stage_permits')
             ) AS pt(nsp, rel) ON (pt.nsp, pt.rel) = (n.nspname, c.relname)
             WHERE has_table_privilege(r.oid, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                OR has_any_column_privilege(r.oid, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES'))
           OR EXISTS (
             SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'index_auth_epoch' AND c.relname = 'values_seq'
               AND has_sequence_privilege(r.oid, c.oid, 'USAGE,SELECT,UPDATE'))
           OR EXISTS (
             SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public' AND c.relname = 'document_versions'
               AND (has_table_privilege(r.oid, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                 OR EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                      AND a.attname NOT IN ('tenant_id', 'document_id', 'version', 'storage_status', 'indexing_status')
                      AND has_column_privilege(r.oid, c.oid, a.attnum, 'SELECT,INSERT,UPDATE,REFERENCES'))
                 OR EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                      AND a.attname IN ('tenant_id', 'document_id', 'version', 'storage_status', 'indexing_status')
                      AND has_column_privilege(r.oid, c.oid, a.attnum, 'INSERT,UPDATE,REFERENCES')))))) THEN
    RAISE EXCEPTION '向量候選查詢登入無權' USING ERRCODE = '42501';
  END IF;

  -- 與維護視窗序列化的共享 advisory lock 必須在閉包檢查之後才取得：被拒的呼叫者不得排隊等這把鎖
  -- （否則無權者也能在維護視窗期間佔用等待位置，且錯誤碼會從 42501 變成 55P03）。
  PERFORM pg_advisory_xact_lock_shared(1201201);

  -- 硬性 hybrid_v1：M2-04 發布契約只為 hybrid_v1 寫入 hybrid_build_evidence。
  IF NOT EXISTS (SELECT 1 FROM vector_index.model_registry mr
      WHERE mr.model_spec_hash = p_model_spec_hash AND mr.profile_version = 'hybrid_v1' AND mr.state = 'active') THEN
    RAISE EXCEPTION '未登錄、已停用或非 hybrid_v1 的向量模型規格' USING ERRCODE = '42501';
  END IF;

  IF p_tenant_id IS NULL AND p_after_created_at IS NULL THEN
    RETURN QUERY
    SELECT dij.tenant_id, dij.id, dij.created_at
    FROM vector_index.initial_candidate_queue q
    JOIN public.document_index_jobs dij
      ON (dij.tenant_id, dij.id, dij.created_at) = (q.tenant_id, q.source_parse_job_id, q.parse_created_at)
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
    WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
      AND EXISTS (SELECT 1 FROM public.document_storage_keys dsk
        WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
            = (ag.namespace, ag.storage_key, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, 'live'))
      AND EXISTS (SELECT 1 FROM upload_recovery.attempts ura
        WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id, ura.generation, ura.storage_key, ura.actor_id, ura.state)
            = (ag.attempt_id, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, ag.storage_key, ag.actor_id, 'stored'))
      AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                      WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)
    ORDER BY q.parse_created_at, q.source_parse_job_id
    LIMIT p_limit;
  ELSIF p_tenant_id IS NULL AND p_after_created_at IS NOT NULL THEN
    RETURN QUERY
    SELECT dij.tenant_id, dij.id, dij.created_at
    FROM vector_index.initial_candidate_queue q
    JOIN public.document_index_jobs dij
      ON (dij.tenant_id, dij.id, dij.created_at) = (q.tenant_id, q.source_parse_job_id, q.parse_created_at)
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
    WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
      AND (q.parse_created_at, q.source_parse_job_id) > (p_after_created_at, p_after_job_id)
      AND EXISTS (SELECT 1 FROM public.document_storage_keys dsk
        WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
            = (ag.namespace, ag.storage_key, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, 'live'))
      AND EXISTS (SELECT 1 FROM upload_recovery.attempts ura
        WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id, ura.generation, ura.storage_key, ura.actor_id, ura.state)
            = (ag.attempt_id, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, ag.storage_key, ag.actor_id, 'stored'))
      AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                      WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)
    ORDER BY q.parse_created_at, q.source_parse_job_id
    LIMIT p_limit;
  ELSIF p_tenant_id IS NOT NULL AND p_after_created_at IS NULL THEN
    RETURN QUERY
    SELECT dij.tenant_id, dij.id, dij.created_at
    FROM vector_index.initial_candidate_queue q
    JOIN public.document_index_jobs dij
      ON (dij.tenant_id, dij.id, dij.created_at) = (q.tenant_id, q.source_parse_job_id, q.parse_created_at)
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
    WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
      AND q.tenant_id = p_tenant_id
      AND EXISTS (SELECT 1 FROM public.document_storage_keys dsk
        WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
            = (ag.namespace, ag.storage_key, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, 'live'))
      AND EXISTS (SELECT 1 FROM upload_recovery.attempts ura
        WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id, ura.generation, ura.storage_key, ura.actor_id, ura.state)
            = (ag.attempt_id, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, ag.storage_key, ag.actor_id, 'stored'))
      AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                      WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)
    ORDER BY q.parse_created_at, q.source_parse_job_id
    LIMIT p_limit;
  ELSIF p_tenant_id IS NOT NULL AND p_after_created_at IS NOT NULL THEN
    RETURN QUERY
    SELECT dij.tenant_id, dij.id, dij.created_at
    FROM vector_index.initial_candidate_queue q
    JOIN public.document_index_jobs dij
      ON (dij.tenant_id, dij.id, dij.created_at) = (q.tenant_id, q.source_parse_job_id, q.parse_created_at)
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
    WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
      AND q.tenant_id = p_tenant_id
      AND (q.parse_created_at, q.source_parse_job_id) > (p_after_created_at, p_after_job_id)
      AND EXISTS (SELECT 1 FROM public.document_storage_keys dsk
        WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
            = (ag.namespace, ag.storage_key, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, 'live'))
      AND EXISTS (SELECT 1 FROM upload_recovery.attempts ura
        WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id, ura.generation, ura.storage_key, ura.actor_id, ura.state)
            = (ag.attempt_id, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, ag.storage_key, ag.actor_id, 'stored'))
      AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                      WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)
    ORDER BY q.parse_created_at, q.source_parse_job_id
    LIMIT p_limit;
  END IF;

END $$;

ALTER FUNCTION vector_index.list_initial_candidates(text, integer, uuid, timestamptz, uuid) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.list_initial_candidates(text, integer, uuid, timestamptz, uuid)
  FROM PUBLIC, agent_vector_worker;
GRANT EXECUTE ON FUNCTION vector_index.list_initial_candidates(text, integer, uuid, timestamptz, uuid)
  TO agent_runtime;

-- ========== Postflight ==========
DO $$
DECLARE
  fn oid := to_regprocedure('vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)');
  queue oid := to_regclass('vector_index.initial_candidate_queue');
BEGIN
  IF fn IS NULL
     OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'vector_index' AND p.proname = 'list_initial_candidates') <> 1
     OR NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid = fn
         AND p.proowner = 'agent_vector_owner'::regrole AND p.prosecdef
         AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']) THEN
    RAISE EXCEPTION '0025 Postflight：函式唯一性、擁有者或安全屬性不符';
  END IF;

  -- aclexplode 白名單：除擁有者外只允許 agent_runtime 且不可轉授的 EXECUTE（DROP 重建後 ACL 已重置）。
  IF EXISTS (SELECT FROM pg_proc p
       CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
       WHERE p.oid = fn AND a.grantee <> p.proowner
         AND NOT (a.grantee = 'agent_runtime'::regrole AND a.grantor = p.proowner
                  AND a.privilege_type = 'EXECUTE' AND NOT a.is_grantable))
     OR NOT has_function_privilege('agent_runtime', fn, 'EXECUTE')
     OR has_function_privilege('public', fn, 'EXECUTE')
     OR has_function_privilege('agent_vector_worker', fn, 'EXECUTE') THEN
    RAISE EXCEPTION '0025 Postflight：函式授權不符白名單';
  END IF;

  -- 佇列表與兩個觸發函式：擁有者 agent_vector_owner，ACL 只允許擁有者。
  -- 佇列表不存在或被改名時由下方受保護物件數量斷言報錯，這裡不另判斷 NULL。
  IF (SELECT relowner FROM pg_class WHERE oid = queue) <> 'agent_vector_owner'::regrole
     OR EXISTS (SELECT FROM pg_class c
          CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
          WHERE c.oid = queue AND a.grantee <> c.relowner)
     OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'vector_index' AND p.proname IN ('enqueue_initial_candidate', 'dequeue_initial_candidate')
           AND p.proowner = 'agent_vector_owner'::regrole AND p.prosecdef
           AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']) <> 2
     OR EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
          CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
          WHERE n.nspname = 'vector_index' AND p.proname IN ('enqueue_initial_candidate', 'dequeue_initial_candidate')
            AND a.grantee <> p.proowner) THEN
    RAISE EXCEPTION '0025 Postflight：待登錄佇列或觸發函式的擁有者、安全屬性或授權不符';
  END IF;

  -- 兩個觸發器存在、指向正確函式且為 ENABLE ALWAYS。
  IF (SELECT count(*) FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
      WHERE NOT t.tgisinternal AND t.tgenabled = 'A'
        AND ((t.tgrelid = 'public.document_index_jobs'::regclass AND t.tgname = 'enqueue_initial_candidate_on_completion'
              AND p.proname = 'enqueue_initial_candidate')
          OR (t.tgrelid = 'vector_index.grants'::regclass AND t.tgname = 'dequeue_initial_candidate_on_grant'
              AND p.proname = 'dequeue_initial_candidate'))) <> 2 THEN
    RAISE EXCEPTION '0025 Postflight：佇列觸發器缺漏、指向錯誤函式或未設 ENABLE ALWAYS';
  END IF;

  IF to_regclass('public.idx_document_index_jobs_completed_created') IS NOT NULL
     OR to_regclass('public.idx_document_index_jobs_tenant_completed_created') IS NOT NULL
     OR (SELECT count(*) FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid
         WHERE c.oid IN (to_regclass('vector_index.idx_vector_grants_tenant_source_job'),
                         to_regclass('vector_index.idx_initial_candidate_queue_created'),
                         to_regclass('vector_index.idx_initial_candidate_queue_tenant_created'))
           AND i.indisvalid AND i.indisready) <> 3 THEN
    RAISE EXCEPTION '0025 Postflight：索引不存在、無效，或 0024 局部索引未刪除';
  END IF;

  IF EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole)) THEN
    RAISE EXCEPTION '0025 Postflight：存在 pg_default_acl';
  END IF;

  -- 受保護物件以 JOIN (VALUES …) 比對，物件改名或遺失時會被靜默略過而讓下方零權限檢查空過；
  -- 因此先斷言清單 27 筆全部解析得到（含序列、document_versions 與 7 個 Schema）。
  IF (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      JOIN (VALUES
         ('vector_index', 'grants'),
         ('vector_index', 'jobs'),
         ('vector_index', 'admission'),
         ('vector_index', 'worker_login_identities'),
         ('vector_index', 'worker_bindings'),
         ('vector_index', 'builds'),
         ('vector_index', 'leases'),
         ('vector_index', 'execution_blocks'),
         ('vector_index', 'stage_permits'),
         ('vector_index', 'manifests'),
         ('vector_index', 'manifest_chunks'),
         ('vector_index', 'model_registry'),
         ('vector_index', 'operations'),
         ('vector_index', 'candidate_heads'),
         ('vector_index', 'initial_candidate_queue'),
         ('document_publication', 'current_publications'),
         ('document_publication', 'hybrid_build_evidence'),
         ('public', 'document_index_jobs'),
         ('public', 'document_chunks'),
         ('public', 'document_storage_keys'),
         ('public', 'document_upload_retired_keys'),
         ('index_auth_grant', 'accepted'),
         ('upload_recovery', 'attempts'),
         ('index_auth_epoch', 'history'),
         ('index_worker', 'broker_bindings'),
         ('index_worker', 'broker_login_identities'),
         ('index_worker', 'stage_permits')) AS pt(nsp, rel) ON (pt.nsp, pt.rel) = (n.nspname, c.relname)) <> 27
     OR to_regclass('index_auth_epoch.values_seq') IS NULL
     OR to_regclass('public.document_versions') IS NULL
     OR (SELECT count(*) FROM pg_namespace WHERE nspname IN ('vector_index', 'document_publication', 'public',
         'upload_recovery', 'index_worker', 'index_auth_grant', 'index_auth_epoch')) <> 7 THEN
    RAISE EXCEPTION '0025 Postflight：受保護物件解析數量不符（物件改名或遺失）';
  END IF;

  -- agent_runtime 零權限閉包不退化；agent_vector_owner 對 vector_index 不得有 CREATE。
  IF EXISTS (SELECT FROM pg_roles r
       WHERE (r.oid = 'agent_runtime'::regrole OR pg_has_role('agent_runtime', r.oid, 'MEMBER'))
         AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
           OR EXISTS (SELECT FROM pg_roles pr WHERE pr.rolname IN ('pg_read_all_data', 'pg_write_all_data', 'pg_execute_server_program', 'pg_read_server_files', 'pg_write_server_files')
             AND (pg_has_role(r.oid, pr.oid, 'MEMBER') OR pg_has_role(r.oid, pr.oid, 'SET')))
           OR EXISTS (SELECT FROM pg_auth_members am WHERE am.member = r.oid AND am.admin_option)
           OR has_parameter_privilege(r.oid, 'session_replication_role', 'SET,ALTER SYSTEM')
           OR EXISTS (SELECT FROM pg_namespace n
             WHERE (n.nspname IN ('vector_index', 'document_publication', 'public', 'upload_recovery')
                    AND has_schema_privilege(r.oid, n.oid, 'CREATE'))
                OR (n.nspname IN ('index_worker', 'index_auth_grant', 'index_auth_epoch')
                    AND has_schema_privilege(r.oid, n.oid, 'USAGE,CREATE')))
           OR EXISTS (
             SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             JOIN (VALUES
         ('vector_index', 'grants'),
         ('vector_index', 'jobs'),
         ('vector_index', 'admission'),
         ('vector_index', 'worker_login_identities'),
         ('vector_index', 'worker_bindings'),
         ('vector_index', 'builds'),
         ('vector_index', 'leases'),
         ('vector_index', 'execution_blocks'),
         ('vector_index', 'stage_permits'),
         ('vector_index', 'manifests'),
         ('vector_index', 'manifest_chunks'),
         ('vector_index', 'model_registry'),
         ('vector_index', 'operations'),
         ('vector_index', 'candidate_heads'),
         ('vector_index', 'initial_candidate_queue'),
         ('document_publication', 'current_publications'),
         ('document_publication', 'hybrid_build_evidence'),
         ('public', 'document_index_jobs'),
         ('public', 'document_chunks'),
         ('public', 'document_storage_keys'),
         ('public', 'document_upload_retired_keys'),
         ('index_auth_grant', 'accepted'),
         ('upload_recovery', 'attempts'),
         ('index_auth_epoch', 'history'),
         ('index_worker', 'broker_bindings'),
         ('index_worker', 'broker_login_identities'),
         ('index_worker', 'stage_permits')
             ) AS pt(nsp, rel) ON (pt.nsp, pt.rel) = (n.nspname, c.relname)
             WHERE has_table_privilege(r.oid, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                OR has_any_column_privilege(r.oid, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES'))
           OR EXISTS (
             SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'index_auth_epoch' AND c.relname = 'values_seq'
               AND has_sequence_privilege(r.oid, c.oid, 'USAGE,SELECT,UPDATE'))
           OR EXISTS (
             SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public' AND c.relname = 'document_versions'
               AND (has_table_privilege(r.oid, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                 OR EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                      AND a.attname NOT IN ('tenant_id', 'document_id', 'version', 'storage_status', 'indexing_status')
                      AND has_column_privilege(r.oid, c.oid, a.attnum, 'SELECT,INSERT,UPDATE,REFERENCES'))
                 OR EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                      AND a.attname IN ('tenant_id', 'document_id', 'version', 'storage_status', 'indexing_status')
                      AND has_column_privilege(r.oid, c.oid, a.attnum, 'INSERT,UPDATE,REFERENCES'))))))
     OR has_schema_privilege('agent_vector_owner', 'vector_index', 'CREATE') THEN
    RAISE EXCEPTION '0025 Postflight：agent_runtime 零權限閉包退化';
  END IF;
END $$;
