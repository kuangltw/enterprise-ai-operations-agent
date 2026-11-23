-- 正式 Migration：建立雙角色索引消費（agent_index_broker / agent_index_writer）、階段許可與無原文寫回／對帳契約；必須於維護窗口執行。
-- 疊加於 0012_upload_recovery + index_auth_epoch.sql.draft + index_auth_grant.sql.draft 之上。
-- 不修改正式 Alembic 路徑，亦不啟用 document_index_worker.py 的 run_job 或正式 Parser。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.users, public.sessions, public.tenants, public.memberships,
  public.documents, public.document_user_acl, public.document_versions,
  public.document_storage_keys, upload_recovery.attempts, public.document_index_jobs,
  index_auth_grant.accepted IN ACCESS EXCLUSIVE MODE NOWAIT;

DO $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole = current_user::regrole)
     OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.backend_type = 'client backend'
       AND a.usesysid IS DISTINCT FROM current_user::regrole)
     OR EXISTS (SELECT FROM public.document_index_jobs WHERE status <> 'pending' OR attempt_count <> 0)
     OR EXISTS (SELECT FROM pg_class WHERE oid IN (
       'public.users'::regclass, 'public.sessions'::regclass, 'public.tenants'::regclass,
       'public.memberships'::regclass, 'public.documents'::regclass, 'public.document_user_acl'::regclass,
       'public.document_versions'::regclass, 'public.document_storage_keys'::regclass,
       'upload_recovery.attempts'::regclass, 'public.document_index_jobs'::regclass,
       'index_auth_grant.accepted'::regclass, 'index_auth_epoch.history'::regclass,
       'index_auth_epoch.values_seq'::regclass)
       AND ((oid <> 'index_auth_epoch.values_seq'::regclass AND relowner <> current_user::regrole)
         OR (oid = 'index_auth_epoch.values_seq'::regclass AND relowner <> 'agent_auth_epoch_owner'::regrole)
         OR relrowsecurity OR relforcerowsecurity))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole AND (
       pg_has_role(r.oid, current_user::regrole, 'MEMBER') OR
       pg_has_role(r.oid, current_user::regrole, 'SET')))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname IN ('agent_upload_owner', 'agent_auth_epoch_owner')
       AND (r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
       AND r.rolname NOT IN ('agent_upload_owner', 'agent_auth_epoch_owner')
       AND (r.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid = r.oid))
       AND (pg_has_role(r.oid, 'agent_upload_owner'::regrole, 'MEMBER') OR
            pg_has_role(r.oid, 'agent_auth_epoch_owner'::regrole, 'MEMBER')))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname NOT IN ('agent_upload_owner', 'agent_auth_epoch_owner')
       AND pg_has_role('agent_upload_owner'::regrole, r.oid, 'MEMBER'))
     OR to_regnamespace('index_auth_epoch') IS NULL
     OR to_regnamespace('index_auth_grant') IS NULL
     OR NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid = 'upload_recovery.finish(uuid,uuid,uuid,uuid,uuid,uuid,uuid,boolean)'::regprocedure
       AND p.proowner = 'agent_upload_owner'::regrole AND p.prosecdef)
     OR NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid = 'index_auth_epoch.assign_epoch()'::regprocedure
       AND p.proowner = 'agent_auth_epoch_owner'::regrole AND p.prosecdef
       AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
       AND encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') =
         'de9b4f699e48e9949714f86f72b2187a86430c4d6137d3aebd06cffee8edfd9c')
     OR NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid = 'index_auth_grant.protect_accepted()'::regprocedure
       AND p.proowner = current_user::regrole AND NOT p.prosecdef)
     OR EXISTS (SELECT FROM unnest(ARRAY[
       'public.users'::regclass, 'public.tenants'::regclass, 'public.memberships'::regclass,
       'public.documents'::regclass, 'public.document_user_acl'::regclass]) src(oid)
       WHERE NOT EXISTS (SELECT FROM pg_trigger tr WHERE tr.tgrelid = src.oid AND NOT tr.tgisinternal
         AND tr.tgname = 'auth_epoch_assign' AND tr.tgfoid = 'index_auth_epoch.assign_epoch()'::regprocedure
         AND tr.tgenabled = 'A'))
     OR EXISTS (SELECT FROM pg_trigger tr WHERE tr.tgrelid IN (
       'public.users'::regclass, 'public.tenants'::regclass, 'public.memberships'::regclass,
       'public.documents'::regclass, 'public.document_user_acl'::regclass)
       AND ((tr.tgisinternal AND tr.tgenabled <> 'O') OR (NOT tr.tgisinternal AND NOT (
         (tr.tgname = 'auth_epoch_assign' AND tr.tgfoid = 'index_auth_epoch.assign_epoch()'::regprocedure AND tr.tgenabled = 'A') OR
         (tr.tgrelid = 'public.documents'::regclass AND tr.tgname = 'guard_managed_publication'
           AND tr.tgfoid = 'upload_recovery.guard_publication()'::regprocedure AND tr.tgenabled = 'O')))))
     OR (SELECT count(*) FROM pg_trigger tr WHERE tr.tgrelid = 'index_auth_grant.accepted'::regclass
       AND NOT tr.tgisinternal AND tr.tgname IN ('protect_accepted_row', 'protect_accepted_truncate')
       AND tr.tgenabled = 'A') <> 2 THEN
    RAISE EXCEPTION '索引消費原型的隔離、擁有者或既有 epoch/grant 契約不符合條件';
  END IF;
END $$;

CREATE ROLE agent_index_owner NOLOGIN NOSUPERUSER NOBYPASSRLS;
CREATE ROLE agent_index_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS;
CREATE ROLE agent_index_broker NOLOGIN NOSUPERUSER NOBYPASSRLS;
CREATE ROLE agent_index_writer NOLOGIN NOSUPERUSER NOBYPASSRLS;

CREATE SCHEMA index_worker;
REVOKE ALL ON SCHEMA index_worker FROM PUBLIC, agent_runtime, agent_index_runtime;
GRANT USAGE, CREATE ON SCHEMA index_worker TO agent_index_owner;
GRANT USAGE ON SCHEMA index_worker TO agent_index_broker, agent_index_writer;
GRANT USAGE ON SCHEMA public, upload_recovery, index_auth_grant TO agent_index_owner;

-- 供 stage_permits 以複合外鍵直接綁定不可變 grant 來源身分與 5 維授權世代。
ALTER TABLE index_auth_grant.accepted
  ADD CONSTRAINT uq_accepted_stage_permit_auth UNIQUE (
    job_id, tenant_id, document_id, version_id, actor_id, attempt_id, generation, storage_key,
    user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch
  );

-- LOGIN 的名稱、OID、租戶與用途永久綁定；換租戶或換用途須建立全新 LOGIN。
CREATE TABLE index_worker.broker_login_identities (
  login_name name PRIMARY KEY,
  login_oid oid NOT NULL UNIQUE,
  tenant_id uuid NOT NULL REFERENCES public.tenants(id),
  purpose text NOT NULL CHECK (purpose IN ('index_broker', 'index_writer')),
  UNIQUE (login_name, login_oid, tenant_id, purpose)
);
REVOKE ALL ON index_worker.broker_login_identities FROM PUBLIC, agent_runtime, agent_index_runtime, agent_index_broker, agent_index_writer;
GRANT SELECT ON index_worker.broker_login_identities TO agent_index_owner;

CREATE FUNCTION index_worker.protect_login_identity() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  RAISE EXCEPTION '服務登入身分永久綁定初始租戶與用途';
END $$;
CREATE TRIGGER protect_broker_login_identity BEFORE UPDATE OR DELETE ON index_worker.broker_login_identities
  FOR EACH ROW EXECUTE FUNCTION index_worker.protect_login_identity();
CREATE TRIGGER protect_broker_login_identities_truncate BEFORE TRUNCATE ON index_worker.broker_login_identities
  FOR EACH STATEMENT EXECUTE FUNCTION index_worker.protect_login_identity();

-- 永久保留世代；退休後不得刪除或重用，同一身分只能於原租戶與原用途建立新世代。
CREATE TABLE index_worker.broker_bindings (
  binding_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  login_name name NOT NULL,
  login_oid oid NOT NULL,
  tenant_id uuid NOT NULL REFERENCES public.tenants(id),
  purpose text NOT NULL CHECK (purpose IN ('index_broker', 'index_writer')),
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'retired')),
  FOREIGN KEY (login_name, login_oid, tenant_id, purpose)
    REFERENCES index_worker.broker_login_identities (login_name, login_oid, tenant_id, purpose)
);
CREATE UNIQUE INDEX uq_active_broker_login_name ON index_worker.broker_bindings(login_name) WHERE state = 'active';
CREATE UNIQUE INDEX uq_active_broker_login_oid ON index_worker.broker_bindings(login_oid) WHERE state = 'active';
REVOKE ALL ON index_worker.broker_bindings FROM PUBLIC, agent_runtime, agent_index_runtime, agent_index_broker, agent_index_writer;
GRANT SELECT ON index_worker.broker_bindings TO agent_index_owner;
-- SELECT FOR SHARE 需要欄位 UPDATE 權限；僅限不可變識別欄，執行登入不取得此權限。
GRANT UPDATE (login_oid) ON index_worker.broker_bindings TO agent_index_owner;

CREATE FUNCTION index_worker.protect_binding() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP <> 'UPDATE' THEN RAISE EXCEPTION '服務綁定歷史不可刪除'; END IF;
  IF (NEW.binding_id, NEW.login_name, NEW.login_oid, NEW.tenant_id, NEW.purpose)
       IS DISTINCT FROM (OLD.binding_id, OLD.login_name, OLD.login_oid, OLD.tenant_id, OLD.purpose)
     OR OLD.state <> 'active' OR NEW.state <> 'retired' THEN
    RAISE EXCEPTION '服務綁定僅可單向退休';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER protect_broker_binding BEFORE UPDATE OR DELETE ON index_worker.broker_bindings
  FOR EACH ROW EXECUTE FUNCTION index_worker.protect_binding();
CREATE TRIGGER protect_broker_bindings_truncate BEFORE TRUNCATE ON index_worker.broker_bindings
  FOR EACH STATEMENT EXECUTE FUNCTION index_worker.protect_binding();

ALTER TABLE public.document_index_jobs
  ADD COLUMN lease_token uuid,
  ADD COLUMN lease_generation uuid,
  ADD COLUMN lease_expires_at timestamptz,
  ADD COLUMN lease_binding_id uuid REFERENCES index_worker.broker_bindings(binding_id),
  ADD COLUMN error_code text,
  ADD COLUMN completion_hash text,
  ADD COLUMN next_attempt_at timestamptz,
  ADD CONSTRAINT ck_index_job_lease CHECK (
    (status = 'processing' AND lease_token IS NOT NULL AND lease_generation IS NOT NULL
      AND lease_expires_at IS NOT NULL AND lease_binding_id IS NOT NULL AND completion_hash IS NULL)
    OR (status = 'completed' AND lease_token IS NOT NULL AND lease_generation IS NOT NULL
      AND lease_expires_at IS NOT NULL AND lease_binding_id IS NOT NULL
      AND completion_hash ~ '^[0-9a-f]{64}$')
    OR (status IN ('pending', 'failed') AND lease_token IS NULL AND lease_generation IS NULL
      AND lease_expires_at IS NULL AND lease_binding_id IS NULL AND completion_hash IS NULL)
  );

-- 短期階段許可表：強制綁定工作、租約 token、服務綁定、不可變 grant 來源與 5 維世代。
CREATE TABLE index_worker.stage_permits (
  permit_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  job_id uuid NOT NULL,
  tenant_id uuid NOT NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  actor_id uuid NOT NULL,
  attempt_id uuid NOT NULL,
  storage_key text NOT NULL,
  user_epoch bigint NOT NULL,
  tenant_epoch bigint NOT NULL,
  membership_epoch bigint NOT NULL,
  document_epoch bigint NOT NULL,
  acl_epoch bigint NOT NULL,
  lease_token uuid NOT NULL,
  lease_generation uuid NOT NULL,
  binding_id uuid NOT NULL REFERENCES index_worker.broker_bindings(binding_id),
  stage text NOT NULL CHECK (stage IN ('fetch', 'parse')),
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'completed', 'consumed', 'revoked', 'expired')),
  issued_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL,
  lease_expires_at timestamptz NOT NULL,
  CHECK (expires_at > issued_at AND expires_at <= lease_expires_at),
  FOREIGN KEY (job_id, tenant_id, version_id)
    REFERENCES public.document_index_jobs(id, tenant_id, document_version_id) ON DELETE RESTRICT,
  FOREIGN KEY (
    job_id, tenant_id, document_id, version_id, actor_id, attempt_id, lease_generation, storage_key,
    user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch
  ) REFERENCES index_auth_grant.accepted (
    job_id, tenant_id, document_id, version_id, actor_id, attempt_id, generation, storage_key,
    user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch
  ) ON DELETE RESTRICT
);
CREATE UNIQUE INDEX uq_active_stage_permit ON index_worker.stage_permits(job_id, lease_token) WHERE state = 'active';
REVOKE ALL ON index_worker.stage_permits FROM PUBLIC, agent_runtime, agent_index_runtime, agent_index_broker, agent_index_writer;
GRANT SELECT, INSERT ON index_worker.stage_permits TO agent_index_owner;
GRANT UPDATE (state, expires_at) ON index_worker.stage_permits TO agent_index_owner;

CREATE FUNCTION index_worker.protect_stage_permit() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP <> 'UPDATE' THEN
    RAISE EXCEPTION '階段許可歷史不可刪除或清空';
  END IF;
  IF (NEW.permit_id, NEW.job_id, NEW.tenant_id, NEW.document_id, NEW.version_id, NEW.actor_id,
      NEW.attempt_id, NEW.storage_key, NEW.user_epoch, NEW.tenant_epoch, NEW.membership_epoch,
      NEW.document_epoch, NEW.acl_epoch, NEW.lease_token, NEW.lease_generation,
      NEW.binding_id, NEW.stage, NEW.issued_at, NEW.lease_expires_at)
     IS DISTINCT FROM
     (OLD.permit_id, OLD.job_id, OLD.tenant_id, OLD.document_id, OLD.version_id, OLD.actor_id,
      OLD.attempt_id, OLD.storage_key, OLD.user_epoch, OLD.tenant_epoch, OLD.membership_epoch,
      OLD.document_epoch, OLD.acl_epoch, OLD.lease_token, OLD.lease_generation,
      OLD.binding_id, OLD.stage, OLD.issued_at, OLD.lease_expires_at) THEN
    RAISE EXCEPTION '階段許可不可變識別欄禁止修改';
  END IF;
  IF OLD.state <> 'active' THEN
    RAISE EXCEPTION '階段許可終態不可逆轉';
  END IF;
  IF NEW.state = 'active' THEN
    IF NEW.expires_at < OLD.expires_at OR NEW.expires_at > OLD.lease_expires_at THEN
      RAISE EXCEPTION '階段許可續發期限無效';
    END IF;
  ELSIF NEW.state IN ('completed', 'consumed', 'revoked', 'expired') THEN
    IF NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
      RAISE EXCEPTION '階段許可終態轉換不得改動到期時間';
    END IF;
  ELSE
    RAISE EXCEPTION '無效的階段許可狀態';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER protect_stage_permit_row BEFORE UPDATE OR DELETE ON index_worker.stage_permits
  FOR EACH ROW EXECUTE FUNCTION index_worker.protect_stage_permit();
CREATE TRIGGER protect_stage_permits_truncate BEFORE TRUNCATE ON index_worker.stage_permits
  FOR EACH STATEMENT EXECUTE FUNCTION index_worker.protect_stage_permit();

CREATE TABLE public.document_chunks (
  namespace text GENERATED ALWAYS AS ('documents'::text) STORED,
  tenant_id uuid NOT NULL,
  document_id uuid NOT NULL,
  document_version_id uuid NOT NULL,
  generation uuid NOT NULL,
  chunk_index integer NOT NULL CHECK (chunk_index BETWEEN 0 AND 999),
  page_start integer NOT NULL CHECK (page_start BETWEEN 1 AND 100),
  page_end integer NOT NULL CHECK (page_end BETWEEN page_start AND 100),
  content text NOT NULL CHECK (length(btrim(content)) > 0 AND octet_length(content) <= 16384),
  content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
  parser_version text NOT NULL CHECK (length(parser_version) BETWEEN 1 AND 128),
  chunker_version text NOT NULL CHECK (length(chunker_version) BETWEEN 1 AND 128),
  PRIMARY KEY (tenant_id, document_version_id, chunk_index),
  FOREIGN KEY (tenant_id, document_id, document_version_id)
    REFERENCES public.document_versions (tenant_id, document_id, id),
  FOREIGN KEY (namespace, tenant_id, document_id, document_version_id, generation)
    REFERENCES public.document_storage_keys (namespace, tenant_id, document_id, document_version_id, generation)
);
REVOKE ALL ON public.document_chunks FROM PUBLIC, agent_runtime, agent_index_runtime, agent_index_broker, agent_index_writer;

-- 收斂 agent_index_owner 權限：FOR SHARE 僅授權主鍵/識別欄，不開放安全決策欄位 UPDATE。
GRANT SELECT ON public.users, public.tenants, public.memberships, public.documents,
  public.document_user_acl, public.document_versions, public.document_storage_keys,
  public.document_index_jobs, upload_recovery.attempts, index_auth_grant.accepted TO agent_index_owner;
GRANT UPDATE (id) ON public.users, public.tenants, public.documents, public.document_versions,
  upload_recovery.attempts TO agent_index_owner;
GRANT UPDATE (tenant_id) ON public.memberships TO agent_index_owner;
GRANT UPDATE (document_id) ON public.document_user_acl TO agent_index_owner;
GRANT UPDATE (storage_key) ON public.document_storage_keys TO agent_index_owner;
GRANT UPDATE (status, attempt_count, lease_token, lease_generation, lease_expires_at,
  lease_binding_id, error_code, completion_hash, next_attempt_at)
  ON public.document_index_jobs TO agent_index_owner;
GRANT INSERT ON public.document_chunks TO agent_index_owner;

-- 確認目前連線符合單租戶、單用途且無越權的隔離服務身分，並回傳 (tenant_id, binding_id)。
CREATE FUNCTION index_worker.scope(expected_purpose text)
RETURNS TABLE (tenant_id uuid, binding_id uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  expected_role text;
  t uuid;
  b uuid;
BEGIN
  -- 共同鎖序 1：必須先於讀取綁定與業務表取得。
  PERFORM pg_advisory_xact_lock_shared(1201201);
  expected_role := CASE
    WHEN expected_purpose = 'index_broker' THEN 'agent_index_broker'
    WHEN expected_purpose = 'index_writer' THEN 'agent_index_writer'
    ELSE NULL
  END;
  IF expected_role IS NULL
     OR current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR current_setting('role') <> 'none'
     OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname = session_user AND rolcanlogin
       AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb
       AND NOT rolbypassrls AND NOT rolreplication)
     OR NOT pg_has_role(session_user, expected_role, 'USAGE')
     OR pg_has_role(session_user, expected_role, 'SET')
     OR NOT EXISTS (SELECT FROM pg_auth_members am
       JOIN pg_roles gr ON gr.oid = am.roleid AND gr.rolname = expected_role
       JOIN pg_roles lr ON lr.oid = am.member AND lr.rolname = session_user
       WHERE am.inherit_option AND NOT am.set_option AND NOT am.admin_option)
     OR EXISTS (SELECT FROM pg_auth_members am JOIN pg_roles lr ON lr.oid = am.member
       WHERE lr.rolname = session_user AND (am.set_option OR am.admin_option))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname NOT IN (session_user, expected_role)
       AND pg_has_role(session_user, r.oid, 'MEMBER'))
     OR EXISTS (
       SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE ((n.nspname = 'public' AND c.relname IN (
         'users', 'sessions', 'tenants', 'memberships', 'documents', 'document_user_acl',
         'document_acl', 'document_versions', 'document_storage_keys', 'document_index_jobs',
         'document_chunks'))
         OR (n.nspname = 'upload_recovery' AND c.relname = 'attempts')
         OR (n.nspname = 'index_auth_grant' AND c.relname = 'accepted')
         OR (n.nspname = 'index_auth_epoch' AND c.relname = 'history')
         OR (n.nspname = 'index_worker' AND c.relname IN ('broker_bindings', 'broker_login_identities', 'stage_permits')))
         AND (has_table_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
           OR has_any_column_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')))
     OR EXISTS (
       SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'index_auth_epoch' AND c.relname = 'values_seq'
         AND has_sequence_privilege(session_user, c.oid, 'USAGE,SELECT,UPDATE'))
     OR has_schema_privilege(session_user, 'public', 'CREATE')
     OR has_schema_privilege(session_user, 'index_worker', 'CREATE')
     OR has_schema_privilege(session_user, 'upload_recovery', 'CREATE')
     OR has_schema_privilege(session_user, 'index_auth_grant', 'USAGE,CREATE')
     OR has_schema_privilege(session_user, 'index_auth_epoch', 'USAGE,CREATE') THEN
    RAISE EXCEPTION '索引服務登入權限不符合隔離條件' USING ERRCODE = '42501';
  END IF;

  -- 共同鎖序 2：鎖定活躍綁定列並比對永久登入身分。
  SELECT m.tenant_id, m.binding_id INTO t, b
    FROM index_worker.broker_bindings m
    JOIN index_worker.broker_login_identities i
      ON (i.login_name, i.login_oid, i.tenant_id, i.purpose) = (m.login_name, m.login_oid, m.tenant_id, m.purpose)
    JOIN pg_roles r ON r.oid = m.login_oid AND r.rolname = m.login_name
    WHERE r.rolname = session_user AND m.purpose = expected_purpose AND m.state = 'active'
    FOR SHARE OF m;
  IF t IS NULL OR b IS NULL THEN
    RAISE EXCEPTION '索引服務登入未綁定有效租戶或用途' USING ERRCODE = '42501';
  END IF;
  RETURN QUERY SELECT t, b;
END $$;

-- 嚴格依不可變 grant 與共同鎖序 3..12 驗證原發起者權限、5 維 epoch 與 live 儲存鍵；無 grant 一律拒絕。
CREATE FUNCTION index_worker.lock_source(t uuid, j uuid)
RETURNS TABLE (
  document_id uuid, version_id uuid, generation uuid, storage_key text,
  digest text, expected_size integer, actor_id uuid, attempt_id uuid,
  user_epoch bigint, tenant_epoch bigint, membership_epoch bigint,
  document_epoch bigint, acl_epoch bigint
)
-- 必須使用 INVOKER：即使錯誤授予 EXECUTE，也不得透過此內部函式取得 owner 權限。
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  g index_auth_grant.accepted;
  v public.document_versions;
  size_bytes integer;
BEGIN
  -- 讀取不可變快照，不鎖定也不推導可變 owner_id。
  SELECT * INTO g FROM index_auth_grant.accepted ag
    WHERE ag.job_id = j AND ag.tenant_id = t;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  -- 共同鎖序 3..12（全部僅取 FOR SHARE，嚴格序列化撤權但不阻塞同文件他版操作）。
  PERFORM FROM public.users u
    WHERE u.id = g.actor_id AND u.status = 'active' AND u.auth_epoch = g.user_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM public.tenants tn
    WHERE tn.id = t AND tn.status = 'active' AND tn.auth_epoch = g.tenant_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM public.memberships m
    WHERE (m.tenant_id, m.user_id) = (t, g.actor_id)
      AND m.role IN ('admin', 'manager', 'staff')
      AND m.auth_epoch = g.membership_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  PERFORM FROM public.documents d
    WHERE (d.tenant_id, d.id, d.owner_id, d.status) = (t, g.document_id, g.actor_id, 'active')
      AND d.auth_epoch = g.document_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  -- 本切片保守政策：必須具備直接 document_user_acl，不採計角色級 document_acl。
  PERFORM FROM public.document_user_acl acl
    WHERE (acl.tenant_id, acl.document_id, acl.user_id) = (t, g.document_id, g.actor_id)
      AND acl.auth_epoch = g.acl_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  SELECT dv.* INTO v FROM public.document_versions dv
    WHERE (dv.tenant_id, dv.document_id, dv.id) = (t, g.document_id, g.version_id) FOR SHARE;
  IF NOT FOUND OR NOT v.recovery_managed OR v.storage_status <> 'stored'
     OR v.storage_namespace IS DISTINCT FROM g.namespace
     OR v.active_storage_key IS DISTINCT FROM g.storage_key
     OR v.storage_generation IS DISTINCT FROM g.generation THEN
    RETURN;
  END IF;

  PERFORM FROM public.document_storage_keys k
    WHERE (k.namespace, k.storage_key, k.tenant_id, k.document_id, k.document_version_id, k.generation, k.state)
        = (g.namespace, g.storage_key, t, g.document_id, g.version_id, g.generation, 'live') FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  SELECT a.expected_size INTO size_bytes FROM upload_recovery.attempts a
    WHERE (a.id, a.tenant_id, a.document_id, a.version_id, a.generation, a.storage_key, a.actor_id, a.state)
        = (g.attempt_id, t, g.document_id, g.version_id, g.generation, g.storage_key, g.actor_id, 'stored') FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;

  RETURN QUERY SELECT
    g.document_id, g.version_id, g.generation, g.storage_key, v.sha256::text, size_bytes,
    g.actor_id, g.attempt_id, g.user_epoch, g.tenant_epoch, g.membership_epoch,
    g.document_epoch, g.acl_epoch;
END $$;

-- 計算確定性 chunks 完成摘要，嚴格防範三值邏輯缺鍵繞過並採 UTF-8 octet_length 計算。
CREATE FUNCTION index_worker.compute_completion_hash(chunks jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  c jsonb;
  k text;
  ps integer;
  pe integer;
  acc text := '';
BEGIN
  IF chunks IS NULL OR jsonb_typeof(chunks) IS DISTINCT FROM 'array'
     OR jsonb_array_length(chunks) NOT BETWEEN 1 AND 1000
     OR octet_length(chunks::text) > 2097152 THEN
    RAISE EXCEPTION '區塊負載超出限制或格式無效' USING ERRCODE = '22023';
  END IF;
  FOR c IN SELECT value FROM jsonb_array_elements(chunks) LOOP
    IF c IS NULL OR jsonb_typeof(c) IS DISTINCT FROM 'object'
       OR NOT (c ?& ARRAY['page_start', 'page_end', 'content', 'parser_version', 'chunker_version']) THEN
      RAISE EXCEPTION '區塊元素結構無效或缺少必要欄位' USING ERRCODE = '22023';
    END IF;
    FOR k IN SELECT key FROM jsonb_object_keys(c) AS key LOOP
      IF k NOT IN ('page_start', 'page_end', 'content', 'parser_version', 'chunker_version') THEN
        RAISE EXCEPTION '區塊包含未宣告欄位' USING ERRCODE = '22023';
      END IF;
    END LOOP;
    IF jsonb_typeof(c->'page_start') IS DISTINCT FROM 'number'
       OR jsonb_typeof(c->'page_end') IS DISTINCT FROM 'number'
       OR (c->>'page_start') IS NULL OR (c->>'page_start') !~ '^[0-9]{1,3}$'
       OR (c->>'page_end') IS NULL OR (c->>'page_end') !~ '^[0-9]{1,3}$'
       OR jsonb_typeof(c->'content') IS DISTINCT FROM 'string'
       OR jsonb_typeof(c->'parser_version') IS DISTINCT FROM 'string'
       OR jsonb_typeof(c->'chunker_version') IS DISTINCT FROM 'string' THEN
      RAISE EXCEPTION '區塊欄位型別無效' USING ERRCODE = '22023';
    END IF;
    ps := (c->>'page_start')::integer;
    pe := (c->>'page_end')::integer;
    IF ps < 1 OR ps > 100 OR pe < ps OR pe > 100
       OR (c->>'content') IS NULL OR length(btrim(c->>'content')) = 0 OR octet_length(c->>'content') > 16384
       OR (c->>'parser_version') IS NULL OR length(c->>'parser_version') NOT BETWEEN 1 AND 128
       OR (c->>'chunker_version') IS NULL OR length(c->>'chunker_version') NOT BETWEEN 1 AND 128 THEN
      RAISE EXCEPTION '區塊欄位數值超出契約範圍' USING ERRCODE = '22023';
    END IF;
    acc := acc || format(
      '%s:%s:%s:%s:%s:%s;',
      ps, pe,
      octet_length(c->>'content'),
      encode(sha256(convert_to(c->>'content', 'UTF8')), 'hex'),
      octet_length(c->>'parser_version') || ':' || (c->>'parser_version'),
      octet_length(c->>'chunker_version') || ':' || (c->>'chunker_version')
    );
  END LOOP;
  RETURN encode(sha256(convert_to(acc, 'UTF8')), 'hex');
END $$;

CREATE FUNCTION index_worker.broker_ready() RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  PERFORM index_worker.scope('index_broker');
  RETURN true;
END $$;

-- 提示不構成授權：只列出具備不可變 accepted grant 的候選工作；無 grant 舊工作永不列入。
CREATE FUNCTION index_worker.candidates() RETURNS TABLE (job_id uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE sc record;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  SELECT * INTO sc FROM index_worker.scope('index_broker');
  RETURN QUERY SELECT ij.id
    FROM public.document_index_jobs ij
    JOIN index_auth_grant.accepted g
      ON (g.job_id, g.tenant_id, g.version_id) = (ij.id, ij.tenant_id, ij.document_version_id)
    WHERE ij.tenant_id = sc.tenant_id
      AND ((ij.status = 'pending' AND (ij.next_attempt_at IS NULL OR ij.next_attempt_at <= clock_timestamp()))
        OR (ij.status = 'processing' AND ij.lease_expires_at <= clock_timestamp()))
    ORDER BY ij.created_at, ij.id LIMIT 100;
END $$;

CREATE FUNCTION index_worker.claim(j uuid)
RETURNS TABLE (job_id uuid, document_id uuid, version_id uuid, generation uuid, storage_key text,
               digest text, expected_size integer, token uuid, binding_id uuid, expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work public.document_index_jobs;
  has_grant boolean;
  tok uuid;
  expiry timestamptz;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  SELECT * INTO sc FROM index_worker.scope('index_broker');
  SELECT EXISTS(SELECT FROM index_auth_grant.accepted ag WHERE ag.job_id = j AND ag.tenant_id = sc.tenant_id)
    INTO has_grant;
  IF NOT has_grant THEN
    -- 既有無 grant 工作維持隔離不動，不得自動標記或補發授權。
    RETURN;
  END IF;

  SELECT * INTO src FROM index_worker.lock_source(sc.tenant_id, j);
  SELECT * INTO work FROM public.document_index_jobs ij
    WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status IN ('completed', 'failed')
     OR (work.status = 'pending' AND work.next_attempt_at > clock_timestamp())
     OR (work.status = 'processing' AND work.lease_expires_at > clock_timestamp()) THEN
    RETURN;
  END IF;

  -- 殘留的活躍階段許可於授權撤銷時標記 revoked，其餘過期重領標記 expired。
  UPDATE index_worker.stage_permits sp
    SET state = CASE WHEN src.version_id IS NULL THEN 'revoked' ELSE 'expired' END
    WHERE sp.job_id = j AND sp.state = 'active';

  IF src.version_id IS NULL OR work.attempt_count >= 3 THEN
    UPDATE public.document_index_jobs SET status = 'failed', lease_token = NULL,
      lease_generation = NULL, lease_expires_at = NULL, lease_binding_id = NULL,
      error_code = CASE WHEN src.version_id IS NULL THEN 'authorization_revoked' ELSE 'unavailable_or_exhausted' END,
      next_attempt_at = NULL
      WHERE id = j AND tenant_id = sc.tenant_id;
    RETURN;
  END IF;

  tok := gen_random_uuid();
  expiry := clock_timestamp() + interval '2 minutes';
  UPDATE public.document_index_jobs SET status = 'processing', attempt_count = attempt_count + 1,
    lease_token = tok, lease_generation = src.generation, lease_expires_at = expiry,
    lease_binding_id = sc.binding_id, error_code = NULL, next_attempt_at = NULL
    WHERE id = j AND tenant_id = sc.tenant_id;
  RETURN QUERY SELECT j, src.document_id, src.version_id, src.generation, src.storage_key,
    src.digest, src.expected_size, tok, sc.binding_id, expiry;
END $$;

-- 核發短期階段許可（'fetch' -> 'parse'）；撤權拒絕時回傳 42501，呼叫端須另呼叫 cancel_job 持久收斂。
CREATE FUNCTION index_worker.issue_stage_permit(
  j uuid, token uuid, gen uuid, target_stage text, ttl_seconds integer DEFAULT 30, prev_permit_id uuid DEFAULT NULL
) RETURNS TABLE (permit_id uuid, stage text, issued_at timestamptz, expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work public.document_index_jobs;
  prev_p index_worker.stage_permits;
  now_ts timestamptz;
  p_exp timestamptz;
  p_id uuid;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF target_stage NOT IN ('fetch', 'parse') OR ttl_seconds IS NULL OR ttl_seconds NOT BETWEEN 1 AND 60 THEN
    RAISE EXCEPTION '階段許可請求參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM index_worker.scope('index_broker');
  SELECT * INTO src FROM index_worker.lock_source(sc.tenant_id, j);
  SELECT * INTO work FROM public.document_index_jobs ij
    WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j) FOR UPDATE;

  IF NOT FOUND OR work.status <> 'processing'
     OR work.lease_token IS DISTINCT FROM token
     OR work.lease_generation IS DISTINCT FROM gen
     OR work.lease_binding_id IS DISTINCT FROM sc.binding_id THEN
    RAISE EXCEPTION '工作租約或服務綁定世代不符' USING ERRCODE = '42501';
  END IF;

  IF src.version_id IS NULL THEN
    RAISE EXCEPTION '授權已撤銷' USING ERRCODE = '42501';
  END IF;

  now_ts := clock_timestamp();
  IF work.lease_expires_at <= now_ts THEN
    RAISE EXCEPTION '工作租約已過期' USING ERRCODE = '42501';
  END IF;

  IF target_stage = 'fetch' THEN
    IF prev_permit_id IS NOT NULL OR EXISTS (
      SELECT FROM index_worker.stage_permits sp WHERE sp.job_id = j AND sp.lease_token = token
    ) THEN
      RAISE EXCEPTION '不允許重複或跨序核發 fetch 許可' USING ERRCODE = '42501';
    END IF;
  ELSE
    IF prev_permit_id IS NULL THEN
      RAISE EXCEPTION '核發 parse 許可須提供有效 fetch 許可' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO prev_p FROM index_worker.stage_permits sp
      WHERE sp.permit_id = prev_permit_id AND sp.job_id = j AND sp.tenant_id = sc.tenant_id
        AND sp.lease_token = token AND sp.lease_generation = gen AND sp.binding_id = sc.binding_id
        AND sp.stage = 'fetch' AND sp.state = 'active' FOR UPDATE;
    IF NOT FOUND OR prev_p.expires_at <= now_ts THEN
      RAISE EXCEPTION '前階段 fetch 許可無效或已過期' USING ERRCODE = '42501';
    END IF;
    UPDATE index_worker.stage_permits SET state = 'completed' WHERE index_worker.stage_permits.permit_id = prev_p.permit_id;
  END IF;

  p_exp := LEAST(now_ts + make_interval(secs => ttl_seconds), work.lease_expires_at);
  IF p_exp <= now_ts THEN
    RAISE EXCEPTION '剩餘租約不足以核發階段許可' USING ERRCODE = '42501';
  END IF;

  INSERT INTO index_worker.stage_permits(
    job_id, tenant_id, document_id, version_id, actor_id, attempt_id, storage_key,
    user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch,
    lease_token, lease_generation, binding_id, stage, state,
    issued_at, expires_at, lease_expires_at
  ) VALUES (
    j, sc.tenant_id, src.document_id, src.version_id, src.actor_id, src.attempt_id, src.storage_key,
    src.user_epoch, src.tenant_epoch, src.membership_epoch, src.document_epoch, src.acl_epoch,
    token, gen, sc.binding_id, target_stage, 'active',
    now_ts, p_exp, work.lease_expires_at
  ) RETURNING index_worker.stage_permits.permit_id INTO p_id;

  RETURN QUERY SELECT p_id, target_stage, now_ts, p_exp;
END $$;

-- 有界續發階段許可；撤權拒絕時回傳 42501，呼叫端須另呼叫 cancel_job 持久收斂。
CREATE FUNCTION index_worker.renew_stage_permit(
  j uuid, token uuid, gen uuid, p_id uuid, ttl_seconds integer DEFAULT 30
) RETURNS timestamptz
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work public.document_index_jobs;
  p index_worker.stage_permits;
  now_ts timestamptz;
  new_exp timestamptz;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF ttl_seconds IS NULL OR ttl_seconds NOT BETWEEN 1 AND 60 THEN
    RAISE EXCEPTION '續發時間參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM index_worker.scope('index_broker');
  SELECT * INTO src FROM index_worker.lock_source(sc.tenant_id, j);
  SELECT * INTO work FROM public.document_index_jobs ij
    WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j) FOR UPDATE;

  IF NOT FOUND OR work.status <> 'processing'
     OR work.lease_token IS DISTINCT FROM token
     OR work.lease_generation IS DISTINCT FROM gen
     OR work.lease_binding_id IS DISTINCT FROM sc.binding_id THEN
    RAISE EXCEPTION '工作租約或綁定世代不符' USING ERRCODE = '42501';
  END IF;

  IF src.version_id IS NULL THEN
    RAISE EXCEPTION '授權已撤銷' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO p FROM index_worker.stage_permits sp
    WHERE sp.permit_id = p_id AND sp.job_id = j AND sp.tenant_id = sc.tenant_id
      AND sp.lease_token = token AND sp.lease_generation = gen AND sp.binding_id = sc.binding_id
      AND sp.state = 'active' FOR UPDATE;
  now_ts := clock_timestamp();
  IF NOT FOUND OR work.lease_expires_at <= now_ts OR p.expires_at <= now_ts THEN
    RAISE EXCEPTION '階段許可無效或已過期' USING ERRCODE = '42501';
  END IF;

  new_exp := LEAST(GREATEST(p.expires_at, now_ts + make_interval(secs => ttl_seconds)), work.lease_expires_at);
  UPDATE index_worker.stage_permits SET expires_at = new_exp WHERE permit_id = p_id;
  RETURN new_exp;
END $$;

-- 專用寫回執行者 (agent_index_writer) 完成寫回：單次時鐘判定期限並以單一集合寫入原子轉為 completed。
CREATE FUNCTION index_worker.finish(j uuid, token uuid, gen uuid, p_id uuid, chunks jsonb) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  hint_binding uuid;
  src record;
  work public.document_index_jobs;
  p index_worker.stage_permits;
  c_hash text;
  now_ts timestamptz;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  -- 先預檢結構與計算確定性雜湊，避免觸發 CHECK 違規或帶出原文。
  c_hash := index_worker.compute_completion_hash(chunks);

  -- 共同鎖序 1..2：先鎖定 writer 綁定，再依無鎖 hint 鎖定 lease 所屬 broker 綁定。
  SELECT * INTO sc FROM index_worker.scope('index_writer');
  SELECT ij.lease_binding_id INTO hint_binding
    FROM public.document_index_jobs ij WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j);
  IF hint_binding IS NOT NULL THEN
    PERFORM FROM index_worker.broker_bindings mb
      WHERE mb.binding_id = hint_binding AND mb.tenant_id = sc.tenant_id
        AND mb.purpose = 'index_broker' AND mb.state = 'active' FOR SHARE;
    IF NOT FOUND THEN
      RAISE EXCEPTION '工作所屬 broker 綁定已退休或無效' USING ERRCODE = '42501';
    END IF;
  END IF;

  -- 共同鎖序 3..12：鎖定不可變 grant 來源、5 維 epoch 與 live 儲存鍵。
  SELECT * INTO src FROM index_worker.lock_source(sc.tenant_id, j);
  -- 共同鎖序 13..14：鎖定工作列與 parse 階段許可。
  SELECT * INTO work FROM public.document_index_jobs ij
    WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.lease_token IS DISTINCT FROM token
     OR work.lease_generation IS DISTINCT FROM gen
     OR work.lease_binding_id IS DISTINCT FROM hint_binding
     OR work.lease_binding_id IS NULL THEN
    RAISE EXCEPTION '工作租約、世代或服務綁定不符' USING ERRCODE = '42501';
  END IF;

  IF work.status = 'completed' THEN
    IF work.completion_hash IS DISTINCT FROM c_hash THEN
      RAISE EXCEPTION '重播結果不一致' USING ERRCODE = '22023';
    END IF;
    RETURN c_hash;
  END IF;

  IF src.version_id IS NULL OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION '工作授權或儲存世代失效' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO p FROM index_worker.stage_permits sp
    WHERE sp.permit_id = p_id AND sp.job_id = j AND sp.tenant_id = sc.tenant_id
      AND sp.lease_token = token AND sp.lease_generation = gen AND sp.binding_id = hint_binding
      AND sp.stage = 'parse' AND sp.state = 'active' FOR UPDATE;

  -- 取得全部列鎖後僅取單次時鐘，判定是否於租約及階段許可期限內接受完成轉移。
  now_ts := clock_timestamp();
  IF NOT FOUND OR work.status <> 'processing'
     OR work.lease_expires_at <= now_ts OR p.expires_at <= now_ts THEN
    RAISE EXCEPTION '租約或 parse 階段許可已失效' USING ERRCODE = '42501';
  END IF;

  INSERT INTO public.document_chunks (
    tenant_id, document_id, document_version_id, generation,
    chunk_index, page_start, page_end, content, content_hash, parser_version, chunker_version
  )
  SELECT
    sc.tenant_id, src.document_id, src.version_id, gen,
    (t.ord - 1)::integer, (t.c->>'page_start')::integer, (t.c->>'page_end')::integer,
    t.c->>'content', encode(sha256(convert_to(t.c->>'content', 'UTF8')), 'hex'),
    t.c->>'parser_version', t.c->>'chunker_version'
  FROM jsonb_array_elements(chunks) WITH ORDINALITY AS t(c, ord);

  UPDATE index_worker.stage_permits SET state = 'consumed' WHERE permit_id = p_id;
  UPDATE public.document_index_jobs SET status = 'completed', error_code = NULL,
    completion_hash = c_hash WHERE id = j AND tenant_id = sc.tenant_id;
  RETURN c_hash;
END $$;

-- 無原文對帳入口：僅核對既有寫回結果之確定性雜湊，絕不重送原文，亦不改變任何狀態。
CREATE FUNCTION index_worker.reconcile_completion(j uuid, token uuid, gen uuid, expected_hash text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  caller_purpose text;
  sc record;
  work public.document_index_jobs;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF expected_hash IS NULL OR expected_hash !~ '^[0-9a-f]{64}$' THEN
    RAISE EXCEPTION '對帳雜湊格式無效' USING ERRCODE = '22023';
  END IF;
  caller_purpose := CASE
    WHEN pg_has_role(session_user, 'agent_index_writer', 'USAGE') THEN 'index_writer'
    ELSE 'index_broker'
  END;
  SELECT * INTO sc FROM index_worker.scope(caller_purpose);
  SELECT * INTO work FROM public.document_index_jobs ij
    WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j) FOR SHARE;
  IF NOT FOUND OR work.lease_token IS DISTINCT FROM token OR work.lease_generation IS DISTINCT FROM gen THEN
    RETURN 'not_completed';
  END IF;
  IF caller_purpose = 'index_broker' AND work.lease_binding_id IS DISTINCT FROM sc.binding_id THEN
    RETURN 'not_completed';
  END IF;
  IF work.status = 'completed' THEN
    RETURN CASE WHEN work.completion_hash = expected_hash THEN 'completed_match' ELSE 'completed_mismatch' END;
  END IF;
  RETURN 'not_completed';
END $$;

CREATE FUNCTION index_worker.fail(j uuid, token uuid, gen uuid, reason text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work public.document_index_jobs;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  SELECT * INTO sc FROM index_worker.scope('index_broker');
  SELECT * INTO src FROM index_worker.lock_source(sc.tenant_id, j);
  SELECT * INTO work FROM public.document_index_jobs ij
    WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing'
     OR work.lease_token IS DISTINCT FROM token
     OR work.lease_generation IS DISTINCT FROM gen
     OR work.lease_binding_id IS DISTINCT FROM sc.binding_id
     OR work.lease_expires_at <= clock_timestamp()
     OR reason IS NULL OR reason NOT IN ('invalid_pdf', 'no_text', 'limit', 'transient') THEN
    RAISE EXCEPTION '工作失敗回報無效' USING ERRCODE = '42501';
  END IF;

  UPDATE index_worker.stage_permits sp SET state = CASE WHEN src.version_id IS NULL THEN 'revoked' ELSE 'expired' END
    WHERE sp.job_id = j AND sp.state = 'active';

  IF src.version_id IS NULL THEN
    UPDATE public.document_index_jobs SET status = 'failed', lease_token = NULL,
      lease_generation = NULL, lease_expires_at = NULL, lease_binding_id = NULL,
      error_code = 'authorization_revoked', next_attempt_at = NULL
      WHERE id = j AND tenant_id = sc.tenant_id;
    RETURN;
  END IF;

  UPDATE public.document_index_jobs SET status = CASE WHEN reason = 'transient' AND attempt_count < 3
    THEN 'pending' ELSE 'failed' END, lease_token = NULL, lease_generation = NULL,
    lease_expires_at = NULL, lease_binding_id = NULL, error_code = reason,
    next_attempt_at = CASE WHEN reason = 'transient' AND attempt_count < 3
      THEN clock_timestamp() + make_interval(secs => 5 * attempt_count) ELSE NULL END
    WHERE id = j AND tenant_id = sc.tenant_id;
END $$;

-- 受限取消：允許同租戶現行 active broker 取消未完成工作（含已退休綁定），且不覆寫已完成或已失敗狀態。
CREATE FUNCTION index_worker.cancel_job(j uuid, reason text DEFAULT 'cancelled') RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  work public.document_index_jobs;
  has_grant boolean;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF reason IS NULL OR reason NOT IN ('cancelled', 'authorization_revoked', 'watchdog_timeout') THEN
    RAISE EXCEPTION '取消原因無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM index_worker.scope('index_broker');
  SELECT EXISTS(SELECT FROM index_auth_grant.accepted ag WHERE ag.job_id = j AND ag.tenant_id = sc.tenant_id)
    INTO has_grant;
  IF NOT has_grant THEN
    RETURN false;
  END IF;
  SELECT * INTO work FROM public.document_index_jobs ij
    WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status IN ('completed', 'failed') THEN
    RETURN false;
  END IF;
  UPDATE index_worker.stage_permits sp SET state = 'revoked'
    WHERE sp.job_id = j AND sp.state = 'active';
  UPDATE public.document_index_jobs SET status = 'failed', lease_token = NULL,
    lease_generation = NULL, lease_expires_at = NULL, lease_binding_id = NULL,
    error_code = reason, next_attempt_at = NULL
    WHERE id = j AND tenant_id = sc.tenant_id;
  RETURN true;
END $$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA index_worker FROM PUBLIC, agent_runtime, agent_index_runtime, agent_index_broker, agent_index_writer;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA index_worker TO agent_index_owner;
ALTER FUNCTION index_worker.protect_login_identity() OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.protect_binding() OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.protect_stage_permit() OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.scope(text) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.lock_source(uuid, uuid) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.compute_completion_hash(jsonb) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.broker_ready() OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.candidates() OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.claim(uuid) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.issue_stage_permit(uuid, uuid, uuid, text, integer, uuid) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.renew_stage_permit(uuid, uuid, uuid, uuid, integer) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.finish(uuid, uuid, uuid, uuid, jsonb) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.reconcile_completion(uuid, uuid, uuid, text) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.fail(uuid, uuid, uuid, text) OWNER TO agent_index_owner;
ALTER FUNCTION index_worker.cancel_job(uuid, text) OWNER TO agent_index_owner;

GRANT EXECUTE ON FUNCTION index_worker.broker_ready() TO agent_index_broker;
GRANT EXECUTE ON FUNCTION index_worker.candidates() TO agent_index_broker;
GRANT EXECUTE ON FUNCTION index_worker.claim(uuid) TO agent_index_broker;
GRANT EXECUTE ON FUNCTION index_worker.issue_stage_permit(uuid, uuid, uuid, text, integer, uuid) TO agent_index_broker;
GRANT EXECUTE ON FUNCTION index_worker.renew_stage_permit(uuid, uuid, uuid, uuid, integer) TO agent_index_broker;
GRANT EXECUTE ON FUNCTION index_worker.fail(uuid, uuid, uuid, text) TO agent_index_broker;
GRANT EXECUTE ON FUNCTION index_worker.cancel_job(uuid, text) TO agent_index_broker;
GRANT EXECUTE ON FUNCTION index_worker.reconcile_completion(uuid, uuid, uuid, text) TO agent_index_broker, agent_index_writer;
GRANT EXECUTE ON FUNCTION index_worker.finish(uuid, uuid, uuid, uuid, jsonb) TO agent_index_writer;
REVOKE CREATE ON SCHEMA index_worker FROM agent_index_owner;

-- Postflight：核對完整白名單 ACL、雙向角色閉包（含 NOLOGIN 群組交叉繼承與 ADMIN-only）與 NOLOGIN 殘留連線。
DO $$ BEGIN
  IF EXISTS (
    SELECT FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
    WHERE n.nspname = 'index_worker' AND a.grantee <> n.nspowner
      AND NOT (a.grantor = n.nspowner AND NOT a.is_grantable AND a.privilege_type = 'USAGE'
        AND a.grantee IN ('agent_index_owner'::regrole, 'agent_index_broker'::regrole, 'agent_index_writer'::regrole))
  ) OR EXISTS (
    SELECT FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
    WHERE n.nspname = 'index_auth_grant' AND a.grantee <> n.nspowner
      AND NOT (a.grantor = n.nspowner AND NOT a.is_grantable AND a.privilege_type = 'USAGE'
        AND a.grantee IN ('agent_upload_owner'::regrole, 'agent_index_owner'::regrole))
  ) OR EXISTS (
    SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
      LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
    WHERE ((n.nspname = 'index_worker' AND c.relname IN ('broker_bindings', 'broker_login_identities', 'stage_permits'))
       OR (n.nspname = 'public' AND c.relname IN ('document_chunks', 'document_index_jobs'))
       OR (n.nspname = 'index_auth_grant' AND c.relname = 'accepted'))
      AND a.grantee <> c.relowner AND NOT (
        a.grantor = c.relowner AND NOT a.is_grantable AND (
          (n.nspname = 'index_worker' AND c.relname IN ('broker_bindings', 'broker_login_identities')
            AND a.grantee = 'agent_index_owner'::regrole AND a.privilege_type = 'SELECT') OR
          (n.nspname = 'index_worker' AND c.relname = 'stage_permits'
            AND a.grantee = 'agent_index_owner'::regrole AND a.privilege_type IN ('SELECT', 'INSERT')) OR
          (n.nspname = 'public' AND c.relname = 'document_chunks'
            AND a.grantee = 'agent_index_owner'::regrole AND a.privilege_type = 'INSERT') OR
          (n.nspname = 'public' AND c.relname = 'document_index_jobs'
            AND a.grantee IN ('agent_index_owner'::regrole, 'agent_upload_owner'::regrole)
            AND a.privilege_type = 'SELECT') OR
          (n.nspname = 'index_auth_grant' AND c.relname = 'accepted'
            AND a.grantee = 'agent_upload_owner'::regrole AND a.privilege_type IN ('SELECT', 'INSERT')) OR
          (n.nspname = 'index_auth_grant' AND c.relname = 'accepted'
            AND a.grantee = 'agent_index_owner'::regrole AND a.privilege_type = 'SELECT')))
  ) OR EXISTS (
    SELECT FROM pg_attribute col JOIN pg_class c ON c.oid = col.attrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace, LATERAL aclexplode(col.attacl) a
    WHERE ((n.nspname = 'index_worker' AND c.relname IN ('broker_bindings', 'broker_login_identities', 'stage_permits'))
       OR (n.nspname = 'public' AND c.relname IN ('document_chunks', 'document_index_jobs')))
      AND a.grantee <> c.relowner AND NOT (
        a.grantor = c.relowner AND NOT a.is_grantable AND (
          (n.nspname = 'index_worker' AND c.relname = 'broker_bindings' AND col.attname = 'login_oid'
            AND a.grantee = 'agent_index_owner'::regrole AND a.privilege_type = 'UPDATE') OR
          (n.nspname = 'index_worker' AND c.relname = 'stage_permits' AND col.attname IN ('state', 'expires_at')
            AND a.grantee = 'agent_index_owner'::regrole AND a.privilege_type = 'UPDATE') OR
          (n.nspname = 'public' AND c.relname = 'document_index_jobs'
            AND a.grantee = 'agent_index_owner'::regrole AND a.privilege_type = 'UPDATE'
            AND col.attname IN ('status', 'attempt_count', 'lease_token', 'lease_generation',
                                'lease_expires_at', 'lease_binding_id', 'error_code',
                                'completion_hash', 'next_attempt_at')) OR
          (n.nspname = 'public' AND c.relname = 'document_index_jobs'
            AND a.grantee = 'agent_upload_owner'::regrole AND a.privilege_type = 'INSERT'
            AND col.attname IN ('tenant_id', 'document_version_id'))))
  ) OR EXISTS (
    SELECT FROM pg_proc f JOIN pg_namespace n ON n.oid = f.pronamespace,
      LATERAL aclexplode(COALESCE(f.proacl, acldefault('f', f.proowner))) a
    WHERE n.nspname = 'index_worker' AND a.grantee <> f.proowner AND NOT (
      a.grantor = f.proowner AND NOT a.is_grantable AND a.privilege_type = 'EXECUTE' AND (
        a.grantee = 'agent_index_owner'::regrole OR
        (f.proname IN ('broker_ready', 'candidates', 'claim', 'issue_stage_permit',
                       'renew_stage_permit', 'fail', 'cancel_job', 'reconcile_completion')
          AND a.grantee = 'agent_index_broker'::regrole) OR
        (f.proname IN ('finish', 'reconcile_completion')
          AND a.grantee = 'agent_index_writer'::regrole)))
  ) THEN
    RAISE EXCEPTION '索引消費原型 schema、物件或欄位包含非預期 ACL';
  END IF;

  -- 雙向成員閉包（含 NOLOGIN 群組角色交叉繼承與 ADMIN-only）與 NOLOGIN 殘留連線檢查。
  IF EXISTS (
    SELECT FROM pg_roles r WHERE r.rolname IN (
      'agent_index_owner', 'agent_index_runtime', 'agent_index_broker', 'agent_index_writer')
      AND (r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)
  ) OR EXISTS (
    SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
      AND r.rolname NOT IN ('agent_index_owner', 'agent_index_broker', 'agent_index_writer')
      AND (r.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid = r.oid)
           OR r.rolname IN ('agent_runtime', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_runtime'))
      AND (pg_has_role(r.oid, 'agent_index_owner'::regrole, 'MEMBER')
        OR pg_has_role(r.oid, 'agent_index_broker'::regrole, 'MEMBER')
        OR pg_has_role(r.oid, 'agent_index_writer'::regrole, 'MEMBER'))
  ) OR pg_has_role('agent_index_broker', 'agent_index_owner', 'MEMBER')
    OR pg_has_role('agent_index_writer', 'agent_index_owner', 'MEMBER')
    OR pg_has_role('agent_index_broker', 'agent_index_writer', 'MEMBER')
    OR pg_has_role('agent_index_writer', 'agent_index_broker', 'MEMBER')
    OR EXISTS (
    SELECT FROM pg_roles login_role JOIN pg_roles effective_role ON
      (effective_role.oid = login_role.oid
       OR pg_has_role(login_role.oid, effective_role.oid, 'USAGE')
       OR pg_has_role(login_role.oid, effective_role.oid, 'SET')
       OR pg_has_role(login_role.oid, effective_role.oid, 'MEMBER'))
    WHERE (login_role.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid = login_role.oid))
      AND login_role.oid <> current_user::regrole
      AND (
        EXISTS (
          SELECT FROM pg_class c WHERE c.oid IN (
            'public.document_index_jobs'::regclass, 'public.document_chunks'::regclass,
            'index_worker.broker_bindings'::regclass, 'index_worker.broker_login_identities'::regclass,
            'index_worker.stage_permits'::regclass, 'index_auth_grant.accepted'::regclass,
            'index_auth_epoch.history'::regclass)
          AND (has_table_privilege(effective_role.oid, c.oid,
                 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR
               has_any_column_privilege(effective_role.oid, c.oid,
                 'SELECT,INSERT,UPDATE,REFERENCES'))
        )
        OR has_sequence_privilege(effective_role.oid, 'index_auth_epoch.values_seq', 'USAGE,SELECT,UPDATE')
      )
  ) THEN
    RAISE EXCEPTION '登入角色或群組角色具備索引消費敏感資料越權或非預期成員閉包';
  END IF;
END $$;
