-- M3 0026：Agent 執行紀錄與 PostgreSQL 工作佇列（設計：docs/development/M3-PLAN.md §4）。
--
-- 設計理由：
--   * API 與 Worker 都沒有資料表權限，只能呼叫受控函式；授權由函式在資料庫內重新檢查，不信任呼叫端。
--   * 函式由最小權限的 agent_run_owner 擁有。若留在遷移帳號名下，SECURITY DEFINER 會以 superuser 執行。
--   * 結果的倉庫範圍由資料庫依 intent 寫入。若由 Worker 回報，空結果會存成空範圍，撤權後仍讀得到。
--   * 鎖序：1201201（共享）→ 使用者 advisory lock → 執行列 → users → sessions → tenants → memberships
--     → 倉庫授權；與 0022、0023 的函式一致，新增函式不得改變順序。
--   * 沿用 0018–0025 的排空維護視窗單交易模式；downgrade 由 .py 以例外禁止。

-- ========== Preflight ==========
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '10000ms';
SELECT pg_advisory_xact_lock(1201201);

DO $$ BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_prepared_xacts)
     OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()) THEN
    RAISE EXCEPTION '0026 維護窗口前置條件不符（隔離等級、replication role、superuser、prepared xact 或其他連線）';
  END IF;
  IF to_regnamespace('agent_ops') IS NOT NULL THEN
    RAISE EXCEPTION '0026 防重套：agent_ops 已存在';
  END IF;
  IF to_regclass('vector_index.initial_candidate_queue') IS NULL
     OR to_regprocedure('document_publication.verify_query_chunks(uuid,uuid,uuid,uuid[],integer[],uuid[],bigint[],boolean,uuid[])') IS NULL
     OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_runtime') THEN
    RAISE EXCEPTION '0026 前置條件不符：0025 尚未套用';
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname IN ('agent_run_owner', 'agent_run_worker')) THEN
    RAISE EXCEPTION '0026 前置條件不符：agent_run 角色已存在';
  END IF;
  -- default ACL 會讓新物件在建立當下就帶有未審查的授權。
  IF EXISTS (SELECT FROM pg_default_acl WHERE defaclrole = current_user::regrole) THEN
    RAISE EXCEPTION '0026 前置條件不符：current_user 存在 pg_default_acl';
  END IF;
END $$;

CREATE ROLE agent_run_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE agent_run_worker NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE SCHEMA agent_ops AUTHORIZATION agent_run_owner;

-- 只授予授權檢查需要的欄位，不含 email 與密碼雜湊。UPDATE 僅為 FOR SHARE 鎖定所需，函式不修改這些資料。
GRANT USAGE ON SCHEMA public TO agent_run_owner;
GRANT SELECT (id, status), UPDATE (id) ON public.users TO agent_run_owner;
GRANT SELECT (id, user_id, revoked_at, expires_at), UPDATE (id) ON public.sessions TO agent_run_owner;
GRANT SELECT (id, status), UPDATE (id) ON public.tenants TO agent_run_owner;
GRANT SELECT (tenant_id, user_id, role), UPDATE (tenant_id) ON public.memberships TO agent_run_owner;
GRANT SELECT (tenant_id, user_id, warehouse_code), UPDATE (tenant_id)
  ON public.membership_warehouse_scopes TO agent_run_owner;

-- ========== 資料表 ==========
CREATE TABLE agent_ops.agent_runs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES public.tenants(id),
  -- 不建立成員資格外鍵：執行紀錄不得阻擋管理者移除成員。
  user_id uuid NOT NULL REFERENCES public.users(id),
  session_id uuid NOT NULL REFERENCES public.sessions(id),
  request_id uuid NOT NULL,
  request_hash char(64) NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
  message text NOT NULL CHECK (char_length(message) BETWEEN 1 AND 1000),
  warehouse_codes text[] NOT NULL CHECK (cardinality(warehouse_codes) <= 20 AND array_position(warehouse_codes, NULL) IS NULL),
  period_days integer NOT NULL CHECK (period_days BETWEEN 7 AND 90),
  status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
  cancel_requested boolean NOT NULL DEFAULT false,
  intent text,
  result jsonb CHECK (octet_length(result::text) <= 1048576),
  result_warehouses text[],
  source_refs jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(source_refs) = 'array'),
  error_code text CHECK (error_code ~ '^[A-Z][A-Z_]{2,79}$'),
  error_warehouse text,
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 2),
  lease_token uuid,
  lease_expires_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  started_at timestamptz,
  finished_at timestamptz,
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, user_id, request_id),
  CONSTRAINT ck_run_lease CHECK ((status = 'running') = (lease_token IS NOT NULL)
    AND (lease_token IS NULL) = (lease_expires_at IS NULL)),
  CONSTRAINT ck_run_result CHECK ((status = 'completed') = (intent IS NOT NULL)
    AND (status = 'completed') = (result IS NOT NULL) AND (status = 'completed') = (result_warehouses IS NOT NULL)),
  CONSTRAINT ck_run_error CHECK ((status = 'failed') = (error_code IS NOT NULL)
    AND (error_warehouse IS NULL OR status = 'failed')),
  CONSTRAINT ck_run_finished CHECK ((status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL)),
  -- ELSE false 同時擋下 NULL 與未知類型；CHECK 結果為 NULL 時 PostgreSQL 會視為通過。
  CONSTRAINT ck_run_scope CHECK (CASE WHEN status <> 'completed' THEN true
    WHEN intent IN ('stock_status', 'sales_summary', 'open_orders', 'replenishment')
      THEN cardinality(warehouse_codes) > 0 AND result_warehouses IS NOT DISTINCT FROM warehouse_codes
    WHEN intent IN ('knowledge', 'unsupported') THEN result_warehouses IS NOT DISTINCT FROM '{}'::text[]
    ELSE false END)
);
CREATE INDEX idx_agent_runs_active ON agent_ops.agent_runs (created_at, id) WHERE status IN ('queued', 'running');
CREATE INDEX idx_agent_runs_user ON agent_ops.agent_runs (user_id, tenant_id, created_at DESC, id DESC);

CREATE TABLE agent_ops.agent_run_events (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id uuid NOT NULL,
  run_id uuid NOT NULL,
  attempt integer NOT NULL,
  node_name text NOT NULL CHECK (node_name ~ '^[a-z][a-z_]{1,39}$'),
  event_type text NOT NULL CHECK (event_type IN ('started', 'completed', 'failed')),
  duration_ms integer CHECK (duration_ms >= 0),
  payload jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 2048),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY (tenant_id, run_id) REFERENCES agent_ops.agent_runs (tenant_id, id)
);
CREATE INDEX idx_agent_run_events_run ON agent_ops.agent_run_events (run_id, attempt, id);

CREATE FUNCTION agent_ops.reject_event_change() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  RAISE EXCEPTION '執行事件只能新增' USING ERRCODE = '42501';
END $$;
CREATE TRIGGER agent_run_events_append_only BEFORE UPDATE OR DELETE OR TRUNCATE
  ON agent_ops.agent_run_events FOR EACH STATEMENT EXECUTE FUNCTION agent_ops.reject_event_change();

-- ========== 內部函式（不授權給任何執行角色） ==========
-- 必須檢查 session_user：在 SECURITY DEFINER 內 current_user 一律是函式擁有者。
CREATE FUNCTION agent_ops.assert_caller(required_role name) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR current_setting('role') <> 'none'
     OR NOT EXISTS (SELECT FROM pg_roles r WHERE r.rolname = session_user AND r.rolcanlogin)
     OR EXISTS (SELECT FROM pg_roles r WHERE (r.rolname = session_user OR pg_has_role(session_user, r.oid, 'MEMBER'))
       AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
     OR pg_has_role(session_user, 'agent_run_owner', 'MEMBER')
     OR NOT pg_has_role(session_user, required_role, 'USAGE') THEN
    RAISE EXCEPTION 'Agent 執行登入無權' USING ERRCODE = '42501';
  END IF;
  PERFORM pg_advisory_xact_lock_shared(1201201);
END $$;

-- 錯誤碼沿用 0022：P1206 身分失效、P1204 租戶不可見、P1205 角色不允許。
CREATE FUNCTION agent_ops.assert_member(t uuid, u uuid, s uuid) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE m_role text;
BEGIN
  PERFORM FROM public.users WHERE id = u AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.sessions WHERE id = s AND user_id = u
    AND revoked_at IS NULL AND expires_at > clock_timestamp() FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.tenants WHERE id = t AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  SELECT role INTO m_role FROM public.memberships WHERE (tenant_id, user_id) = (t, u) FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  IF m_role IS NULL OR m_role NOT IN ('admin', 'manager', 'staff', 'viewer') THEN RAISE SQLSTATE 'P1205'; END IF;
END $$;

-- 鎖定並回傳目前仍有效的倉庫授權；codes 為 NULL 時取全部。
CREATE FUNCTION agent_ops.current_warehouses(t uuid, u uuid, codes text[]) RETURNS text[]
LANGUAGE sql SET search_path = pg_catalog, pg_temp AS $$
  SELECT COALESCE(array_agg(code ORDER BY code COLLATE "C"), '{}') FROM (
    SELECT warehouse_code::text AS code FROM public.membership_warehouse_scopes
    WHERE (tenant_id, user_id) = (t, u) AND (codes IS NULL OR warehouse_code = ANY(codes))
    ORDER BY warehouse_code FOR SHARE) allowed
$$;

-- 收斂不會再有人處理的執行；SKIP LOCKED 加固定順序，避免多個 Worker 互相死結。
CREATE FUNCTION agent_ops.sweep_runs(only_user uuid) RETURNS void
LANGUAGE sql SET search_path = pg_catalog, pg_temp AS $$
  WITH stale AS (
    SELECT id FROM agent_ops.agent_runs
    WHERE (only_user IS NULL OR user_id = only_user) AND (
      (status = 'queued' AND created_at <= clock_timestamp() - interval '10 minutes')
      OR (status = 'running' AND lease_expires_at <= clock_timestamp()
          AND (cancel_requested OR attempts >= 2 OR created_at <= clock_timestamp() - interval '20 minutes')))
    ORDER BY created_at, id LIMIT 100 FOR UPDATE SKIP LOCKED)
  UPDATE agent_ops.agent_runs r SET
    status = CASE WHEN r.cancel_requested THEN 'cancelled' ELSE 'failed' END,
    error_code = CASE WHEN r.cancel_requested THEN NULL WHEN r.status = 'queued' THEN 'QUEUE_TIMEOUT' ELSE 'WORKER_LOST' END,
    lease_token = NULL, lease_expires_at = NULL, finished_at = clock_timestamp()
  FROM stale WHERE r.id = stale.id
$$;

-- 鎖定仍由此租約持有的執行；舊 Worker 的權杖不符或租約過期一律 P1211。
CREATE FUNCTION agent_ops.lock_lease(run uuid, lease uuid) RETURNS agent_ops.agent_runs
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE r agent_ops.agent_runs;
BEGIN
  SELECT * INTO r FROM agent_ops.agent_runs WHERE id = run AND status = 'running'
    AND lease_token = lease AND lease_expires_at > clock_timestamp() FOR UPDATE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1211'; END IF;
  RETURN r;
END $$;

-- ========== API 函式 ==========
CREATE FUNCTION agent_ops.create_run(t uuid, u uuid, s uuid, request uuid, hash text, msg text,
  warehouses text[], period integer)
RETURNS TABLE (run_id uuid, run_status text, run_created_at timestamptz, replayed boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE r agent_ops.agent_runs; granted text[]; wanted text[];
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_runtime');
  -- 以使用者序列化，同鍵並行請求與名額計算才會一致。
  PERFORM pg_advisory_xact_lock(hashtextextended('agent_ops.create_run:' || u::text, 0));
  PERFORM agent_ops.sweep_runs(u);
  PERFORM agent_ops.assert_member(t, u, s);

  SELECT * INTO r FROM agent_ops.agent_runs WHERE (tenant_id, user_id, request_id) = (t, u, request);
  IF FOUND THEN
    IF r.request_hash <> hash THEN RAISE SQLSTATE 'P1208'; END IF;
    IF NOT COALESCE(r.result_warehouses, r.warehouse_codes)
       <@ agent_ops.current_warehouses(t, u, r.warehouse_codes) THEN RAISE SQLSTATE 'P1204'; END IF;
    RETURN QUERY SELECT r.id, r.status, r.created_at, true;
    RETURN;
  END IF;

  wanted := ARRAY(SELECT DISTINCT w COLLATE "C" FROM unnest(warehouses) w ORDER BY 1);
  granted := agent_ops.current_warehouses(t, u, CASE WHEN warehouses IS NULL THEN NULL ELSE wanted END);
  IF warehouses IS NOT NULL AND granted <> wanted THEN RAISE SQLSTATE 'P1204'; END IF;
  IF cardinality(granted) > 20 THEN RAISE SQLSTATE 'P1212'; END IF;
  IF (SELECT count(*) FROM agent_ops.agent_runs WHERE user_id = u AND status IN ('queued', 'running')) >= 2 THEN
    RAISE SQLSTATE 'P1209';
  END IF;
  INSERT INTO agent_ops.agent_runs (tenant_id, user_id, session_id, request_id, request_hash, message, warehouse_codes, period_days)
    VALUES (t, u, s, request, hash, msg, granted, period) RETURNING * INTO r;
  RETURN QUERY SELECT r.id, r.status, r.created_at, false;
END $$;

-- 不存在、他人的執行與失去倉庫授權都回傳零列，呼叫端一律回 404。
CREATE FUNCTION agent_ops.get_run(t uuid, u uuid, s uuid, run uuid)
RETURNS TABLE (run_id uuid, run_status text, message text, warehouse_codes text[], period_days integer,
  cancel_requested boolean, intent text, result jsonb, source_refs jsonb, error_code text, error_warehouse text,
  created_at timestamptz, finished_at timestamptz, events jsonb)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_runtime');
  PERFORM agent_ops.assert_member(t, u, s);
  RETURN QUERY SELECT r.id, r.status, r.message, r.warehouse_codes, r.period_days, r.cancel_requested, r.intent,
      r.result, r.source_refs, r.error_code, r.error_warehouse, r.created_at, r.finished_at,
      (SELECT COALESCE(jsonb_agg(jsonb_build_object('name', e.node_name, 'type', e.event_type,
          'duration_ms', e.duration_ms) ORDER BY e.id), '[]')
        FROM agent_ops.agent_run_events e WHERE e.run_id = r.id AND e.attempt = r.attempts)
    FROM agent_ops.agent_runs r
    WHERE (r.tenant_id, r.user_id, r.id) = (t, u, run)
      AND COALESCE(r.result_warehouses, r.warehouse_codes) <@ agent_ops.current_warehouses(t, u, r.warehouse_codes);
END $$;

CREATE FUNCTION agent_ops.list_runs(t uuid, u uuid, s uuid)
RETURNS TABLE (run_id uuid, run_status text, message text, intent text, created_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE allowed text[];
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_runtime');
  PERFORM agent_ops.assert_member(t, u, s);
  allowed := agent_ops.current_warehouses(t, u, NULL);
  RETURN QUERY SELECT r.id, r.status, r.message, r.intent, r.created_at FROM agent_ops.agent_runs r
    WHERE (r.tenant_id, r.user_id) = (t, u) AND COALESCE(r.result_warehouses, r.warehouse_codes) <@ allowed
    ORDER BY r.created_at DESC, r.id DESC LIMIT 20;
END $$;

-- 失去倉庫授權的本人仍可取消，因此不檢查倉庫，也不回傳任何內容。
CREATE FUNCTION agent_ops.cancel_run(t uuid, u uuid, s uuid, run uuid) RETURNS TABLE (run_status text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE r agent_ops.agent_runs;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_runtime');
  SELECT * INTO r FROM agent_ops.agent_runs WHERE (tenant_id, user_id, id) = (t, u, run) FOR UPDATE;
  PERFORM agent_ops.assert_member(t, u, s);
  IF r.id IS NULL THEN RETURN; END IF;
  IF r.status = 'queued' THEN
    UPDATE agent_ops.agent_runs SET status = 'cancelled', cancel_requested = true, finished_at = clock_timestamp()
      WHERE id = r.id RETURNING * INTO r;
  ELSIF r.status = 'running' THEN
    UPDATE agent_ops.agent_runs SET cancel_requested = true WHERE id = r.id;
  END IF;
  RETURN QUERY SELECT r.status;
END $$;

-- ========== Worker 函式 ==========
CREATE FUNCTION agent_ops.claim_run()
RETURNS TABLE (run_id uuid, lease uuid, tenant_id uuid, user_id uuid, session_id uuid, message text,
  warehouse_codes text[], period_days integer, attempt integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_run_worker');
  PERFORM agent_ops.sweep_runs(NULL);
  -- 租約 150 秒大於單次執行上限 120 秒；到期代表 Worker 已中斷，可由其他 Worker 從頭重跑。
  RETURN QUERY UPDATE agent_ops.agent_runs r SET status = 'running', attempts = r.attempts + 1,
      lease_token = gen_random_uuid(), lease_expires_at = clock_timestamp() + interval '150 seconds',
      started_at = COALESCE(r.started_at, clock_timestamp())
    WHERE r.id = (SELECT q.id FROM agent_ops.agent_runs q
      WHERE NOT q.cancel_requested AND (q.status = 'queued'
        OR (q.status = 'running' AND q.lease_expires_at <= clock_timestamp() AND q.attempts < 2))
      ORDER BY q.created_at, q.id LIMIT 1 FOR UPDATE SKIP LOCKED)
    RETURNING r.id, r.lease_token, r.tenant_id, r.user_id, r.session_id, r.message, r.warehouse_codes,
      r.period_days, r.attempts;
END $$;

-- 每個步驟與每次 ERP 呼叫前執行。任一倉庫失去授權即失敗，不默默縮小範圍而產生不完整的結論。
CREATE FUNCTION agent_ops.authorize_step(run uuid, lease uuid) RETURNS text[]
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE r agent_ops.agent_runs; granted text[];
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_run_worker');
  r := agent_ops.lock_lease(run, lease);
  IF r.cancel_requested THEN RAISE SQLSTATE 'P1210'; END IF;
  PERFORM agent_ops.assert_member(r.tenant_id, r.user_id, r.session_id);
  granted := agent_ops.current_warehouses(r.tenant_id, r.user_id, r.warehouse_codes);
  IF NOT r.warehouse_codes <@ granted THEN RAISE SQLSTATE 'P1204'; END IF;
  RETURN granted;
END $$;

CREATE FUNCTION agent_ops.append_event(run uuid, lease uuid, node text, kind text, duration integer, detail jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE r agent_ops.agent_runs;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_run_worker');
  r := agent_ops.lock_lease(run, lease);
  INSERT INTO agent_ops.agent_run_events (tenant_id, run_id, attempt, node_name, event_type, duration_ms, payload)
    VALUES (r.tenant_id, r.id, r.attempts, node, kind, duration, detail);
END $$;

CREATE FUNCTION agent_ops.finish_run(run uuid, lease uuid, run_intent text, output jsonb, refs jsonb) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE r agent_ops.agent_runs;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_run_worker');
  r := agent_ops.lock_lease(run, lease);
  IF r.cancel_requested THEN
    UPDATE agent_ops.agent_runs SET status = 'cancelled', lease_token = NULL, lease_expires_at = NULL,
      finished_at = clock_timestamp() WHERE id = r.id;
    RETURN 'cancelled';
  END IF;
  PERFORM agent_ops.assert_member(r.tenant_id, r.user_id, r.session_id);
  IF NOT r.warehouse_codes <@ agent_ops.current_warehouses(r.tenant_id, r.user_id, r.warehouse_codes) THEN
    RAISE SQLSTATE 'P1204';
  END IF;
  -- 有據答案必須附來源，否則讀取時無法重驗文件權限。
  IF output IS NULL OR refs IS NULL OR jsonb_typeof(refs) <> 'array'
     OR (run_intent = 'knowledge' AND output ->> 'evidence_status' IS DISTINCT FROM 'insufficient'
         AND jsonb_array_length(refs) = 0) THEN
    RAISE EXCEPTION '執行結果不符契約' USING ERRCODE = '22023';
  END IF;
  UPDATE agent_ops.agent_runs SET status = 'completed', intent = run_intent, result = output, source_refs = refs,
    result_warehouses = CASE WHEN run_intent IN ('knowledge', 'unsupported') THEN '{}' ELSE r.warehouse_codes END,
    lease_token = NULL, lease_expires_at = NULL, finished_at = clock_timestamp() WHERE id = r.id;
  RETURN 'completed';
END $$;

CREATE FUNCTION agent_ops.fail_run(run uuid, lease uuid, code text, warehouse text) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE r agent_ops.agent_runs; final_status text;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  PERFORM agent_ops.assert_caller('agent_run_worker');
  r := agent_ops.lock_lease(run, lease);
  IF warehouse IS NOT NULL AND NOT warehouse = ANY(r.warehouse_codes) THEN
    RAISE EXCEPTION '錯誤倉庫不屬於此執行' USING ERRCODE = '22023';
  END IF;
  final_status := CASE WHEN r.cancel_requested THEN 'cancelled' ELSE 'failed' END;
  UPDATE agent_ops.agent_runs SET status = final_status,
    error_code = CASE WHEN r.cancel_requested THEN NULL ELSE code END,
    error_warehouse = CASE WHEN r.cancel_requested THEN NULL ELSE warehouse END,
    lease_token = NULL, lease_expires_at = NULL, finished_at = clock_timestamp() WHERE id = r.id;
  RETURN final_status;
END $$;

-- ========== 擁有者與授權 ==========
ALTER TABLE agent_ops.agent_runs OWNER TO agent_run_owner;
ALTER TABLE agent_ops.agent_run_events OWNER TO agent_run_owner;
DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p WHERE p.pronamespace = 'agent_ops'::regnamespace LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO agent_run_owner', f);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
  END LOOP;
END $$;
GRANT USAGE ON SCHEMA agent_ops TO agent_runtime, agent_run_worker;
GRANT EXECUTE ON FUNCTION agent_ops.create_run(uuid, uuid, uuid, uuid, text, text, text[], integer),
  agent_ops.get_run(uuid, uuid, uuid, uuid), agent_ops.list_runs(uuid, uuid, uuid),
  agent_ops.cancel_run(uuid, uuid, uuid, uuid) TO agent_runtime;
GRANT EXECUTE ON FUNCTION agent_ops.claim_run(), agent_ops.authorize_step(uuid, uuid),
  agent_ops.append_event(uuid, uuid, text, text, integer, jsonb),
  agent_ops.finish_run(uuid, uuid, text, jsonb, jsonb), agent_ops.fail_run(uuid, uuid, text, text) TO agent_run_worker;

-- ========== Postflight ==========
DO $$
DECLARE actual text; expected text;
BEGIN
  -- 函式：擁有者、SECURITY DEFINER、search_path 與執行權必須完全符合白名單。
  SELECT string_agg(concat_ws('|', p.proname, p.proowner::regrole, p.prosecdef, array_to_string(p.proconfig, ','),
      (SELECT string_agg(a.grantee::regrole::text, ',' ORDER BY a.grantee::regrole::text)
       FROM aclexplode(p.proacl) a WHERE a.grantee <> p.proowner)), E'\n' ORDER BY p.proname COLLATE "C")
    INTO actual FROM pg_proc p WHERE p.pronamespace = 'agent_ops'::regnamespace;
  SELECT string_agg(concat_ws('|', v.name, 'agent_run_owner', v.definer, 'search_path=pg_catalog, pg_temp', v.grantee),
      E'\n' ORDER BY v.name COLLATE "C") INTO expected
    FROM (VALUES ('append_event', true, 'agent_run_worker'), ('assert_caller', false, NULL), ('assert_member', false, NULL),
      ('authorize_step', true, 'agent_run_worker'), ('cancel_run', true, 'agent_runtime'), ('claim_run', true, 'agent_run_worker'),
      ('create_run', true, 'agent_runtime'), ('current_warehouses', false, NULL), ('fail_run', true, 'agent_run_worker'),
      ('finish_run', true, 'agent_run_worker'), ('get_run', true, 'agent_runtime'), ('list_runs', true, 'agent_runtime'),
      ('lock_lease', false, NULL), ('reject_event_change', false, NULL), ('sweep_runs', false, NULL)
    ) v(name, definer, grantee);
  IF actual IS DISTINCT FROM expected THEN RAISE EXCEPTION '0026 Postflight：函式擁有者、屬性或授權不符'; END IF;

  -- 資料表：除擁有者外不得有任何表級或欄位級授權。
  IF EXISTS (SELECT FROM pg_class c WHERE c.relnamespace = 'agent_ops'::regnamespace AND c.relkind IN ('r', 'S')
       AND (c.relowner <> 'agent_run_owner'::regrole
         OR EXISTS (SELECT FROM aclexplode(c.relacl) a WHERE a.grantee <> c.relowner)))
     OR EXISTS (SELECT FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
       WHERE c.relnamespace = 'agent_ops'::regnamespace AND a.attacl IS NOT NULL) THEN
    RAISE EXCEPTION '0026 Postflight：agent_ops 資料表授權不符';
  END IF;

  -- agent_run_owner 對既有資料表的權限必須與設計逐欄相符，多或少都失敗。
  SELECT string_agg(concat_ws('.', n.nspname, c.relname, a.attname, x.privilege_type), ',' ORDER BY
      concat_ws('.', n.nspname, c.relname, a.attname, x.privilege_type) COLLATE "C") INTO actual
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN LATERAL aclexplode(a.attacl) x WHERE x.grantee = 'agent_run_owner'::regrole;
  SELECT string_agg(v, ',' ORDER BY v COLLATE "C") INTO expected FROM unnest(ARRAY[
    'public.membership_warehouse_scopes.tenant_id.SELECT', 'public.membership_warehouse_scopes.tenant_id.UPDATE',
    'public.membership_warehouse_scopes.user_id.SELECT', 'public.membership_warehouse_scopes.warehouse_code.SELECT',
    'public.memberships.role.SELECT', 'public.memberships.tenant_id.SELECT', 'public.memberships.tenant_id.UPDATE',
    'public.memberships.user_id.SELECT', 'public.sessions.expires_at.SELECT', 'public.sessions.id.SELECT',
    'public.sessions.id.UPDATE', 'public.sessions.revoked_at.SELECT', 'public.sessions.user_id.SELECT',
    'public.tenants.id.SELECT', 'public.tenants.id.UPDATE', 'public.tenants.status.SELECT',
    'public.users.id.SELECT', 'public.users.id.UPDATE', 'public.users.status.SELECT']) v;
  IF actual IS DISTINCT FROM expected
     OR EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN LATERAL aclexplode(c.relacl) a
       WHERE a.grantee = 'agent_run_owner'::regrole AND n.nspname <> 'agent_ops')
     OR EXISTS (SELECT FROM pg_auth_members WHERE roleid IN ('agent_run_owner'::regrole, 'agent_run_worker'::regrole)
       OR member IN ('agent_run_owner'::regrole, 'agent_run_worker'::regrole)) THEN
    RAISE EXCEPTION '0026 Postflight：agent_run_owner 權限或角色歸屬不符';
  END IF;
END $$;
