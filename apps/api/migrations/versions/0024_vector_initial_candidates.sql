-- M2-05-1 0024：新增唯讀 SECURITY DEFINER 函式 vector_index.list_initial_candidates 與 3 個候選查詢索引。
--
-- 設計理由（詳見 docs/development/M2-05-DESIGN.md §2、附錄 A.1／A.5）：
--   * agent_runtime 對 document_index_jobs、index_auth_grant.accepted、vector_index.* 皆零權限，且
--     accept_internal() 在執行期強制檢查這個零權限閉包，因此不能以開放表權限的方式讓 Registrar 列出
--     待登錄的解析工作；改用擁有者 agent_vector_owner（已具備全部所需 SELECT）的受控函式。
--   * 本 Migration 不新增表、不改既有欄位／約束／函式，也不新增任何表權限。
--   * 沿用 0018–0023 的排空維護視窗單交易模式；downgrade 由 .py 以例外禁止。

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
    RAISE EXCEPTION '0024 維護窗口前置條件不符（隔離等級、replication role、superuser、prepared xact 或其他連線）';
  END IF;

  -- default ACL 會讓新建物件在建立當下就帶有未審查的授權，必須在建函式前排除。
  IF EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole)) THEN
    RAISE EXCEPTION '0024 前置條件不符：current_user 或 agent_vector_owner 存在 pg_default_acl';
  END IF;

  IF (SELECT count(*) FROM pg_roles WHERE rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')) <> 10
     OR EXISTS (SELECT FROM pg_roles WHERE rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')
       AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls))
     OR EXISTS (SELECT FROM pg_roles r1 JOIN pg_roles r2 ON r1.oid <> r2.oid
       WHERE r1.rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner') AND r2.rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')
         AND (pg_has_role(r1.oid, r2.oid, 'MEMBER') OR pg_has_role(r1.oid, r2.oid, 'SET'))) THEN
    RAISE EXCEPTION '0024 前置條件不符：10 個核心角色缺漏、屬性不符或存在交叉歸屬';
  END IF;

  IF EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
       AND (pg_has_role(r.oid, current_user::regrole, 'MEMBER') OR pg_has_role(r.oid, current_user::regrole, 'SET')))
     OR EXISTS (SELECT FROM pg_roles r JOIN pg_roles p ON p.rolname IN ('pg_read_all_data', 'pg_write_all_data', 'pg_execute_server_program', 'pg_read_server_files', 'pg_write_server_files') AND p.oid <> r.oid
       WHERE NOT r.rolsuper AND (pg_has_role(r.oid, p.oid, 'MEMBER') OR pg_has_role(r.oid, p.oid, 'SET'))) THEN
    RAISE EXCEPTION '0024 前置條件不符：非 superuser 角色持有高權角色或可轉為 current_user';
  END IF;

  IF to_regclass('vector_index.model_registry') IS NULL
     OR to_regclass('vector_index.grants') IS NULL
     OR to_regclass('public.document_index_jobs') IS NULL
     OR to_regclass('index_auth_grant.accepted') IS NULL
     OR to_regclass('public.document_upload_retired_keys') IS NULL
     OR to_regprocedure('vector_index.accept_initial(uuid,uuid,text,uuid)') IS NULL
     OR NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = 'vector_index.model_registry'::regclass
       AND a.attname = 'profile_version' AND a.attnum > 0 AND NOT a.attisdropped) THEN
    RAISE EXCEPTION '0024 前置條件不符：缺少必要物件或 0023 尚未套用';
  END IF;

  -- 防重套：不使用 IF NOT EXISTS／CREATE OR REPLACE，已存在即視為版本漂移而中止。
  IF to_regprocedure('vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)') IS NOT NULL
     OR EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'vector_index' AND p.proname = 'list_initial_candidates')
     OR to_regclass('public.idx_document_index_jobs_completed_created') IS NOT NULL
     OR to_regclass('public.idx_document_index_jobs_tenant_completed_created') IS NOT NULL
     OR to_regclass('vector_index.idx_vector_grants_tenant_source_job') IS NOT NULL THEN
    RAISE EXCEPTION '0024 防重套：list_initial_candidates 或其索引已存在';
  END IF;
END $$;

-- ========== 索引 ==========
-- 維護視窗已排空其他連線並鎖表，放寬逾時只為避免中等存量建索引誤超時；建完立即恢復。
SET LOCAL statement_timeout = '60000ms';

-- 全庫掃描（分支 1、2）：覆蓋 tenant_id 以減少回表。
CREATE INDEX idx_document_index_jobs_completed_created
  ON public.document_index_jobs (created_at, id) INCLUDE (tenant_id) WHERE status = 'completed';
-- 單租戶掃描（分支 3、4）。
CREATE INDEX idx_document_index_jobs_tenant_completed_created
  ON public.document_index_jobs (tenant_id, created_at, id) WHERE status = 'completed';
-- 加速 NOT EXISTS（已有任何向量授權即排除）。
CREATE INDEX idx_vector_grants_tenant_source_job
  ON vector_index.grants (tenant_id, source_parse_job_id);

SET LOCAL statement_timeout = '5000ms';

-- ========== 候選查詢函式 ==========
-- 不變條件：
--   * 只讀、不取任何列鎖，只取共享 advisory lock 1201201 與維護視窗序列化；
--   * 只回傳 (tenant_id, source_parse_job_id, parse_created_at)，不外洩儲存鍵、actor、文件或內容；
--   * 結果僅為提示，不是授權線性化點：五維 epoch、唯一性與 admission 收據一律由後續
--     accept_initial 在共同鎖序下權威處理；
--   * NOT EXISTS grants 刻意不以 model hash 限定（DEC-2：模型切換不重登）；
--   * 靜態 plpgsql、無 EXECUTE 動態 SQL；2x2 分支皆無 OR，避免 generic plan 放棄局部索引；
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
  ELSIF p_tenant_id IS NULL AND p_after_created_at IS NOT NULL THEN
    RETURN QUERY
    SELECT dij.tenant_id, dij.id, dij.created_at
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
    WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
      AND (dij.created_at, dij.id) > (p_after_created_at, p_after_job_id)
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
  ELSIF p_tenant_id IS NOT NULL AND p_after_created_at IS NULL THEN
    RETURN QUERY
    SELECT dij.tenant_id, dij.id, dij.created_at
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
    WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
      AND dij.tenant_id = p_tenant_id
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
  ELSIF p_tenant_id IS NOT NULL AND p_after_created_at IS NOT NULL THEN
    RETURN QUERY
    SELECT dij.tenant_id, dij.id, dij.created_at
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
    WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
      AND dij.tenant_id = p_tenant_id
      AND (dij.created_at, dij.id) > (p_after_created_at, p_after_job_id)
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
BEGIN
  IF fn IS NULL
     OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'vector_index' AND p.proname = 'list_initial_candidates') <> 1
     OR NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid = fn
         AND p.proowner = 'agent_vector_owner'::regrole AND p.prosecdef
         AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']) THEN
    RAISE EXCEPTION '0024 Postflight：函式唯一性、擁有者或安全屬性不符';
  END IF;

  -- aclexplode 白名單：除擁有者外只允許 agent_runtime 且不可轉授的 EXECUTE。
  IF EXISTS (SELECT FROM pg_proc p
       CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
       WHERE p.oid = fn AND a.grantee <> p.proowner
         AND NOT (a.grantee = 'agent_runtime'::regrole AND a.grantor = p.proowner
                  AND a.privilege_type = 'EXECUTE' AND NOT a.is_grantable))
     OR NOT has_function_privilege('agent_runtime', fn, 'EXECUTE')
     OR has_function_privilege('public', fn, 'EXECUTE')
     OR has_function_privilege('agent_vector_worker', fn, 'EXECUTE') THEN
    RAISE EXCEPTION '0024 Postflight：函式授權不符白名單';
  END IF;

  IF (SELECT count(*) FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid
      WHERE c.oid IN (to_regclass('public.idx_document_index_jobs_completed_created'),
                      to_regclass('public.idx_document_index_jobs_tenant_completed_created'),
                      to_regclass('vector_index.idx_vector_grants_tenant_source_job'))
        AND i.indisvalid AND i.indisready) <> 3 THEN
    RAISE EXCEPTION '0024 Postflight：索引不存在或無效';
  END IF;

  IF EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole)) THEN
    RAISE EXCEPTION '0024 Postflight：存在 pg_default_acl';
  END IF;

  -- 受保護物件以 JOIN (VALUES …) 比對，物件改名或遺失時會被靜默略過而讓下方零權限檢查空過；
  -- 因此先斷言清單 26 筆全部解析得到（含序列、document_versions 與 7 個 Schema）。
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
         ('index_worker', 'stage_permits')) AS pt(nsp, rel) ON (pt.nsp, pt.rel) = (n.nspname, c.relname)) <> 26
     OR to_regclass('index_auth_epoch.values_seq') IS NULL
     OR to_regclass('public.document_versions') IS NULL
     OR (SELECT count(*) FROM pg_namespace WHERE nspname IN ('vector_index', 'document_publication', 'public',
         'upload_recovery', 'index_worker', 'index_auth_grant', 'index_auth_epoch')) <> 7 THEN
    RAISE EXCEPTION '0024 Postflight：受保護物件解析數量不符（物件改名或遺失）';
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
    RAISE EXCEPTION '0024 Postflight：agent_runtime 零權限閉包退化';
  END IF;
END $$;
