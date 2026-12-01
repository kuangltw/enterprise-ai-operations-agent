-- 單租戶向量 Worker 領用、租約、有限重試與精確取消；不含 Chunk 文字讀取、permit 或發布。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '5000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.users, public.sessions, public.tenants, public.memberships,
  public.documents, public.document_user_acl, public.document_versions,
  public.document_storage_keys, upload_recovery.attempts, public.document_index_jobs,
  index_auth_grant.accepted, index_auth_epoch.history,
  vector_index.grants, vector_index.jobs, vector_index.admission
  IN ACCESS EXCLUSIVE MODE NOWAIT;

DO $$
DECLARE
  c_name name;
  core_roles text[] := ARRAY[
    'agent_vector_owner', 'agent_runtime', 'agent_upload_owner',
    'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_runtime',
    'agent_index_broker', 'agent_index_writer'
  ];
  r_name text;
  r2_name text;
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_prepared_xacts)
     OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid())
     OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole))
     OR EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_vector_worker')
     OR to_regclass('vector_index.worker_login_identities') IS NOT NULL
     OR to_regclass('vector_index.worker_bindings') IS NOT NULL
     OR to_regclass('vector_index.builds') IS NOT NULL
     OR to_regclass('vector_index.leases') IS NOT NULL
     OR EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
       AND (pg_has_role(r.oid, current_user::regrole, 'MEMBER') OR pg_has_role(r.oid, current_user::regrole, 'SET')))
     OR EXISTS (SELECT FROM pg_roles r WHERE NOT r.rolsuper
       AND r.oid NOT IN ('pg_read_all_data'::regrole, 'pg_write_all_data'::regrole,
                         'pg_execute_server_program'::regrole, 'pg_read_server_files'::regrole, 'pg_write_server_files'::regrole)
       AND (pg_has_role(r.oid, 'pg_read_all_data', 'MEMBER')
         OR pg_has_role(r.oid, 'pg_write_all_data', 'MEMBER')
         OR pg_has_role(r.oid, 'pg_execute_server_program', 'MEMBER')
         OR pg_has_role(r.oid, 'pg_read_server_files', 'MEMBER')
         OR pg_has_role(r.oid, 'pg_write_server_files', 'MEMBER')))
     OR EXISTS (SELECT FROM vector_index.jobs WHERE status NOT IN ('pending', 'revoked'))
     OR (SELECT count(*) FROM pg_constraint WHERE conrelid = 'vector_index.jobs'::regclass AND contype = 'c') <> 2
  THEN
    RAISE EXCEPTION '向量 Worker 領用維護窗口或前置條件不符';
  END IF;

  FOREACH r_name IN ARRAY core_roles LOOP
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r_name AND NOT rolcanlogin
      AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls) THEN
      RAISE EXCEPTION '核心角色屬性異常: %', r_name;
    END IF;
    FOREACH r2_name IN ARRAY core_roles LOOP
      IF r_name <> r2_name AND (pg_has_role(r_name, r2_name, 'MEMBER') OR pg_has_role(r_name, r2_name, 'SET')) THEN
        RAISE EXCEPTION '核心角色不得交叉關聯: % -> %', r_name, r2_name;
      END IF;
    END LOOP;
  END LOOP;

  -- 確認既有關鍵保護觸發器維持 ENABLE ALWAYS
  IF (SELECT count(*) FROM pg_trigger
      WHERE tgrelid IN ('vector_index.grants'::regclass, 'vector_index.jobs'::regclass, 'vector_index.admission'::regclass)
        AND NOT tgisinternal AND tgenabled = 'A') <> 6 THEN
    RAISE EXCEPTION '既有 vector_index 保護觸發器異常';
  END IF;

  FOR c_name IN
    SELECT conname FROM pg_constraint WHERE conrelid = 'vector_index.jobs'::regclass AND contype = 'c'
  LOOP
    EXECUTE format('ALTER TABLE vector_index.jobs DROP CONSTRAINT %I', c_name);
  END LOOP;
END $$;

CREATE ROLE agent_vector_worker NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

-- 1. 永久單租戶 Worker 登入身分表
CREATE TABLE vector_index.worker_login_identities (
  login_name name PRIMARY KEY,
  login_oid oid NOT NULL UNIQUE,
  tenant_id uuid NOT NULL REFERENCES public.tenants(id),
  purpose text NOT NULL CHECK (purpose IN ('vector_worker')),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (login_name, login_oid, tenant_id, purpose)
);
REVOKE ALL ON vector_index.worker_login_identities FROM PUBLIC;

CREATE FUNCTION vector_index.protect_worker_login_identity() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  RAISE EXCEPTION '向量 Worker 登入身分不可變更';
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_worker_login_identity() FROM PUBLIC;
CREATE TRIGGER protect_worker_login_identity_row BEFORE UPDATE OR DELETE ON vector_index.worker_login_identities
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_worker_login_identity();
CREATE TRIGGER protect_worker_login_identity_truncate BEFORE TRUNCATE ON vector_index.worker_login_identities
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_worker_login_identity();
ALTER TABLE vector_index.worker_login_identities ENABLE ALWAYS TRIGGER protect_worker_login_identity_row;
ALTER TABLE vector_index.worker_login_identities ENABLE ALWAYS TRIGGER protect_worker_login_identity_truncate;

-- 2. 可單向退休之 Worker 綁定世代表
CREATE TABLE vector_index.worker_bindings (
  binding_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  login_name name NOT NULL,
  login_oid oid NOT NULL,
  tenant_id uuid NOT NULL REFERENCES public.tenants(id),
  purpose text NOT NULL CHECK (purpose IN ('vector_worker')),
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'retired')),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  retired_at timestamptz,
  UNIQUE (tenant_id, binding_id),
  FOREIGN KEY (login_name, login_oid, tenant_id, purpose)
    REFERENCES vector_index.worker_login_identities (login_name, login_oid, tenant_id, purpose),
  CHECK ((state = 'active' AND retired_at IS NULL) OR
         (state = 'retired' AND retired_at IS NOT NULL AND retired_at >= created_at))
);
CREATE UNIQUE INDEX uq_active_worker_login_name ON vector_index.worker_bindings(login_name) WHERE state = 'active';
CREATE UNIQUE INDEX uq_active_worker_login_oid ON vector_index.worker_bindings(login_oid) WHERE state = 'active';
REVOKE ALL ON vector_index.worker_bindings FROM PUBLIC;

CREATE FUNCTION vector_index.protect_worker_binding() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'active' OR NEW.retired_at IS NOT NULL THEN
      RAISE EXCEPTION '向量 Worker 綁定必須以 active 建立';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (NEW.binding_id, NEW.login_name, NEW.login_oid, NEW.tenant_id, NEW.purpose, NEW.created_at) IS DISTINCT FROM
        (OLD.binding_id, OLD.login_name, OLD.login_oid, OLD.tenant_id, OLD.purpose, OLD.created_at)
     OR OLD.state <> 'active' OR NEW.state <> 'retired' OR NEW.retired_at IS NULL OR NEW.retired_at < OLD.created_at THEN
    RAISE EXCEPTION '向量 Worker 綁定僅允許單向退休';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_worker_binding() FROM PUBLIC;
CREATE TRIGGER protect_worker_binding_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.worker_bindings
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_worker_binding();
CREATE TRIGGER protect_worker_binding_truncate BEFORE TRUNCATE ON vector_index.worker_bindings
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_worker_binding();
ALTER TABLE vector_index.worker_bindings ENABLE ALWAYS TRIGGER protect_worker_binding_row;
ALTER TABLE vector_index.worker_bindings ENABLE ALWAYS TRIGGER protect_worker_binding_truncate;

-- 3. 擴充 vector_index.jobs 狀態機與欄位（保持 0018 accept_internal INSERT 相容）
ALTER TABLE vector_index.jobs
  ADD COLUMN attempt_count integer NOT NULL DEFAULT 0,
  ADD COLUMN current_lease_id uuid,
  ADD COLUMN current_build_id uuid,
  ADD COLUMN next_attempt_at timestamptz,
  ADD COLUMN error_code text,
  ADD COLUMN updated_at timestamptz NOT NULL DEFAULT clock_timestamp();

-- 維護窗口已持有 ACCESS EXCLUSIVE 鎖，僅於必要時修正既有列 updated_at，並立即恢復 ENABLE ALWAYS。
ALTER TABLE vector_index.jobs DISABLE TRIGGER protect_jobs_row;
UPDATE vector_index.jobs SET updated_at = GREATEST(created_at, updated_at) WHERE updated_at < created_at;
ALTER TABLE vector_index.jobs ENABLE ALWAYS TRIGGER protect_jobs_row;

ALTER TABLE vector_index.jobs
  ADD CONSTRAINT ck_vector_jobs_status CHECK (status IN ('pending', 'processing', 'retry_wait', 'failed', 'revoked')),
  ADD CONSTRAINT ck_vector_jobs_attempt_count CHECK (attempt_count BETWEEN 0 AND 3),
  ADD CONSTRAINT ck_vector_jobs_state_invariants CHECK (
    updated_at >= created_at
    AND (
      (status = 'pending'
        AND attempt_count = 0
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND next_attempt_at IS NULL AND error_code IS NULL
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'processing'
        AND attempt_count BETWEEN 1 AND 3
        AND current_lease_id IS NOT NULL AND current_build_id IS NOT NULL
        AND next_attempt_at IS NULL AND error_code IS NULL
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'retry_wait'
        AND attempt_count BETWEEN 1 AND 2
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND next_attempt_at IS NOT NULL AND next_attempt_at > updated_at
        AND error_code = 'transient_error'
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'failed'
        AND attempt_count BETWEEN 1 AND 3
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND next_attempt_at IS NULL
        AND error_code IN ('retry_exhausted', 'permanent_error', 'watchdog_timeout')
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'revoked'
        AND attempt_count BETWEEN 0 AND 3
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND next_attempt_at IS NULL AND error_code IS NULL
        AND revoked_at IS NOT NULL AND revoked_at >= created_at
        AND revoke_reason IN ('cancelled', 'authorization_revoked'))
    )
  );

-- 保護 vector_index.jobs 狀態機與不可變欄位：僅允許單調推進，processing -> processing 限逾期接手換代（禁止無聲續期），終態 failed/revoked 不可逆。
CREATE OR REPLACE FUNCTION vector_index.protect_jobs() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'pending' THEN
      RAISE EXCEPTION '向量工作必須以 pending 建立';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE' THEN
    RAISE EXCEPTION '向量工作禁止刪除或清空';
  END IF;
  IF (NEW.tenant_id, NEW.id, NEW.grant_id, NEW.created_at) IS DISTINCT FROM
     (OLD.tenant_id, OLD.id, OLD.grant_id, OLD.created_at) THEN
    RAISE EXCEPTION '向量工作不可變欄位禁止更動';
  END IF;
  IF OLD.status IN ('failed', 'revoked') THEN
    RAISE EXCEPTION '向量工作終態不可逆轉';
  END IF;
  IF NEW.attempt_count < OLD.attempt_count OR NEW.updated_at < OLD.updated_at THEN
    RAISE EXCEPTION '向量工作嘗試次數與時間戳不可倒退';
  END IF;
  IF (OLD.status = 'pending' AND NEW.status = 'processing' AND NEW.attempt_count = 1)
     OR (OLD.status = 'pending' AND NEW.status = 'revoked' AND NEW.attempt_count = 0)
     OR (OLD.status = 'retry_wait' AND NEW.status = 'processing' AND NEW.attempt_count = OLD.attempt_count + 1)
     OR (OLD.status = 'retry_wait' AND NEW.status = 'revoked' AND NEW.attempt_count = OLD.attempt_count)
     OR (OLD.status = 'processing' AND NEW.status = 'processing'
         AND NEW.attempt_count = OLD.attempt_count + 1
         AND NEW.current_lease_id IS DISTINCT FROM OLD.current_lease_id
         AND NEW.current_build_id IS DISTINCT FROM OLD.current_build_id)
     OR (OLD.status = 'processing' AND NEW.status IN ('retry_wait', 'failed', 'revoked')
         AND NEW.attempt_count = OLD.attempt_count) THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION '向量工作狀態轉移不合法: % -> %', OLD.status, NEW.status;
END $$;

-- 4. 計算世代歷史表
CREATE TABLE vector_index.builds (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  job_id uuid NOT NULL,
  grant_id uuid NOT NULL,
  source_generation uuid NOT NULL,
  attempt_number integer NOT NULL CHECK (attempt_number BETWEEN 1 AND 3),
  state text NOT NULL DEFAULT 'collecting' CHECK (state IN ('collecting', 'abandoned')),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  abandoned_at timestamptz,
  abandon_reason text,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, job_id, id),
  UNIQUE (tenant_id, job_id, attempt_number),
  FOREIGN KEY (tenant_id, job_id, grant_id)
    REFERENCES vector_index.jobs(tenant_id, id, grant_id) ON DELETE RESTRICT,
  CHECK (
    (state = 'collecting' AND abandoned_at IS NULL AND abandon_reason IS NULL)
    OR (state = 'abandoned' AND abandoned_at IS NOT NULL AND abandoned_at >= created_at
        AND abandon_reason IN ('retry_scheduled', 'lease_expired', 'cancelled', 'authorization_revoked', 'watchdog_timeout', 'retry_exhausted', 'permanent_error'))
  )
);
CREATE UNIQUE INDEX uq_active_vector_build ON vector_index.builds(tenant_id, job_id) WHERE state = 'collecting';
REVOKE ALL ON vector_index.builds FROM PUBLIC;

CREATE FUNCTION vector_index.protect_build() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'collecting' OR NEW.abandoned_at IS NOT NULL OR NEW.abandon_reason IS NOT NULL THEN
      RAISE EXCEPTION '向量 build 必須以 collecting 建立';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (NEW.tenant_id, NEW.id, NEW.job_id, NEW.grant_id, NEW.source_generation, NEW.attempt_number, NEW.created_at) IS DISTINCT FROM
        (OLD.tenant_id, OLD.id, OLD.job_id, OLD.grant_id, OLD.source_generation, OLD.attempt_number, OLD.created_at)
     OR OLD.state <> 'collecting' OR NEW.state <> 'abandoned' THEN
    RAISE EXCEPTION '向量 build 僅允許單向放棄';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_build() FROM PUBLIC;
CREATE TRIGGER protect_build_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.builds
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_build();
CREATE TRIGGER protect_build_truncate BEFORE TRUNCATE ON vector_index.builds
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_build();
ALTER TABLE vector_index.builds ENABLE ALWAYS TRIGGER protect_build_row;
ALTER TABLE vector_index.builds ENABLE ALWAYS TRIGGER protect_build_truncate;

-- 5. 租約歷史與冪等對帳表
CREATE TABLE vector_index.leases (
  tenant_id uuid NOT NULL,
  lease_id uuid NOT NULL DEFAULT gen_random_uuid(),
  job_id uuid NOT NULL,
  grant_id uuid NOT NULL,
  build_id uuid NOT NULL,
  binding_id uuid NOT NULL,
  lease_token uuid NOT NULL DEFAULT gen_random_uuid(),
  source_generation uuid NOT NULL,
  claim_nonce uuid NOT NULL,
  attempt_number integer NOT NULL CHECK (attempt_number BETWEEN 1 AND 3),
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'released_retry', 'expired', 'cancelled', 'failed', 'revoked')),
  claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at timestamptz NOT NULL,
  ended_at timestamptz,
  end_reason text,
  PRIMARY KEY (tenant_id, lease_id),
  UNIQUE (tenant_id, claim_nonce),
  UNIQUE (tenant_id, build_id),
  UNIQUE (tenant_id, job_id, lease_token),
  UNIQUE (tenant_id, job_id, attempt_number),
  FOREIGN KEY (tenant_id, job_id, grant_id)
    REFERENCES vector_index.jobs(tenant_id, id, grant_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, job_id, build_id)
    REFERENCES vector_index.builds(tenant_id, job_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, binding_id)
    REFERENCES vector_index.worker_bindings(tenant_id, binding_id) ON DELETE RESTRICT,
  CHECK (expires_at > claimed_at),
  CHECK (
    (state = 'active' AND ended_at IS NULL AND end_reason IS NULL)
    OR (ended_at IS NOT NULL AND ended_at >= claimed_at AND (
         (state = 'released_retry' AND end_reason = 'retry_scheduled')
      OR (state = 'expired' AND end_reason IN ('lease_expired', 'retry_exhausted'))
      OR (state = 'cancelled' AND end_reason = 'cancelled')
      OR (state = 'revoked' AND end_reason = 'authorization_revoked')
      OR (state = 'failed' AND end_reason IN ('watchdog_timeout', 'retry_exhausted', 'permanent_error'))
    ))
  )
);
CREATE UNIQUE INDEX uq_active_vector_lease ON vector_index.leases(tenant_id, job_id) WHERE state = 'active';
REVOKE ALL ON vector_index.leases FROM PUBLIC;

CREATE FUNCTION vector_index.protect_lease() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'active' OR NEW.ended_at IS NOT NULL OR NEW.end_reason IS NOT NULL THEN
      RAISE EXCEPTION '向量租約必須以 active 建立';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (NEW.tenant_id, NEW.lease_id, NEW.job_id, NEW.grant_id, NEW.build_id, NEW.binding_id,
         NEW.lease_token, NEW.source_generation, NEW.claim_nonce, NEW.attempt_number, NEW.claimed_at, NEW.expires_at) IS DISTINCT FROM
        (OLD.tenant_id, OLD.lease_id, OLD.job_id, OLD.grant_id, OLD.build_id, OLD.binding_id,
         OLD.lease_token, OLD.source_generation, OLD.claim_nonce, OLD.attempt_number, OLD.claimed_at, OLD.expires_at)
     OR OLD.state <> 'active' OR NEW.state = 'active' THEN
    RAISE EXCEPTION '向量租約僅允許單向結束且禁止延長期限';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_lease() FROM PUBLIC;
CREATE TRIGGER protect_lease_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.leases
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_lease();
CREATE TRIGGER protect_lease_truncate BEFORE TRUNCATE ON vector_index.leases
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_lease();
ALTER TABLE vector_index.leases ENABLE ALWAYS TRIGGER protect_lease_row;
ALTER TABLE vector_index.leases ENABLE ALWAYS TRIGGER protect_lease_truncate;

-- 6. 更新 agent_vector_owner 最小精確表／欄權限（先收後放）
REVOKE UPDATE ON vector_index.jobs FROM agent_vector_owner;
GRANT SELECT ON vector_index.worker_login_identities TO agent_vector_owner;
GRANT SELECT, UPDATE (login_oid) ON vector_index.worker_bindings TO agent_vector_owner;
GRANT UPDATE (id, status, attempt_count, current_lease_id, current_build_id, next_attempt_at, error_code, revoked_at, revoke_reason, updated_at)
  ON vector_index.jobs TO agent_vector_owner;
GRANT SELECT, INSERT, UPDATE (state, abandoned_at, abandon_reason) ON vector_index.builds TO agent_vector_owner;
GRANT SELECT, INSERT, UPDATE (state, ended_at, end_reason) ON vector_index.leases TO agent_vector_owner;

-- 7. 補強 0018 accept_internal() 對 agent_vector_worker 及新表之雙向互斥檢查
CREATE OR REPLACE FUNCTION vector_index.accept_internal(t uuid, actor uuid, sess uuid, source_job uuid,
 model_hash text, request_key uuid, request_kind text)
RETURNS TABLE (grant_id uuid, job_id uuid, outcome text, job_status text)
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
 g index_auth_grant.accepted; v public.document_versions; existing vector_index.grants;
 result_job vector_index.jobs; e_user bigint; e_tenant bigint; e_membership bigint;
 e_document bigint; e_acl bigint; expiry timestamptz; now_at timestamptz; source_hash text;
 new_grant uuid; new_job uuid;
BEGIN
 IF t IS NULL OR source_job IS NULL OR request_key IS NULL OR model_hash IS NULL
    OR model_hash !~ '^[0-9a-f]{64}$' OR request_kind NOT IN ('initial','rebuild')
    OR (request_kind='rebuild' AND (actor IS NULL OR sess IS NULL)) THEN
   RAISE EXCEPTION '向量接受參數無效' USING ERRCODE='22023';
 END IF;
 IF current_setting('transaction_isolation') <> 'read committed'
    OR current_setting('session_replication_role') <> 'origin'
    OR current_setting('role') <> 'none'
    OR NOT EXISTS (SELECT FROM pg_roles r WHERE r.rolname=session_user AND r.rolcanlogin
      AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
    OR NOT pg_has_role(session_user,'agent_runtime','USAGE')
    OR pg_has_role(session_user,'agent_vector_worker','MEMBER')
    OR pg_has_role(session_user,'agent_vector_worker','SET')
    OR pg_has_role(session_user,'agent_vector_owner','MEMBER')
    OR pg_has_role(session_user,'agent_upload_owner','MEMBER')
    OR pg_has_role(session_user,'agent_auth_epoch_owner','MEMBER')
    OR pg_has_role(session_user,'agent_index_owner','MEMBER')
    OR pg_has_role(session_user,'agent_index_broker','MEMBER')
    OR pg_has_role(session_user,'agent_index_writer','MEMBER')
    OR EXISTS (SELECT FROM pg_roles r WHERE (r.oid=session_user::regrole OR pg_has_role(session_user,r.oid,'MEMBER'))
      AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
        OR has_schema_privilege(r.oid,'vector_index','CREATE')
        OR has_table_privilege(r.oid,'vector_index.grants','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.jobs','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.admission','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.worker_login_identities','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.worker_bindings','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.builds','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.leases','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_any_column_privilege(r.oid,'vector_index.grants','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.jobs','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.admission','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.worker_login_identities','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.worker_bindings','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.builds','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.leases','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'public.document_chunks','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'public.document_storage_keys','SELECT,INSERT,UPDATE,REFERENCES')))
    OR has_any_column_privilege(session_user,'public.document_chunks','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'public.document_storage_keys','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_schema_privilege(session_user,'vector_index','CREATE')
    OR has_table_privilege(session_user,'vector_index.grants','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_table_privilege(session_user,'vector_index.jobs','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_table_privilege(session_user,'vector_index.admission','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_table_privilege(session_user,'vector_index.worker_login_identities','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_table_privilege(session_user,'vector_index.worker_bindings','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_table_privilege(session_user,'vector_index.builds','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_table_privilege(session_user,'vector_index.leases','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_any_column_privilege(session_user,'vector_index.grants','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'vector_index.jobs','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'vector_index.admission','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'vector_index.worker_login_identities','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'vector_index.worker_bindings','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'vector_index.builds','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'vector_index.leases','SELECT,INSERT,UPDATE,REFERENCES') THEN
   RAISE EXCEPTION '向量接受登入無權' USING ERRCODE='42501';
 END IF;
 PERFORM pg_advisory_xact_lock_shared(1201201);
 SELECT ag.* INTO g FROM index_auth_grant.accepted ag WHERE (ag.tenant_id,ag.job_id)=(t,source_job);
 IF NOT FOUND OR (request_kind='rebuild' AND actor IS DISTINCT FROM g.actor_id) THEN
   RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 SELECT auth_epoch INTO e_user FROM public.users WHERE id=g.actor_id AND status='active' FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 IF request_kind='rebuild' THEN
   SELECT expires_at INTO expiry FROM public.sessions WHERE id=sess AND user_id=g.actor_id AND revoked_at IS NULL FOR SHARE;
   IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 END IF;
 SELECT auth_epoch INTO e_tenant FROM public.tenants WHERE id=t AND status='active' FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 SELECT auth_epoch INTO e_membership FROM public.memberships WHERE (tenant_id,user_id)=(t,g.actor_id)
  AND role IN ('admin','manager','staff') FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 SELECT auth_epoch INTO e_document FROM public.documents WHERE (tenant_id,id,owner_id,status)=(t,g.document_id,g.actor_id,'active') FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 SELECT auth_epoch INTO e_acl FROM public.document_user_acl WHERE (tenant_id,document_id,user_id)=(t,g.document_id,g.actor_id) FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 SELECT * INTO v FROM public.document_versions WHERE (tenant_id,document_id,id)=(t,g.document_id,g.version_id) FOR SHARE;
 IF NOT FOUND OR NOT v.recovery_managed OR v.storage_status<>'stored'
   OR (v.storage_namespace,v.active_storage_key,v.storage_generation) IS DISTINCT FROM (g.namespace,g.storage_key,g.generation)
 THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 PERFORM FROM public.document_storage_keys WHERE (namespace,storage_key,tenant_id,document_id,document_version_id,generation,state)
  =(g.namespace,g.storage_key,t,g.document_id,g.version_id,g.generation,'live') FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 PERFORM FROM upload_recovery.attempts WHERE (id,tenant_id,document_id,version_id,generation,storage_key,actor_id,state)
  =(g.attempt_id,t,g.document_id,g.version_id,g.generation,g.storage_key,g.actor_id,'stored') FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 SELECT completion_hash INTO source_hash FROM public.document_index_jobs
  WHERE (id,tenant_id,document_version_id,status)=(source_job,t,g.version_id,'completed') FOR UPDATE;
 IF NOT FOUND OR source_hash IS NULL THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('vector-admission:' || t::text || ':' || request_key::text,0));
 SELECT * INTO existing FROM vector_index.grants vg WHERE (vg.tenant_id,vg.request_id)=(t,request_key);
 IF FOUND THEN
   IF (existing.kind,existing.source_parse_job_id,existing.model_spec_hash) IS DISTINCT FROM (request_kind,source_job,model_hash) THEN
     RAISE EXCEPTION '向量接受請求衝突' USING ERRCODE='22023'; END IF;
   SELECT j.* INTO result_job FROM vector_index.jobs j JOIN vector_index.admission a
    ON (a.tenant_id,a.job_id,a.grant_id)=(j.tenant_id,j.id,j.grant_id)
    WHERE (j.tenant_id,j.grant_id)=(t,existing.id) FOR SHARE OF j;
   IF NOT FOUND THEN RAISE EXCEPTION '向量接受收據不存在' USING ERRCODE='55000'; END IF;
 END IF;
 IF existing.id IS NULL AND request_kind='initial' AND (e_user,e_tenant,e_membership,e_document,e_acl)
    IS DISTINCT FROM (g.user_epoch,g.tenant_epoch,g.membership_epoch,g.document_epoch,g.acl_epoch)
 THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 IF existing.id IS NOT NULL THEN
   now_at := clock_timestamp();
   IF request_kind='rebuild' AND expiry<=now_at THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
   RETURN QUERY SELECT existing.id,result_job.id,'replay'::text,result_job.status; RETURN;
 END IF;
 BEGIN
 INSERT INTO vector_index.grants (tenant_id,request_id,kind,source_parse_job_id,version_id,source_completion_hash,model_spec_hash,
  user_epoch,tenant_epoch,membership_epoch,document_epoch,acl_epoch)
 VALUES (t,request_key,request_kind,source_job,g.version_id,source_hash,model_hash,e_user,e_tenant,e_membership,e_document,e_acl)
 RETURNING id INTO new_grant;
 EXCEPTION WHEN unique_violation THEN
   RAISE EXCEPTION '向量接受請求衝突' USING ERRCODE='22023';
 END;
 INSERT INTO vector_index.jobs(tenant_id,grant_id) VALUES(t,new_grant) RETURNING id INTO new_job;
 INSERT INTO vector_index.admission(tenant_id,grant_id,job_id,issuer_name,issuer_oid)
 VALUES(t,new_grant,new_job,session_user,(SELECT oid FROM pg_roles WHERE rolname=session_user));
 now_at := clock_timestamp();
 IF request_kind='rebuild' AND expiry<=now_at THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 RETURN QUERY SELECT new_grant,new_job,'accepted'::text,'pending'::text;
END $$;

-- 8. 單租戶 Worker 身分與角色閉包驗證（共同鎖序 1..2；失敗一律拋 42501，禁止由參數或 GUC 選租戶）
CREATE FUNCTION vector_index.scope(expected_purpose text DEFAULT 'vector_worker')
RETURNS TABLE (tenant_id uuid, binding_id uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  t uuid;
  b uuid;
BEGIN
  PERFORM pg_advisory_xact_lock_shared(1201201);
  IF expected_purpose IS DISTINCT FROM 'vector_worker'
     OR current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR current_setting('role') <> 'none'
     OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname = session_user AND rolcanlogin
       AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb
       AND NOT rolbypassrls AND NOT rolreplication)
     OR NOT pg_has_role(session_user, 'agent_vector_worker', 'USAGE')
     OR pg_has_role(session_user, 'agent_vector_worker', 'SET')
     OR NOT EXISTS (SELECT FROM pg_auth_members am
       JOIN pg_roles gr ON gr.oid = am.roleid AND gr.rolname = 'agent_vector_worker'
       JOIN pg_roles lr ON lr.oid = am.member AND lr.rolname = session_user
       WHERE am.inherit_option AND NOT am.set_option AND NOT am.admin_option)
     OR EXISTS (SELECT FROM pg_auth_members am JOIN pg_roles lr ON lr.oid = am.member
       WHERE lr.rolname = session_user AND (am.set_option OR am.admin_option))
     OR EXISTS (SELECT FROM pg_auth_members am JOIN pg_roles rr ON rr.oid = am.roleid
       WHERE rr.rolname = session_user)
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname NOT IN (session_user, 'agent_vector_worker')
       AND (pg_has_role(session_user, r.oid, 'MEMBER') OR pg_has_role(session_user, r.oid, 'SET')))
     OR EXISTS (
       SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE ((n.nspname = 'public' AND c.relname IN (
         'users', 'sessions', 'tenants', 'memberships', 'documents', 'document_user_acl',
         'document_acl', 'document_versions', 'document_storage_keys', 'document_index_jobs',
         'document_chunks'))
         OR (n.nspname = 'upload_recovery' AND c.relname = 'attempts')
         OR (n.nspname = 'index_auth_grant' AND c.relname = 'accepted')
         OR (n.nspname = 'index_auth_epoch' AND c.relname = 'history')
         OR (n.nspname = 'index_worker' AND c.relname IN ('broker_bindings', 'broker_login_identities', 'stage_permits'))
         OR (n.nspname = 'vector_index' AND c.relname IN (
           'grants', 'jobs', 'admission', 'worker_login_identities', 'worker_bindings', 'builds', 'leases')))
         AND (has_table_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
           OR has_any_column_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')))
     OR EXISTS (
       SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'index_auth_epoch' AND c.relname = 'values_seq'
         AND has_sequence_privilege(session_user, c.oid, 'USAGE,SELECT,UPDATE'))
     OR has_function_privilege(session_user, 'vector_index.accept_initial(uuid,uuid,text,uuid)', 'EXECUTE')
     OR has_function_privilege(session_user, 'vector_index.accept_rebuild(uuid,uuid,uuid,uuid,text,uuid)', 'EXECUTE')
     OR has_schema_privilege(session_user, 'public', 'CREATE')
     OR has_schema_privilege(session_user, 'vector_index', 'CREATE')
     OR has_schema_privilege(session_user, 'upload_recovery', 'CREATE')
     OR has_schema_privilege(session_user, 'index_worker', 'USAGE,CREATE')
     OR has_schema_privilege(session_user, 'index_auth_grant', 'USAGE,CREATE')
     OR has_schema_privilege(session_user, 'index_auth_epoch', 'USAGE,CREATE') THEN
    RAISE EXCEPTION '向量 Worker 登入權限不符合隔離條件' USING ERRCODE = '42501';
  END IF;

  SELECT m.tenant_id, m.binding_id INTO t, b
    FROM vector_index.worker_bindings m
    JOIN vector_index.worker_login_identities i
      ON (i.login_name, i.login_oid, i.tenant_id, i.purpose) = (m.login_name, m.login_oid, m.tenant_id, m.purpose)
    JOIN pg_roles r ON r.oid = m.login_oid AND r.rolname = m.login_name
    WHERE r.rolname = session_user AND m.purpose = expected_purpose AND m.state = 'active'
    FOR SHARE OF m;
  IF t IS NULL OR b IS NULL THEN
    RAISE EXCEPTION '向量 Worker 登入未綁定有效租戶或用途' USING ERRCODE = '42501';
  END IF;
  RETURN QUERY SELECT t, b;
END $$;

-- 9. 共同鎖序 3..12：無鎖讀取不可變 admission/grants/accepted，再依序 FOR SHARE 鎖定來源與五項 epoch
CREATE FUNCTION vector_index.lock_source(t uuid, j uuid)
RETURNS TABLE (
  grant_id uuid, grant_kind text, source_parse_job_id uuid,
  document_id uuid, version_id uuid, generation uuid,
  model_spec_hash text, source_completion_hash text,
  actor_id uuid, attempt_id uuid,
  user_epoch bigint, tenant_epoch bigint, membership_epoch bigint,
  document_epoch bigint, acl_epoch bigint
)
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  vg vector_index.grants;
  ag index_auth_grant.accepted;
  v public.document_versions;
BEGIN
  SELECT g.* INTO vg
    FROM vector_index.jobs jv
    JOIN vector_index.admission va ON (va.tenant_id, va.job_id, va.grant_id) = (jv.tenant_id, jv.id, jv.grant_id)
    JOIN vector_index.grants g ON (g.tenant_id, g.id) = (va.tenant_id, va.grant_id)
    WHERE (jv.tenant_id, jv.id) = (t, j);
  IF NOT FOUND THEN
    RETURN;
  END IF;

  SELECT a.* INTO ag
    FROM index_auth_grant.accepted a
    WHERE (a.tenant_id, a.job_id) = (t, vg.source_parse_job_id);
  IF NOT FOUND THEN
    RETURN;
  END IF;

  -- initial 必須與原解析接受之五項 epoch 一致；rebuild 則驗證自身新捕捉的五項 epoch
  IF vg.kind = 'initial' AND (vg.user_epoch, vg.tenant_epoch, vg.membership_epoch, vg.document_epoch, vg.acl_epoch)
     IS DISTINCT FROM (ag.user_epoch, ag.tenant_epoch, ag.membership_epoch, ag.document_epoch, ag.acl_epoch) THEN
    RETURN;
  END IF;

  PERFORM FROM public.users u WHERE u.id = ag.actor_id AND u.status = 'active' AND u.auth_epoch = vg.user_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM public.tenants tn WHERE tn.id = t AND tn.status = 'active' AND tn.auth_epoch = vg.tenant_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM public.memberships m WHERE (m.tenant_id, m.user_id) = (t, ag.actor_id)
    AND m.role IN ('admin', 'manager', 'staff') AND m.auth_epoch = vg.membership_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM public.documents d WHERE (d.tenant_id, d.id, d.owner_id, d.status) = (t, ag.document_id, ag.actor_id, 'active')
    AND d.auth_epoch = vg.document_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM public.document_user_acl dua WHERE (dua.tenant_id, dua.document_id, dua.user_id) = (t, ag.document_id, ag.actor_id)
    AND dua.auth_epoch = vg.acl_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  SELECT dv.* INTO v FROM public.document_versions dv WHERE (dv.tenant_id, dv.document_id, dv.id) = (t, ag.document_id, ag.version_id) FOR SHARE;
  IF NOT FOUND OR NOT v.recovery_managed OR v.storage_status <> 'stored'
     OR (v.storage_namespace, v.active_storage_key, v.storage_generation) IS DISTINCT FROM (ag.namespace, ag.storage_key, ag.generation) THEN
    RETURN;
  END IF;

  PERFORM FROM public.document_storage_keys dsk WHERE (dsk.namespace, dsk.storage_key, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
    = (ag.namespace, ag.storage_key, t, ag.document_id, ag.version_id, ag.generation, 'live') FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM upload_recovery.attempts ura WHERE (ura.id, ura.tenant_id, ura.document_id, ura.version_id, ura.generation, ura.storage_key, ura.actor_id, ura.state)
    = (ag.attempt_id, t, ag.document_id, ag.version_id, ag.generation, ag.storage_key, ag.actor_id, 'stored') FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM public.document_index_jobs dij
    WHERE (dij.id, dij.tenant_id, dij.document_version_id, dij.status, dij.completion_hash)
      = (vg.source_parse_job_id, t, vg.version_id, 'completed', vg.source_completion_hash) FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  RETURN QUERY SELECT vg.id, vg.kind, vg.source_parse_job_id, ag.document_id, vg.version_id, ag.generation,
    vg.model_spec_hash, vg.source_completion_hash, ag.actor_id, ag.attempt_id,
    vg.user_epoch, vg.tenant_epoch, vg.membership_epoch, vg.document_epoch, vg.acl_epoch;
END $$;

-- 10. 公開 Worker RPC 函式（均為 SECURITY DEFINER、owner=agent_vector_owner、僅授 agent_vector_worker EXECUTE）
-- 連線探活與隔離自我驗證；失敗拋 42501。
CREATE FUNCTION vector_index.worker_ready() RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM * FROM vector_index.scope('vector_worker');
  RETURN true;
END $$;

-- 回傳同租戶具 admission 收據且可領用（pending / 到期 retry_wait / 逾期 processing）之工作 ID；無副作用。
CREATE FUNCTION vector_index.candidates() RETURNS TABLE (job_id uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  now_ts timestamptz;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  SELECT * INTO sc FROM vector_index.scope('vector_worker');
  now_ts := clock_timestamp();
  RETURN QUERY
    SELECT jv.id
      FROM vector_index.jobs jv
      JOIN vector_index.admission va ON (va.tenant_id, va.job_id, va.grant_id) = (jv.tenant_id, jv.id, jv.grant_id)
      LEFT JOIN vector_index.leases l ON (l.tenant_id, l.lease_id) = (jv.tenant_id, jv.current_lease_id) AND l.state = 'active'
      WHERE jv.tenant_id = sc.tenant_id
        AND (
          jv.status = 'pending'
          OR (jv.status = 'retry_wait' AND jv.next_attempt_at <= now_ts)
          OR (jv.status = 'processing' AND l.lease_id IS NOT NULL AND l.expires_at <= now_ts)
        )
      ORDER BY COALESCE(jv.next_attempt_at, jv.created_at), jv.created_at, jv.id
      LIMIT 100;
END $$;

-- 單租戶 Worker 原子領用與冪等對帳（鎖序 1..17，取鎖後單次 clock_timestamp() 判定）：
-- 參數：j(job_id)、claim_nonce(同租戶綁定工作與 binding_id)、lease_ttl_seconds(1..300)；
-- 失敗語意：22023(參數無效或 nonce 跨工作)、42501(scope 失敗或 nonce 跨 binding)、55P03(鎖逾時)；沒搶到／退避中／撤權／無 admission 回 0 列。
CREATE FUNCTION vector_index.claim(j uuid, claim_nonce uuid, lease_ttl_seconds integer DEFAULT 120)
RETURNS TABLE (
  job_id uuid, grant_id uuid, build_id uuid, lease_id uuid, lease_token uuid,
  binding_id uuid, source_generation uuid, model_spec_hash text, version_id uuid,
  document_id uuid, source_completion_hash text, attempt_count integer,
  expires_at timestamptz, claim_outcome text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  src_ok boolean := false;
  has_admission boolean := false;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  existing_lease vector_index.leases;
  now_ts timestamptz;
  next_attempt integer;
  new_build_id uuid;
  new_lease_id uuid;
  new_token uuid;
  new_expires timestamptz;
  adm_doc_id uuid;
  adm_gen uuid;
  adm_ver_id uuid;
  adm_grant_id uuid;
  adm_model_hash text;
  adm_comp_hash text;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR claim_nonce IS NULL OR lease_ttl_seconds IS NULL OR lease_ttl_seconds NOT BETWEEN 1 AND 300 THEN
    RAISE EXCEPTION '向量領用參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  -- 先檢查是否存在 admission（缺收據之 0017 靜態列絕不領用也不改寫）
  SELECT va.grant_id, vg.version_id, vg.model_spec_hash, vg.source_completion_hash, ag.document_id, ag.generation
    INTO adm_grant_id, adm_ver_id, adm_model_hash, adm_comp_hash, adm_doc_id, adm_gen
    FROM vector_index.jobs jv
    JOIN vector_index.admission va ON (va.tenant_id, va.job_id, va.grant_id) = (jv.tenant_id, jv.id, jv.grant_id)
    JOIN vector_index.grants vg ON (vg.tenant_id, vg.id) = (va.tenant_id, va.grant_id)
    JOIN index_auth_grant.accepted ag ON (ag.tenant_id, ag.job_id) = (vg.tenant_id, vg.source_parse_job_id)
    WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j);
  has_admission := FOUND;
  IF NOT has_admission THEN
    -- 若 claim_nonce 跨工作或跨 binding 重複使用仍須拒絕
    SELECT * INTO existing_lease FROM vector_index.leases l WHERE (l.tenant_id, l.claim_nonce) = (sc.tenant_id, claim.claim_nonce);
    IF FOUND THEN
      IF existing_lease.job_id IS DISTINCT FROM j THEN
        RAISE EXCEPTION 'claim_nonce 不可跨工作重複使用' USING ERRCODE = '22023';
      ELSIF existing_lease.binding_id IS DISTINCT FROM sc.binding_id THEN
        RAISE EXCEPTION 'claim_nonce 不可跨綁定重複使用' USING ERRCODE = '42501';
      END IF;
    END IF;
    RETURN;
  END IF;

  -- 共同鎖序 3..12
  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  src_ok := FOUND;

  -- 共同鎖序 14..17
  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND THEN
    RETURN;
  END IF;
  IF work.current_build_id IS NOT NULL THEN
    SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  END IF;
  IF work.current_lease_id IS NOT NULL THEN
    SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  END IF;

  -- 取得全部必要鎖後，單次 DB 時鐘判定
  now_ts := clock_timestamp();

  SELECT * INTO existing_lease FROM vector_index.leases l WHERE (l.tenant_id, l.claim_nonce) = (sc.tenant_id, claim.claim_nonce);
  IF FOUND THEN
    IF existing_lease.job_id IS DISTINCT FROM j THEN
      RAISE EXCEPTION 'claim_nonce 不可跨工作重複使用' USING ERRCODE = '22023';
    END IF;
    IF existing_lease.binding_id IS DISTINCT FROM sc.binding_id THEN
      RAISE EXCEPTION 'claim_nonce 不可跨綁定重複使用' USING ERRCODE = '42501';
    END IF;
    IF existing_lease.state = 'active' AND existing_lease.lease_id = work.current_lease_id AND existing_lease.expires_at > now_ts THEN
      IF NOT src_ok THEN
        -- 若已持有有效租約期間遭遇撤權且同 nonce 對帳，先不強搶未過期租約或直接依授權失效處理：此處收斂並回 0 列
        UPDATE vector_index.leases l SET state = 'revoked', ended_at = now_ts, end_reason = 'authorization_revoked'
          WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
        UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'authorization_revoked'
          WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
        UPDATE vector_index.jobs jv SET status = 'revoked', current_lease_id = NULL, current_build_id = NULL,
          next_attempt_at = NULL, error_code = NULL, revoked_at = now_ts, revoke_reason = 'authorization_revoked', updated_at = now_ts
          WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
        RETURN;
      END IF;
      RETURN QUERY SELECT work.id, work.grant_id, existing_lease.build_id, existing_lease.lease_id,
        existing_lease.lease_token, existing_lease.binding_id, existing_lease.source_generation,
        adm_model_hash, adm_ver_id, adm_doc_id, adm_comp_hash,
        existing_lease.attempt_number, existing_lease.expires_at, 'replayed'::text;
      RETURN;
    END IF;
    -- 已過期或已結束之 claim_nonce 絕不復活或重新領用
    RETURN;
  END IF;

  IF work.status IN ('failed', 'revoked') THEN
    RETURN;
  END IF;

  IF NOT src_ok THEN
    IF work.status IN ('pending', 'retry_wait') THEN
      UPDATE vector_index.jobs jv SET status = 'revoked', current_lease_id = NULL, current_build_id = NULL,
        next_attempt_at = NULL, error_code = NULL, revoked_at = now_ts, revoke_reason = 'authorization_revoked', updated_at = now_ts
        WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
    ELSIF work.status = 'processing' AND curr_lease.lease_id IS NOT NULL AND curr_lease.expires_at <= now_ts THEN
      UPDATE vector_index.leases l SET state = 'revoked', ended_at = now_ts, end_reason = 'authorization_revoked'
        WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
      UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'authorization_revoked'
        WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
      UPDATE vector_index.jobs jv SET status = 'revoked', current_lease_id = NULL, current_build_id = NULL,
        next_attempt_at = NULL, error_code = NULL, revoked_at = now_ts, revoke_reason = 'authorization_revoked', updated_at = now_ts
        WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
    END IF;
    RETURN;
  END IF;

  IF work.status = 'retry_wait' AND work.next_attempt_at > now_ts THEN
    RETURN;
  END IF;

  IF work.status = 'processing' THEN
    IF curr_lease.lease_id IS NOT NULL AND curr_lease.expires_at > now_ts THEN
      RETURN;
    END IF;
    IF work.attempt_count >= 3 THEN
      UPDATE vector_index.leases l SET state = 'expired', ended_at = now_ts, end_reason = 'retry_exhausted'
        WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
      UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'retry_exhausted'
        WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
      UPDATE vector_index.jobs jv SET status = 'failed', current_lease_id = NULL, current_build_id = NULL,
        next_attempt_at = NULL, error_code = 'retry_exhausted', updated_at = now_ts
        WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
      RETURN;
    END IF;
    UPDATE vector_index.leases l SET state = 'expired', ended_at = now_ts, end_reason = 'lease_expired'
      WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
    UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'lease_expired'
      WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
  END IF;

  next_attempt := work.attempt_count + 1;
  new_expires := now_ts + make_interval(secs => lease_ttl_seconds);

  INSERT INTO vector_index.builds (tenant_id, job_id, grant_id, source_generation, attempt_number, created_at)
    VALUES (sc.tenant_id, work.id, work.grant_id, src.generation, next_attempt, now_ts)
    RETURNING id INTO new_build_id;

  INSERT INTO vector_index.leases (tenant_id, job_id, grant_id, build_id, binding_id, source_generation, claim_nonce, attempt_number, claimed_at, expires_at)
    VALUES (sc.tenant_id, work.id, work.grant_id, new_build_id, sc.binding_id, src.generation, claim.claim_nonce, next_attempt, now_ts, new_expires)
    RETURNING vector_index.leases.lease_id, vector_index.leases.lease_token INTO new_lease_id, new_token;

  UPDATE vector_index.jobs jv SET status = 'processing', attempt_count = next_attempt,
    current_lease_id = new_lease_id, current_build_id = new_build_id,
    next_attempt_at = NULL, error_code = NULL, updated_at = now_ts
    WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);

  RETURN QUERY SELECT work.id, work.grant_id, new_build_id, new_lease_id, new_token,
    sc.binding_id, src.generation, src.model_spec_hash, src.version_id,
    src.document_id, src.source_completion_hash, next_attempt, new_expires, 'claimed'::text;
END $$;

-- 單租戶 Worker 有限重試與失敗收斂（鎖序 1..17，取鎖後單次 clock_timestamp() 判定）：
-- 撤權優先於 transient_error/permanent_error/retry_exhausted 收斂為 revoked；次數上限 3 次、退避 5s/10s；過期或身分不符拋 42501，無效原因拋 22023。
CREATE FUNCTION vector_index.retry_job(j uuid, tok uuid, bld uuid, gen uuid, reason text)
RETURNS TABLE (job_status text, attempt_count integer, next_attempt_at timestamptz, outcome_code text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  src_ok boolean := false;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  now_ts timestamptz;
  backoff_at timestamptz;
  final_err text;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR reason IS NULL
     OR reason NOT IN ('transient_error', 'permanent_error') THEN
    RAISE EXCEPTION '向量重試參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  src_ok := FOUND;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing' THEN
    RAISE EXCEPTION '向量工作租約無效或已過期' USING ERRCODE = '42501';
  END IF;
  IF work.current_build_id IS NOT NULL THEN
    SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  END IF;
  IF work.current_lease_id IS NOT NULL THEN
    SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  END IF;

  now_ts := clock_timestamp();
  IF curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts THEN
    RAISE EXCEPTION '向量工作租約無效或已過期' USING ERRCODE = '42501';
  END IF;

  IF NOT src_ok THEN
    UPDATE vector_index.leases SET state = 'revoked', ended_at = now_ts, end_reason = 'authorization_revoked'
      WHERE (tenant_id, lease_id) = (sc.tenant_id, curr_lease.lease_id);
    UPDATE vector_index.builds SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'authorization_revoked'
      WHERE (tenant_id, id) = (sc.tenant_id, curr_build.id);
    UPDATE vector_index.jobs SET status = 'revoked', current_lease_id = NULL, current_build_id = NULL,
      next_attempt_at = NULL, error_code = NULL, revoked_at = now_ts, revoke_reason = 'authorization_revoked', updated_at = now_ts
      WHERE (tenant_id, id) = (sc.tenant_id, work.id);
    RETURN QUERY SELECT 'revoked'::text, work.attempt_count, NULL::timestamptz, 'authorization_revoked'::text;
    RETURN;
  END IF;

  IF reason = 'permanent_error' OR work.attempt_count >= 3 THEN
    final_err := CASE WHEN reason = 'permanent_error' THEN 'permanent_error' ELSE 'retry_exhausted' END;
    UPDATE vector_index.leases SET state = 'failed', ended_at = now_ts, end_reason = final_err
      WHERE (tenant_id, lease_id) = (sc.tenant_id, curr_lease.lease_id);
    UPDATE vector_index.builds SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = final_err
      WHERE (tenant_id, id) = (sc.tenant_id, curr_build.id);
    UPDATE vector_index.jobs SET status = 'failed', current_lease_id = NULL, current_build_id = NULL,
      next_attempt_at = NULL, error_code = final_err, updated_at = now_ts
      WHERE (tenant_id, id) = (sc.tenant_id, work.id);
    RETURN QUERY SELECT 'failed'::text, work.attempt_count, NULL::timestamptz, final_err;
    RETURN;
  END IF;

  backoff_at := now_ts + make_interval(secs => (5 * power(2, work.attempt_count - 1))::integer);
  UPDATE vector_index.leases SET state = 'released_retry', ended_at = now_ts, end_reason = 'retry_scheduled'
    WHERE (tenant_id, lease_id) = (sc.tenant_id, curr_lease.lease_id);
  UPDATE vector_index.builds SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'retry_scheduled'
    WHERE (tenant_id, id) = (sc.tenant_id, curr_build.id);
  UPDATE vector_index.jobs SET status = 'retry_wait', current_lease_id = NULL, current_build_id = NULL,
    next_attempt_at = backoff_at, error_code = 'transient_error', updated_at = now_ts
    WHERE (tenant_id, id) = (sc.tenant_id, work.id);
  RETURN QUERY SELECT 'retry_wait'::text, work.attempt_count, backoff_at, 'retry_scheduled'::text;
END $$;

-- 單租戶 Worker 精確租約取消（僅授予 agent_vector_worker，SECURITY DEFINER）：
-- 設計理由：不呼叫 lock_source() 以避免撤權鎖等待阻塞快速清理，改以完整四維租約身分 (j, tok, bld, gen) + binding 收斂尚未易主之 active 租約；
-- 失敗語意：reason 無效拋 22023，身分／授權閉包不符拋 42501，未命中或已被接手／已結束回 false（絕不傷及新持有人）。
CREATE FUNCTION vector_index.cancel_lease(j uuid, tok uuid, bld uuid, gen uuid, binding uuid, reason text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  now_ts timestamptz;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF reason IS NULL OR reason NOT IN ('cancelled', 'authorization_revoked', 'watchdog_timeout') THEN
    RAISE EXCEPTION '向量取消原因無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR binding IS NULL OR sc.binding_id IS DISTINCT FROM binding THEN
    RETURN false;
  END IF;

  PERFORM FROM vector_index.jobs jv
    JOIN vector_index.admission va ON (va.tenant_id, va.job_id, va.grant_id) = (jv.tenant_id, jv.id, jv.grant_id)
    JOIN vector_index.grants vg ON (vg.tenant_id, vg.id) = (va.tenant_id, va.grant_id)
    JOIN index_auth_grant.accepted ag ON (ag.tenant_id, ag.job_id) = (vg.tenant_id, vg.source_parse_job_id)
    WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) AND ag.generation = gen;
  IF NOT FOUND THEN
    RETURN false;
  END IF;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS NULL OR work.current_lease_id IS NULL THEN
    RETURN false;
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;

  IF curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, binding) THEN
    RETURN false;
  END IF;

  now_ts := clock_timestamp();
  IF reason = 'watchdog_timeout' THEN
    UPDATE vector_index.leases l SET state = 'failed', ended_at = now_ts, end_reason = 'watchdog_timeout'
      WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
    UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'watchdog_timeout'
      WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
    UPDATE vector_index.jobs jv SET status = 'failed', current_lease_id = NULL, current_build_id = NULL,
      next_attempt_at = NULL, error_code = 'watchdog_timeout', updated_at = now_ts
      WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
  ELSE
    UPDATE vector_index.leases l
      SET state = CASE WHEN reason = 'authorization_revoked' THEN 'revoked' ELSE 'cancelled' END,
          ended_at = now_ts, end_reason = reason
      WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
    UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = reason
      WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
    UPDATE vector_index.jobs jv SET status = 'revoked', current_lease_id = NULL, current_build_id = NULL,
      next_attempt_at = NULL, error_code = NULL, revoked_at = now_ts, revoke_reason = reason, updated_at = now_ts
      WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
  END IF;
  RETURN true;
END $$;

-- 單租戶 Worker 唯讀租約對帳（僅授予 agent_vector_worker，SECURITY DEFINER）：供提交回覆不明時以原 binding 與四維租約身分查詢最終狀態。
CREATE FUNCTION vector_index.reconcile_lease(j uuid, tok uuid, bld uuid, gen uuid)
RETURNS TABLE (
  lease_found boolean, lease_state text, end_reason text,
  job_status text, error_code text, revoke_reason text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  l vector_index.leases;
  jv vector_index.jobs;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL THEN
    RAISE EXCEPTION '向量對帳參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO jv FROM vector_index.jobs j2 WHERE (j2.tenant_id, j2.id) = (sc.tenant_id, j) FOR SHARE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT false, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text;
    RETURN;
  END IF;
  SELECT * INTO l FROM vector_index.leases l2
    WHERE (l2.tenant_id, l2.job_id, l2.lease_token, l2.build_id, l2.source_generation, l2.binding_id)
      = (sc.tenant_id, j, tok, bld, gen, sc.binding_id)
    FOR SHARE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT false, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text;
    RETURN;
  END IF;
  RETURN QUERY SELECT true, l.state, l.end_reason, jv.status, jv.error_code, jv.revoke_reason;
END $$;

-- 11. 函式擁有權與最小執行權限矩陣
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA vector_index FROM PUBLIC, agent_runtime, agent_vector_worker;
ALTER FUNCTION vector_index.scope(text) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.lock_source(uuid, uuid) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.worker_ready() OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.candidates() OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.claim(uuid, uuid, integer) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.retry_job(uuid, uuid, uuid, uuid, text) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.cancel_lease(uuid, uuid, uuid, uuid, uuid, text) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.reconcile_lease(uuid, uuid, uuid, uuid) OWNER TO agent_vector_owner;

GRANT EXECUTE ON FUNCTION vector_index.accept_initial(uuid, uuid, text, uuid),
  vector_index.accept_rebuild(uuid, uuid, uuid, uuid, text, uuid) TO agent_runtime;

GRANT USAGE ON SCHEMA vector_index TO agent_vector_worker;
GRANT EXECUTE ON FUNCTION vector_index.worker_ready(),
  vector_index.candidates(),
  vector_index.claim(uuid, uuid, integer),
  vector_index.retry_job(uuid, uuid, uuid, uuid, text),
  vector_index.cancel_lease(uuid, uuid, uuid, uuid, uuid, text),
  vector_index.reconcile_lease(uuid, uuid, uuid, uuid) TO agent_vector_worker;

-- 12. Postflight 雙向閉包、ACL 白名單與函式／觸發器數量驗證
DO $$
DECLARE
  r record;
  core_roles text[] := ARRAY[
    'agent_vector_owner', 'agent_runtime', 'agent_upload_owner',
    'agent_auth_epoch_owner', 'agent_index_owner', 'agent_index_runtime',
    'agent_index_broker', 'agent_index_writer'
  ];
  r_name text;
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_vector_worker' AND NOT rolcanlogin
      AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls) THEN
    RAISE EXCEPTION 'agent_vector_worker 角色屬性異常';
  END IF;
  FOREACH r_name IN ARRAY core_roles LOOP
    IF pg_has_role('agent_vector_worker', r_name, 'MEMBER') OR pg_has_role(r_name, 'agent_vector_worker', 'MEMBER')
       OR pg_has_role('agent_vector_worker', r_name, 'SET') OR pg_has_role(r_name, 'agent_vector_worker', 'SET') THEN
      RAISE EXCEPTION 'agent_vector_worker 不得與核心角色交叉: %', r_name;
    END IF;
  END LOOP;
  IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
      WHERE n.nspname = 'vector_index') <> 17 THEN
    RAISE EXCEPTION 'vector_index 函式數量不符預期';
  END IF;
  IF (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'vector_index' AND NOT t.tgisinternal AND t.tgenabled = 'A') <> 14 THEN
    RAISE EXCEPTION 'vector_index 保護觸發器數量不符預期';
  END IF;
  FOR r IN
    SELECT rolname FROM pg_roles WHERE rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_vector_owner')
  LOOP
    IF has_table_privilege(r.rolname, 'public.document_chunks', 'SELECT,INSERT,UPDATE,DELETE') THEN
      RAISE EXCEPTION '禁止角色取得 document_chunks 權限: %', r.rolname;
    END IF;
  END LOOP;
  IF has_table_privilege('agent_vector_worker', 'public.document_storage_keys', 'SELECT,INSERT,UPDATE,DELETE')
     OR has_function_privilege('agent_vector_worker', 'vector_index.accept_internal(uuid,uuid,uuid,uuid,text,uuid,text)', 'EXECUTE')
     OR has_function_privilege('agent_vector_worker', 'vector_index.scope(text)', 'EXECUTE')
     OR has_function_privilege('agent_vector_worker', 'vector_index.lock_source(uuid,uuid)', 'EXECUTE')
     OR has_function_privilege('agent_vector_worker', 'vector_index.accept_initial(uuid,uuid,text,uuid)', 'EXECUTE')
     OR has_function_privilege('agent_vector_worker', 'vector_index.accept_rebuild(uuid,uuid,uuid,uuid,text,uuid)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.worker_ready()', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.candidates()', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.claim(uuid,uuid,integer)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.retry_job(uuid,uuid,uuid,uuid,text)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.cancel_lease(uuid,uuid,uuid,uuid,uuid,text)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.reconcile_lease(uuid,uuid,uuid,uuid)', 'EXECUTE') THEN
    RAISE EXCEPTION 'agent_runtime 與 agent_vector_worker 函式或表權限發生交叉';
  END IF;
END $$;
