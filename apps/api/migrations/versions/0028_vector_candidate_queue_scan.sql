-- W5-0028 0028：vector_index.list_initial_candidates 改為沿待登錄佇列逐筆驗權，取滿即停。
--
-- 設計理由（詳見 docs/development/W5-0028-DESIGN.md v2）：
--   * 0025 的查詢是「佇列 JOIN 九張授權相關資料表後 ORDER BY … LIMIT」的單一語句。規劃器沒有沿佇列索引
--     依序取列，而是先算出所有符合的列再排序，成本為 O(佇列)，而且計畫隨統計資訊改變
--     （2026-12-26 實測：待登錄 100 萬筆取第一頁 20.3 秒，超過 Registrar 的 5 秒逾時）。
--   * 改為 plpgsql 游標沿佇列索引依序取列，每列以唯一鍵等式執行一次與 0025 相同的授權條件，
--     通過即回傳，回傳滿 p_limit 即停。成本與走訪的佇列列數成正比，不依賴統計資訊。
--   * 只替換函式本體：簽章、擁有者、SECURITY DEFINER、search_path、授權、佇列表、索引、觸發器都不變。
--     參數檢查、呼叫者閉包檢查、advisory lock 與模型檢查逐字沿用 0025。
--   * 沿用 0018–0027 的排空維護視窗單交易模式；downgrade 由 .py 以例外禁止。

-- ========== Preflight ==========
SET LOCAL search_path = pg_catalog, public, pg_temp;
-- 逾時必須先於取得全域維護鎖，避免維護視窗準備階段無上限等待。
-- 本 Migration 只替換函式本體，不取表鎖：0025 的 LOCK TABLE … NOWAIT 會與 autovacuum 衝突而失敗。
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '10000ms';
SELECT pg_advisory_xact_lock(1201201);

DO $$ BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_prepared_xacts)
     OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()) THEN
    RAISE EXCEPTION '0028 維護窗口前置條件不符（隔離等級、replication role、superuser、prepared xact 或其他連線）';
  END IF;

  -- default ACL 會讓新建物件在建立當下就帶有未審查的授權，必須在建函式前排除。
  IF EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole)) THEN
    RAISE EXCEPTION '0028 前置條件不符：current_user 或 agent_vector_owner 存在 pg_default_acl';
  END IF;

  IF (SELECT count(*) FROM pg_roles WHERE rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')) <> 10
     OR EXISTS (SELECT FROM pg_roles WHERE rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')
       AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls))
     OR EXISTS (SELECT FROM pg_roles r1 JOIN pg_roles r2 ON r1.oid <> r2.oid
       WHERE r1.rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner') AND r2.rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_broker', 'agent_index_writer', 'agent_index_runtime', 'agent_publication_owner')
         AND (pg_has_role(r1.oid, r2.oid, 'MEMBER') OR pg_has_role(r1.oid, r2.oid, 'SET'))) THEN
    RAISE EXCEPTION '0028 前置條件不符：10 個核心角色缺漏、屬性不符或存在交叉歸屬';
  END IF;

  IF EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
       AND (pg_has_role(r.oid, current_user::regrole, 'MEMBER') OR pg_has_role(r.oid, current_user::regrole, 'SET')))
     OR EXISTS (SELECT FROM pg_roles r JOIN pg_roles p ON p.rolname IN ('pg_read_all_data', 'pg_write_all_data', 'pg_execute_server_program', 'pg_read_server_files', 'pg_write_server_files') AND p.oid <> r.oid
       WHERE NOT r.rolsuper AND (pg_has_role(r.oid, p.oid, 'MEMBER') OR pg_has_role(r.oid, p.oid, 'SET'))) THEN
    RAISE EXCEPTION '0028 前置條件不符：非 superuser 角色持有高權角色或可轉為 current_user';
  END IF;

  -- 防重套：函式本體已是 0028 版本即中止，避免把重複套用誤當成成功。
  IF EXISTS (SELECT FROM pg_proc p
       WHERE p.oid = to_regprocedure('vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)')
         AND p.prosrc LIKE '%W5-0028%') THEN
    RAISE EXCEPTION '0028 防重套：候選查詢函式已是 0028 版本';
  END IF;

  -- 0025 必須已套用：本 Migration 只替換 0025 的函式本體，佇列表、索引與觸發器沿用。
  IF to_regprocedure('vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)') IS NULL
     OR to_regclass('vector_index.initial_candidate_queue') IS NULL
     OR to_regclass('vector_index.idx_initial_candidate_queue_created') IS NULL
     OR to_regclass('vector_index.idx_initial_candidate_queue_tenant_created') IS NULL
     OR to_regprocedure('vector_index.accept_initial(uuid,uuid,text,uuid)') IS NULL THEN
    RAISE EXCEPTION '0028 前置條件不符：缺少必要物件或 0025 尚未套用';
  END IF;

  -- 前身必須是 0025 的本體（由佇列驅動的 RETURN QUERY 版）。版本表若被誤操作（例如 alembic stamp）後重跑，
  -- 不得把之後的 Migration 改寫過的本體蓋回 0028。之後改寫此函式的 Migration 也應自帶前身檢查。
  IF NOT EXISTS (SELECT FROM pg_proc p
       WHERE p.oid = to_regprocedure('vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)')
         AND p.prosrc LIKE '%RETURN QUERY%' AND p.prosrc LIKE '%vector_index.initial_candidate_queue%') THEN
    RAISE EXCEPTION '0028 前置條件不符：候選查詢函式的本體不是 0025 版本';
  END IF;
END $$;

-- ========== 候選查詢函式 ==========
-- 不變條件（沿用 0025 者不再重述理由）：
--   * 只讀、不取任何列鎖，只取共享 advisory lock 1201201 與維護視窗序列化；
--   * 只回傳 (tenant_id, source_parse_job_id, parse_created_at)，不外洩儲存鍵、actor、文件或內容；
--   * 結果僅為提示，不是授權線性化點：權威檢查一律由後續 accept_initial 在共同鎖序下處理；
--   * NOT EXISTS grants 不以 model hash 限定（DEC-2），保留為防禦；
--   * 靜態 plpgsql、無 EXECUTE 動態 SQL；2x2 分支皆無 OR。
-- 0028 新增：
--   * 必須用 OPEN／FETCH，不得改成 FOR … IN SELECT：plpgsql 只對 OPEN 的游標以「取得前段資料」來規劃，
--     FOR 迴圈會以取完整個佇列來規劃，可能退化成先排序整個佇列；
--   * 不設走訪列數上限：回傳筆數少於 p_limit 時 Registrar 會判定掃描結束，上限之後的合法工作會被永久擋住。
--     總耗時由呼叫端的 statement_timeout 限制（整個呼叫是呼叫端的一個語句，逾時不會回傳部分結果）。
--     授權已失效的列連續堆在佇列前端時，每次呼叫都要走過它們；門檻見問題文件與部署說明；
--   * 游標使用開啟時的快照，逐列檢查使用較新的快照：回傳的每一列在檢查當下一定通過整組條件，
--     但與 0025 的單一快照相比可能多或少回傳；因為結果只是提示，沒有授權上的影響；
--   * 函式返回時不得留下開啟的游標：迴圈內不得 RETURN，函式內不得有 EXCEPTION 區塊，CLOSE 無條件執行；
--   * 函式內的 SET LOCAL statement_timeout 對當次呼叫不生效，只影響同交易之後的語句（同 0025）。
CREATE OR REPLACE FUNCTION vector_index.list_initial_candidates(
  p_model_spec_hash text,
  p_limit integer DEFAULT 50,
  p_tenant_id uuid DEFAULT NULL,
  p_after_created_at timestamptz DEFAULT NULL,
  p_after_job_id uuid DEFAULT NULL
) RETURNS TABLE (tenant_id uuid, source_parse_job_id uuid, parse_created_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
  -- 名稱不得與任何資料表別名相同：下方閉包檢查使用別名 r、c、n、a、pr，而 #variable_conflict use_column
  -- 會把撞名的引用靜默解析成資料表欄位（不報錯），所以一律加 v_ 前綴，且上面那一行不得移除。
  v_cur refcursor;  -- 不指定名稱，由系統產生；呼叫者無法預先佔用
  v_q record;
  v_n integer := 0;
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

  -- W5-0028：沿佇列索引依序走訪，逐列驗權，取滿 p_limit 即停。
  -- （「W5-0028」字樣同時是 Preflight 防重套與 Postflight 版本檢查的標記，不得移除。）
  -- 2x2 分支各開一個靜態游標（無 OR、無動態 SQL），排序與佇列的兩個索引完全相符。
  -- 游標只走訪佇列表，授權條件不在這裡判斷。
  IF p_tenant_id IS NULL AND p_after_created_at IS NULL THEN
    OPEN v_cur FOR
    SELECT q.tenant_id, q.source_parse_job_id, q.parse_created_at
    FROM vector_index.initial_candidate_queue q
    ORDER BY q.parse_created_at, q.source_parse_job_id;
  ELSIF p_tenant_id IS NULL AND p_after_created_at IS NOT NULL THEN
    OPEN v_cur FOR
    SELECT q.tenant_id, q.source_parse_job_id, q.parse_created_at
    FROM vector_index.initial_candidate_queue q
    WHERE (q.parse_created_at, q.source_parse_job_id) > (p_after_created_at, p_after_job_id)
    ORDER BY q.parse_created_at, q.source_parse_job_id;
  ELSIF p_tenant_id IS NOT NULL AND p_after_created_at IS NULL THEN
    OPEN v_cur FOR
    SELECT q.tenant_id, q.source_parse_job_id, q.parse_created_at
    FROM vector_index.initial_candidate_queue q
    WHERE q.tenant_id = p_tenant_id
    ORDER BY q.parse_created_at, q.source_parse_job_id;
  ELSIF p_tenant_id IS NOT NULL AND p_after_created_at IS NOT NULL THEN
    OPEN v_cur FOR
    SELECT q.tenant_id, q.source_parse_job_id, q.parse_created_at
    FROM vector_index.initial_candidate_queue q
    WHERE q.tenant_id = p_tenant_id
      AND (q.parse_created_at, q.source_parse_job_id) > (p_after_created_at, p_after_job_id)
    ORDER BY q.parse_created_at, q.source_parse_job_id;
  END IF;

  LOOP
    FETCH v_cur INTO v_q;
    EXIT WHEN NOT FOUND;
    -- 逐列授權檢查：單一語句，條件與 0025 逐字相同，只把佇列換成這一列的鍵值（v_q.*）。
    -- 全部是唯一鍵等式查找，計畫不依賴統計資訊。JOIN 的書寫順序以 dij 起頭，不得調動：
    -- 關聯數超過 join_collapse_limit，規劃器會部分依書寫順序連接。
    IF EXISTS (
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
      WHERE (dij.tenant_id, dij.id, dij.created_at) = (v_q.tenant_id, v_q.source_parse_job_id, v_q.parse_created_at)
        AND dij.status = 'completed' AND dij.completion_hash IS NOT NULL
        AND EXISTS (SELECT 1 FROM public.document_storage_keys dsk
          WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
              = (ag.namespace, ag.storage_key, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, 'live'))
        AND EXISTS (SELECT 1 FROM upload_recovery.attempts ura
          WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id, ura.generation, ura.storage_key, ura.actor_id, ura.state)
              = (ag.attempt_id, dij.tenant_id, ag.document_id, ag.version_id, ag.generation, ag.storage_key, ag.actor_id, 'stored'))
        AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                        WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)
    ) THEN
      tenant_id := v_q.tenant_id;
      source_parse_job_id := v_q.source_parse_job_id;
      parse_created_at := v_q.parse_created_at;
      RETURN NEXT;
      v_n := v_n + 1;
      EXIT WHEN v_n >= p_limit;
    END IF;
  END LOOP;
  -- 無條件關閉：游標走訪的是未經驗權的佇列列，不得留在呼叫者的交易裡。
  CLOSE v_cur;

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
         AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
         -- CREATE OR REPLACE 會把沒寫出的屬性重設為預設值：STRICT 會讓 p_tenant_id 為 NULL 的呼叫直接回空集合，
         -- 非 VOLATILE 會改變逐列檢查的快照語意。本體必須是 0028 版本（防止替換沒有生效）。
         AND NOT p.proisstrict AND p.provolatile = 'v' AND p.prosrc LIKE '%W5-0028%') THEN
    RAISE EXCEPTION '0028 Postflight：函式唯一性、擁有者、安全屬性或版本不符';
  END IF;

  -- aclexplode 白名單：除擁有者外只允許 agent_runtime 且不可轉授的 EXECUTE。
  -- CREATE OR REPLACE 會保留既有授權，0025 之後若被加上其他授權，在這裡中止。
  IF EXISTS (SELECT FROM pg_proc p
       CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
       WHERE p.oid = fn AND a.grantee <> p.proowner
         AND NOT (a.grantee = 'agent_runtime'::regrole AND a.grantor = p.proowner
                  AND a.privilege_type = 'EXECUTE' AND NOT a.is_grantable))
     OR NOT has_function_privilege('agent_runtime', fn, 'EXECUTE')
     OR has_function_privilege('public', fn, 'EXECUTE')
     OR has_function_privilege('agent_vector_worker', fn, 'EXECUTE') THEN
    RAISE EXCEPTION '0028 Postflight：函式授權不符白名單';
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
    RAISE EXCEPTION '0028 Postflight：待登錄佇列或觸發函式的擁有者、安全屬性或授權不符';
  END IF;

  -- 兩個觸發器存在、指向正確函式且為 ENABLE ALWAYS。
  IF (SELECT count(*) FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
      WHERE NOT t.tgisinternal AND t.tgenabled = 'A'
        AND ((t.tgrelid = 'public.document_index_jobs'::regclass AND t.tgname = 'enqueue_initial_candidate_on_completion'
              AND p.proname = 'enqueue_initial_candidate')
          OR (t.tgrelid = 'vector_index.grants'::regclass AND t.tgname = 'dequeue_initial_candidate_on_grant'
              AND p.proname = 'dequeue_initial_candidate'))) <> 2 THEN
    RAISE EXCEPTION '0028 Postflight：佇列觸發器缺漏、指向錯誤函式或未設 ENABLE ALWAYS';
  END IF;

  IF to_regclass('public.idx_document_index_jobs_completed_created') IS NOT NULL
     OR to_regclass('public.idx_document_index_jobs_tenant_completed_created') IS NOT NULL
     OR (SELECT count(*) FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid
         WHERE c.oid IN (to_regclass('vector_index.idx_vector_grants_tenant_source_job'),
                         to_regclass('vector_index.idx_initial_candidate_queue_created'),
                         to_regclass('vector_index.idx_initial_candidate_queue_tenant_created'))
           AND i.indisvalid AND i.indisready) <> 3 THEN
    RAISE EXCEPTION '0028 Postflight：索引不存在、無效，或 0024 局部索引未刪除';
  END IF;

  IF EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole)) THEN
    RAISE EXCEPTION '0028 Postflight：存在 pg_default_acl';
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
    RAISE EXCEPTION '0028 Postflight：受保護物件解析數量不符（物件改名或遺失）';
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
    RAISE EXCEPTION '0028 Postflight：agent_runtime 零權限閉包退化';
  END IF;
END $$;
