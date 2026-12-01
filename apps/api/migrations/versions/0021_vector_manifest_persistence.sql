-- M2-03 0021：建立 DB 可信模型登錄與集合強制綁定、不可變完整 Manifest (`manifest_chunks`) 持久化、重啟操作對帳及多世代 reconcile_build 修正。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '5000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.document_chunks, vector_index.grants, vector_index.jobs, vector_index.admission,
  vector_index.builds, vector_index.leases, vector_index.stage_permits,
  vector_index.manifests, vector_index.operations, vector_index.candidate_heads
  IN ACCESS EXCLUSIVE MODE NOWAIT;

DO $$ BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_prepared_xacts)
     OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid())
     OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole = current_user::regrole)
     OR EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
       AND (pg_has_role(r.oid, current_user::regrole, 'MEMBER') OR pg_has_role(r.oid, current_user::regrole, 'SET')))
     OR EXISTS (SELECT FROM pg_roles r WHERE NOT r.rolsuper
       AND r.oid NOT IN ('pg_read_all_data'::regrole, 'pg_write_all_data'::regrole)
       AND (pg_has_role(r.oid, 'pg_read_all_data', 'MEMBER') OR pg_has_role(r.oid, 'pg_write_all_data', 'MEMBER')))
     OR to_regnamespace('vector_index') IS NULL
     OR to_regclass('vector_index.manifests') IS NULL
     OR to_regclass('vector_index.model_registry') IS NOT NULL
     OR to_regclass('vector_index.manifest_chunks') IS NOT NULL
     OR EXISTS (SELECT 1 FROM vector_index.jobs WHERE status = 'processing')
     OR EXISTS (SELECT 1 FROM vector_index.builds WHERE state IN ('collecting', 'frozen'))
     OR EXISTS (SELECT 1 FROM vector_index.leases WHERE state = 'active')
     OR EXISTS (SELECT 1 FROM vector_index.stage_permits WHERE state = 'active')
     OR EXISTS (SELECT 1 FROM vector_index.manifests)
  THEN
    RAISE EXCEPTION '0021 維護窗口或既有向量狀態前置條件不符';
  END IF;
END $$;

-- 1. 權威模型登錄表（僅超級使用者於 origin 可新增或停用，非特權角色零寫權）
CREATE TABLE vector_index.model_registry (
  model_spec_hash text PRIMARY KEY CHECK (model_spec_hash ~ '^[0-9a-f]{64}$'),
  provider text NOT NULL CHECK (provider ~ '^[A-Za-z0-9._:/-]{1,64}$'),
  model_id text NOT NULL CHECK (model_id ~ '^[A-Za-z0-9._:/-]{1,128}$'),
  revision text NOT NULL CHECK (revision ~ '^[A-Za-z0-9._:/-]{1,128}$' AND lower(btrim(revision)) <> 'latest'),
  dimensions integer NOT NULL CHECK (dimensions BETWEEN 1 AND 65536),
  input_policy text NOT NULL DEFAULT 'reject_over_limit' CHECK (input_policy IN ('reject_over_limit')),
  normalization text NOT NULL DEFAULT 'l2-float32' CHECK (normalization = 'l2-float32'),
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'retired')),
  registered_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX uq_vector_model_registry_prefix12 ON vector_index.model_registry (left(model_spec_hash, 12));
REVOKE ALL ON vector_index.model_registry FROM PUBLIC;
GRANT SELECT ON vector_index.model_registry TO agent_vector_owner;

CREATE FUNCTION vector_index.protect_model_registry() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
    RAISE EXCEPTION '模型登錄不可刪除或清空';
  END IF;
  IF current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
    RAISE EXCEPTION '僅限特權維護窗口變更模型登錄';
  END IF;
  IF TG_OP = 'UPDATE' THEN
    IF (OLD.model_spec_hash, OLD.provider, OLD.model_id, OLD.revision, OLD.dimensions,
        OLD.input_policy, OLD.normalization, OLD.registered_at) IS DISTINCT FROM
       (NEW.model_spec_hash, NEW.provider, NEW.model_id, NEW.revision, NEW.dimensions,
        NEW.input_policy, NEW.normalization, NEW.registered_at)
       OR OLD.state = 'retired' THEN
      RAISE EXCEPTION '模型規格不可變更且停用後不可重啟';
    END IF;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_model_registry() FROM PUBLIC;
CREATE TRIGGER protect_model_registry_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.model_registry
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_model_registry();
CREATE TRIGGER protect_model_registry_truncate BEFORE TRUNCATE ON vector_index.model_registry
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_model_registry();
ALTER TABLE vector_index.model_registry ENABLE ALWAYS TRIGGER protect_model_registry_row;
ALTER TABLE vector_index.model_registry ENABLE ALWAYS TRIGGER protect_model_registry_truncate;

-- 預先登錄已驗證之離線 BAAI/bge-m3 ONNX 模型規格
INSERT INTO vector_index.model_registry (
  model_spec_hash, provider, model_id, revision, dimensions, input_policy, normalization, state
) VALUES (
  '416983be0c46060c5ef1831578ca758911ecc5ee262f79fc46c5326fc8d9c137',
  'onnx-local',
  'BAAI/bge-m3',
  '5617a9f61b028005a4858fdac845db406aefb181',
  1024,
  'reject_over_limit',
  'l2-float32',
  'active'
);

-- 2. 擴充 manifests 重建中繼資料，並新增不可變完整向量清單表 manifest_chunks（不含明文 content）
ALTER TABLE vector_index.manifests
  ADD COLUMN parser_version text NOT NULL CHECK (parser_version ~ '^[A-Za-z0-9._:-]{1,64}$'),
  ADD COLUMN chunker_version text NOT NULL CHECK (chunker_version ~ '^[A-Za-z0-9._:-]{1,64}$'),
  ADD COLUMN dimensions integer NOT NULL CHECK (dimensions BETWEEN 1 AND 65536),
  ADD CONSTRAINT uq_vector_manifests_tenant_mid_bld UNIQUE (tenant_id, manifest_id, build_id);

CREATE TABLE vector_index.manifest_chunks (
  tenant_id uuid NOT NULL,
  manifest_id uuid NOT NULL,
  build_id uuid NOT NULL,
  chunk_index integer NOT NULL CHECK (chunk_index BETWEEN 0 AND 999),
  page_start integer NOT NULL CHECK (page_start >= 1),
  page_end integer NOT NULL CHECK (page_end >= page_start),
  content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
  point_id uuid NOT NULL,
  vector_f32 bytea NOT NULL CHECK (octet_length(vector_f32) BETWEEN 4 AND 262144),
  PRIMARY KEY (tenant_id, build_id, chunk_index),
  UNIQUE (tenant_id, build_id, point_id),
  FOREIGN KEY (tenant_id, manifest_id, build_id)
    REFERENCES vector_index.manifests(tenant_id, manifest_id, build_id) ON DELETE RESTRICT
);
ALTER TABLE vector_index.manifest_chunks ALTER COLUMN vector_f32 SET STORAGE EXTERNAL;
REVOKE ALL ON vector_index.manifest_chunks FROM PUBLIC;
GRANT SELECT, INSERT ON vector_index.manifest_chunks TO agent_vector_owner;
GRANT SELECT (parser_version, chunker_version) ON public.document_chunks TO agent_vector_owner;

CREATE FUNCTION vector_index.protect_manifest_chunks() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  RAISE EXCEPTION '向量清單區塊不可變更或刪除';
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_manifest_chunks() FROM PUBLIC;
CREATE TRIGGER protect_manifest_chunks_row BEFORE UPDATE OR DELETE ON vector_index.manifest_chunks
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_manifest_chunks();
CREATE TRIGGER protect_manifest_chunks_truncate BEFORE TRUNCATE ON vector_index.manifest_chunks
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_manifest_chunks();
ALTER TABLE vector_index.manifest_chunks ENABLE ALWAYS TRIGGER protect_manifest_chunks_row;
ALTER TABLE vector_index.manifest_chunks ENABLE ALWAYS TRIGGER protect_manifest_chunks_truncate;

-- 3. 撤銷舊版無區塊清單凍結函式
REVOKE ALL ON FUNCTION vector_index.record_manifest(uuid, uuid, uuid, uuid, text, integer)
  FROM PUBLIC, agent_runtime, agent_vector_worker;

-- 4. 同步更新 accept_internal 與 scope 權限閉包（保留 0020 精確簽章、SECURITY INVOKER、OWNER TO agent_vector_owner 與零外洩權限）
DROP FUNCTION IF EXISTS vector_index.accept_internal(uuid, uuid, text, text, uuid, uuid, uuid);
CREATE OR REPLACE FUNCTION vector_index.accept_internal(
  t uuid, actor uuid, sess uuid, source_job uuid, model_hash text, request_key uuid, request_kind text
) RETURNS TABLE (grant_id uuid, job_id uuid, outcome text, job_status text)
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  g index_auth_grant.accepted;
  v public.document_versions;
  existing vector_index.grants;
  result_job vector_index.jobs;
  e_user bigint; e_tenant bigint; e_membership bigint; e_document bigint; e_acl bigint;
  expiry timestamptz; now_at timestamptz; source_hash text;
  new_grant uuid; new_job uuid;
BEGIN
  IF t IS NULL OR source_job IS NULL OR request_key IS NULL OR model_hash IS NULL
     OR model_hash !~ '^[0-9a-f]{64}$' OR request_kind NOT IN ('initial', 'rebuild')
     OR (request_kind = 'rebuild' AND (actor IS NULL OR sess IS NULL)) THEN
    RAISE EXCEPTION '向量接受參數無效' USING ERRCODE = '22023';
  END IF;
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR current_setting('role') <> 'none'
     OR NOT EXISTS (SELECT FROM pg_roles r WHERE r.rolname = session_user AND r.rolcanlogin
       AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
     OR NOT pg_has_role(session_user, 'agent_runtime', 'USAGE')
     OR pg_has_role(session_user, 'agent_vector_worker', 'MEMBER')
     OR pg_has_role(session_user, 'agent_vector_worker', 'SET')
     OR pg_has_role(session_user, 'agent_vector_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_upload_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_auth_epoch_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_index_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_index_broker', 'MEMBER')
     OR pg_has_role(session_user, 'agent_index_writer', 'MEMBER')
     OR EXISTS (SELECT FROM pg_roles r WHERE (r.oid = session_user::regrole OR pg_has_role(session_user, r.oid, 'MEMBER'))
       AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
         OR has_schema_privilege(r.oid, 'vector_index', 'CREATE')
         OR has_table_privilege(r.oid, 'vector_index.grants', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.jobs', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.admission', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.worker_login_identities', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.worker_bindings', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.builds', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.leases', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.execution_blocks', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.stage_permits', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.manifests', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.manifest_chunks', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.model_registry', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.operations', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.candidate_heads', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_any_column_privilege(r.oid, 'vector_index.grants', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.jobs', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.admission', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.worker_login_identities', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.worker_bindings', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.builds', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.leases', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.execution_blocks', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.stage_permits', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.manifests', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.manifest_chunks', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.model_registry', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.operations', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.candidate_heads', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'public.document_chunks', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'public.document_storage_keys', 'SELECT,INSERT,UPDATE,REFERENCES')))
     OR has_any_column_privilege(session_user, 'public.document_chunks', 'SELECT,INSERT,UPDATE,REFERENCES')
     OR has_any_column_privilege(session_user, 'public.document_storage_keys', 'SELECT,INSERT,UPDATE,REFERENCES')
     OR has_schema_privilege(session_user, 'vector_index', 'CREATE')
     OR EXISTS (
       SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'vector_index'
         AND c.relname IN ('grants', 'jobs', 'admission', 'worker_login_identities', 'worker_bindings',
                           'builds', 'leases', 'execution_blocks', 'stage_permits', 'manifests',
                           'manifest_chunks', 'model_registry', 'operations', 'candidate_heads')
         AND (has_table_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
           OR has_any_column_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES'))) THEN
    RAISE EXCEPTION '向量接受登入無權' USING ERRCODE = '42501';
  END IF;

  PERFORM pg_advisory_xact_lock_shared(1201201);
  IF NOT EXISTS (
    SELECT 1 FROM vector_index.model_registry mr WHERE mr.model_spec_hash = model_hash AND mr.state = 'active'
  ) THEN
    RAISE EXCEPTION '未登錄或已停用的向量模型規格' USING ERRCODE = '42501';
  END IF;

  SELECT ag.* INTO g FROM index_auth_grant.accepted ag WHERE (ag.tenant_id, ag.job_id) = (t, source_job);
  IF NOT FOUND OR (request_kind = 'rebuild' AND actor IS DISTINCT FROM g.actor_id) THEN
    RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  SELECT auth_epoch INTO e_user FROM public.users WHERE id = g.actor_id AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  IF request_kind = 'rebuild' THEN
    SELECT expires_at INTO expiry FROM public.sessions WHERE id = sess AND user_id = g.actor_id AND revoked_at IS NULL FOR SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  END IF;
  SELECT auth_epoch INTO e_tenant FROM public.tenants WHERE id = t AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  SELECT auth_epoch INTO e_membership FROM public.memberships WHERE (tenant_id, user_id) = (t, g.actor_id)
    AND role IN ('admin', 'manager', 'staff') FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  SELECT auth_epoch INTO e_document FROM public.documents WHERE (tenant_id, id, owner_id, status) = (t, g.document_id, g.actor_id, 'active') FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  SELECT auth_epoch INTO e_acl FROM public.document_user_acl WHERE (tenant_id, document_id, user_id) = (t, g.document_id, g.actor_id) FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  SELECT * INTO v FROM public.document_versions WHERE (tenant_id, document_id, id) = (t, g.document_id, g.version_id) FOR SHARE;
  IF NOT FOUND OR NOT v.recovery_managed OR v.storage_status <> 'stored'
     OR (v.storage_namespace, v.active_storage_key, v.storage_generation) IS DISTINCT FROM (g.namespace, g.storage_key, g.generation) THEN
    RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  PERFORM FROM public.document_storage_keys WHERE (namespace, storage_key, tenant_id, document_id, document_version_id, generation, state)
    = (g.namespace, g.storage_key, t, g.document_id, g.version_id, g.generation, 'live') FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  PERFORM FROM upload_recovery.attempts WHERE (id, tenant_id, document_id, version_id, generation, storage_key, actor_id, state)
    = (g.attempt_id, t, g.document_id, g.version_id, g.generation, g.storage_key, g.actor_id, 'stored') FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  SELECT completion_hash INTO source_hash FROM public.document_index_jobs
    WHERE (id, tenant_id, document_version_id, status) = (source_job, t, g.version_id, 'completed') FOR UPDATE;
  IF NOT FOUND OR source_hash IS NULL THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;

  PERFORM pg_advisory_xact_lock(hashtextextended('vector-admission:' || t::text || ':' || request_key::text, 0));
  SELECT * INTO existing FROM vector_index.grants vg WHERE (vg.tenant_id, vg.request_id) = (t, request_key);
  IF FOUND THEN
    IF (existing.kind, existing.source_parse_job_id, existing.model_spec_hash) IS DISTINCT FROM (request_kind, source_job, model_hash) THEN
      RAISE EXCEPTION '向量接受請求衝突' USING ERRCODE = '22023'; END IF;
    SELECT j.* INTO result_job FROM vector_index.jobs j JOIN vector_index.admission a
      ON (a.tenant_id, a.job_id, a.grant_id) = (j.tenant_id, j.id, j.grant_id)
      WHERE (j.tenant_id, j.grant_id) = (t, existing.id) FOR SHARE OF j;
    IF NOT FOUND THEN RAISE EXCEPTION '向量接受收據不存在' USING ERRCODE = '55000'; END IF;
  END IF;

  IF existing.id IS NULL AND request_kind = 'initial' AND (e_user, e_tenant, e_membership, e_document, e_acl)
     IS DISTINCT FROM (g.user_epoch, g.tenant_epoch, g.membership_epoch, g.document_epoch, g.acl_epoch) THEN
    RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501';
  END IF;
  IF existing.id IS NOT NULL THEN
    now_at := clock_timestamp();
    IF request_kind = 'rebuild' AND expiry <= now_at THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
    RETURN QUERY SELECT existing.id, result_job.id, 'replay'::text, result_job.status; RETURN;
  END IF;

  BEGIN
    INSERT INTO vector_index.grants (
      tenant_id, request_id, kind, source_parse_job_id, version_id, source_completion_hash, model_spec_hash,
      user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch
    ) VALUES (
      t, request_key, request_kind, source_job, g.version_id, source_hash, model_hash,
      e_user, e_tenant, e_membership, e_document, e_acl
    ) RETURNING id INTO new_grant;
  EXCEPTION WHEN unique_violation THEN
    RAISE EXCEPTION '向量接受請求衝突' USING ERRCODE = '22023';
  END;
  INSERT INTO vector_index.jobs (tenant_id, grant_id) VALUES (t, new_grant) RETURNING id INTO new_job;
  INSERT INTO vector_index.admission (tenant_id, grant_id, job_id, issuer_name, issuer_oid)
    VALUES (t, new_grant, new_job, session_user, (SELECT oid FROM pg_roles WHERE rolname = session_user));
  now_at := clock_timestamp();
  IF request_kind = 'rebuild' AND expiry <= now_at THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE = '42501'; END IF;
  RETURN QUERY SELECT new_grant, new_job, 'accepted'::text, 'pending'::text;
END $$;
ALTER FUNCTION vector_index.accept_internal(uuid, uuid, uuid, uuid, text, uuid, text) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.accept_internal(uuid, uuid, uuid, uuid, text, uuid, text) FROM PUBLIC, agent_runtime, agent_vector_worker;

CREATE OR REPLACE FUNCTION vector_index.scope(expected_purpose text DEFAULT 'vector_worker')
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
           'grants', 'jobs', 'admission', 'worker_login_identities', 'worker_bindings', 'builds', 'leases',
           'execution_blocks', 'stage_permits', 'manifests', 'manifest_chunks', 'model_registry',
           'operations', 'candidate_heads')))
         AND (has_table_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
           OR has_any_column_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')))
     OR EXISTS (
       SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'index_auth_epoch' AND c.relname = 'values_seq'
         AND has_sequence_privilege(session_user, c.oid, 'USAGE,SELECT,UPDATE'))
     OR has_function_privilege(session_user, 'vector_index.accept_initial(uuid,uuid,text,uuid)', 'EXECUTE')
     OR has_function_privilege(session_user, 'vector_index.accept_rebuild(uuid,uuid,uuid,uuid,text,uuid)', 'EXECUTE')
     OR has_function_privilege(session_user, 'vector_index.record_manifest(uuid,uuid,uuid,uuid,text,integer)', 'EXECUTE')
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
    RAISE EXCEPTION '向量 Worker 綁定無效或已停用' USING ERRCODE = '42501';
  END IF;
  RETURN QUERY SELECT t, b;
END $$;

-- 5. DB 可信 Worker 執行期綁定查詢（回傳單一租戶身分、已登錄模型與權威 Qdrant collection 名稱）
CREATE FUNCTION vector_index.worker_runtime_binding(p_model_spec_hash text)
RETURNS TABLE (
  tenant_id uuid, binding_id uuid, model_spec_hash text, provider text,
  model_id text, revision text, dimensions integer, input_policy text,
  normalization text, expected_collection_name text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  mr vector_index.model_registry;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF p_model_spec_hash IS NULL OR p_model_spec_hash !~ '^[0-9a-f]{64}$' THEN
    RAISE EXCEPTION '模型規格雜湊參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');
  SELECT * INTO mr FROM vector_index.model_registry r
    WHERE r.model_spec_hash = p_model_spec_hash AND r.state = 'active';
  IF NOT FOUND THEN
    RAISE EXCEPTION '未登錄或已停用的向量模型規格' USING ERRCODE = '42501';
  END IF;
  RETURN QUERY SELECT
    sc.tenant_id,
    sc.binding_id,
    mr.model_spec_hash,
    mr.provider,
    mr.model_id,
    mr.revision,
    mr.dimensions,
    mr.input_policy,
    mr.normalization,
    ('vec_' || replace(sc.tenant_id::text, '-', '') || '_' || left(mr.model_spec_hash, 12))::text;
END $$;
ALTER FUNCTION vector_index.worker_runtime_binding(text) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.worker_runtime_binding(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.worker_runtime_binding(text) TO agent_vector_worker;

-- 6. 更新 claim：完整保留 0020 鎖序、重播防繞過、無收據孤兒保護與 stage_permits 清理，並支援 p_expected_model_spec_hash 過濾與 model_registry.state = 'active'
DROP FUNCTION vector_index.claim(uuid, uuid, integer);
CREATE FUNCTION vector_index.claim(
  j uuid, claim_nonce uuid, lease_ttl_seconds integer DEFAULT 120, p_expected_model_spec_hash text DEFAULT NULL
)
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
  is_blocked boolean := false;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  existing_lease vector_index.leases;
  now_ts timestamptz;
  next_attempt integer;
  new_bld uuid;
  new_lid uuid;
  new_tok uuid;
  exp_ts timestamptz;
  adm_doc_id uuid;
  adm_gen uuid;
  adm_ver_id uuid;
  adm_grant_id uuid;
  adm_model_hash text;
  adm_comp_hash text;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR claim_nonce IS NULL OR lease_ttl_seconds IS NULL OR lease_ttl_seconds NOT BETWEEN 1 AND 300
     OR (p_expected_model_spec_hash IS NOT NULL AND p_expected_model_spec_hash !~ '^[0-9a-f]{64}$') THEN
    RAISE EXCEPTION '向量領用參數無效' USING ERRCODE = '22023';
  END IF;

  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT va.grant_id, vg.version_id, vg.model_spec_hash, vg.source_completion_hash, ag.document_id, ag.generation
    INTO adm_grant_id, adm_ver_id, adm_model_hash, adm_comp_hash, adm_doc_id, adm_gen
    FROM vector_index.jobs jv
    JOIN vector_index.admission va ON (va.tenant_id, va.job_id, va.grant_id) = (jv.tenant_id, jv.id, jv.grant_id)
    JOIN vector_index.grants vg ON (vg.tenant_id, vg.id) = (va.tenant_id, va.grant_id)
    JOIN index_auth_grant.accepted ag ON (ag.tenant_id, ag.job_id) = (vg.tenant_id, vg.source_parse_job_id)
    WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j);
  IF NOT FOUND THEN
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

  IF p_expected_model_spec_hash IS NOT NULL AND adm_model_hash IS DISTINCT FROM p_expected_model_spec_hash THEN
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

  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  src_ok := FOUND;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND THEN
    RETURN;
  END IF;
  is_blocked := vector_index.is_execution_blocked(sc.tenant_id, j);
  IF work.current_build_id IS NOT NULL THEN
    SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  END IF;
  IF work.current_lease_id IS NOT NULL THEN
    SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  END IF;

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
      IF is_blocked THEN
        RETURN;
      END IF;
      IF NOT src_ok THEN
        UPDATE vector_index.stage_permits sp SET state = 'revoked', ended_at = now_ts
          WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.state = 'active';
        UPDATE vector_index.leases l SET state = 'revoked', ended_at = now_ts, end_reason = 'authorization_revoked'
          WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
        UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'authorization_revoked'
          WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
        UPDATE vector_index.jobs jv SET status = 'revoked', current_lease_id = NULL, current_build_id = NULL,
          next_attempt_at = NULL, error_code = NULL, revoked_at = now_ts, revoke_reason = 'authorization_revoked', updated_at = now_ts
          WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
        RETURN;
      END IF;
      IF NOT EXISTS (
        SELECT 1 FROM vector_index.model_registry mr WHERE mr.model_spec_hash = adm_model_hash AND mr.state = 'active'
      ) THEN
        RETURN;
      END IF;
      RETURN QUERY SELECT work.id, work.grant_id, existing_lease.build_id, existing_lease.lease_id,
        existing_lease.lease_token, existing_lease.binding_id, existing_lease.source_generation,
        adm_model_hash, adm_ver_id, adm_doc_id, adm_comp_hash,
        existing_lease.attempt_number, existing_lease.expires_at, 'replayed'::text;
      RETURN;
    END IF;
    RETURN;
  END IF;

  IF work.status IN ('completed', 'failed', 'revoked') OR is_blocked THEN
    RETURN;
  END IF;

  IF NOT src_ok THEN
    IF work.status IN ('pending', 'retry_wait') THEN
      UPDATE vector_index.jobs jv SET status = 'revoked', current_lease_id = NULL, current_build_id = NULL,
        next_attempt_at = NULL, error_code = NULL, revoked_at = now_ts, revoke_reason = 'authorization_revoked', updated_at = now_ts
        WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
    ELSIF work.status = 'processing' AND curr_lease.lease_id IS NOT NULL AND curr_lease.expires_at <= now_ts THEN
      UPDATE vector_index.stage_permits sp SET state = 'revoked', ended_at = now_ts
        WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.state = 'active';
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

  IF NOT EXISTS (
    SELECT 1 FROM vector_index.model_registry mr WHERE mr.model_spec_hash = adm_model_hash AND mr.state = 'active'
  ) THEN
    RETURN;
  END IF;

  IF work.status = 'retry_wait' AND work.next_attempt_at > now_ts THEN
    RETURN;
  END IF;
  IF work.status = 'processing' THEN
    IF curr_lease.lease_id IS NOT NULL AND curr_lease.expires_at > now_ts THEN
      RETURN;
    END IF;
    UPDATE vector_index.stage_permits sp SET state = 'expired', ended_at = now_ts
      WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.state = 'active';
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
  exp_ts := now_ts + make_interval(secs => lease_ttl_seconds);
  INSERT INTO vector_index.builds (tenant_id, job_id, grant_id, source_generation, attempt_number, created_at)
    VALUES (sc.tenant_id, work.id, work.grant_id, src.generation, next_attempt, now_ts) RETURNING id INTO new_bld;
  INSERT INTO vector_index.leases (
    tenant_id, job_id, grant_id, build_id, binding_id, source_generation, claim_nonce, attempt_number,
    claimed_at, expires_at
  ) VALUES (
    sc.tenant_id, work.id, work.grant_id, new_bld, sc.binding_id, src.generation, claim.claim_nonce, next_attempt,
    now_ts, exp_ts
  ) RETURNING vector_index.leases.lease_id, vector_index.leases.lease_token INTO new_lid, new_tok;
  UPDATE vector_index.jobs jv SET status = 'processing', attempt_count = next_attempt,
    current_lease_id = new_lid, current_build_id = new_bld, next_attempt_at = NULL, error_code = NULL, updated_at = now_ts
    WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);

  RETURN QUERY SELECT work.id, work.grant_id, new_bld, new_lid, new_tok, sc.binding_id,
    src.generation, src.model_spec_hash, src.version_id, src.document_id, src.source_completion_hash,
    next_attempt, exp_ts, 'claimed'::text;
END $$;
ALTER FUNCTION vector_index.claim(uuid, uuid, integer, text) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.claim(uuid, uuid, integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.claim(uuid, uuid, integer, text) TO agent_vector_worker;

-- 7. 原子寫入不可變 Manifest 與完整 Manifest Chunks（零明文、強制比對 document_chunks）
CREATE FUNCTION vector_index.record_manifest_with_chunks(
  j uuid, tok uuid, bld uuid, gen uuid,
  p_manifest_hash text, p_expected_point_count integer,
  p_parser_version text, p_chunker_version text,
  p_chunk_indices integer[], p_page_starts integer[], p_page_ends integer[],
  p_content_hashes text[], p_point_ids uuid[], p_vectors_f32 bytea[]
)
RETURNS TABLE (
  manifest_id uuid, build_id uuid, build_state text, manifest_hash text,
  expected_point_count integer, frozen_at timestamptz, outcome text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  mr vector_index.model_registry;
  src record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  existing_m vector_index.manifests;
  now_ts timestamptz;
  actual_cnt integer;
  min_idx integer;
  max_idx integer;
  new_mid uuid;
  matched_chunks integer;
  mismatch_cnt integer;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR p_manifest_hash IS NULL
     OR p_manifest_hash !~ '^[0-9a-f]{64}$' OR p_expected_point_count IS NULL
     OR p_expected_point_count NOT BETWEEN 1 AND 1000
     OR p_parser_version IS NULL OR p_parser_version !~ '^[A-Za-z0-9._:-]{1,64}$'
     OR p_chunker_version IS NULL OR p_chunker_version !~ '^[A-Za-z0-9._:-]{1,64}$'
     OR p_chunk_indices IS NULL OR p_page_starts IS NULL OR p_page_ends IS NULL
     OR p_content_hashes IS NULL OR p_point_ids IS NULL OR p_vectors_f32 IS NULL
     OR array_ndims(p_chunk_indices) <> 1 OR array_lower(p_chunk_indices, 1) <> 1 OR cardinality(p_chunk_indices) <> p_expected_point_count OR array_position(p_chunk_indices, NULL) IS NOT NULL
     OR array_ndims(p_page_starts) <> 1 OR array_lower(p_page_starts, 1) <> 1 OR cardinality(p_page_starts) <> p_expected_point_count OR array_position(p_page_starts, NULL) IS NOT NULL
     OR array_ndims(p_page_ends) <> 1 OR array_lower(p_page_ends, 1) <> 1 OR cardinality(p_page_ends) <> p_expected_point_count OR array_position(p_page_ends, NULL) IS NOT NULL
     OR array_ndims(p_content_hashes) <> 1 OR array_lower(p_content_hashes, 1) <> 1 OR cardinality(p_content_hashes) <> p_expected_point_count OR array_position(p_content_hashes, NULL) IS NOT NULL
     OR array_ndims(p_point_ids) <> 1 OR array_lower(p_point_ids, 1) <> 1 OR cardinality(p_point_ids) <> p_expected_point_count OR array_position(p_point_ids, NULL) IS NOT NULL
     OR array_ndims(p_vectors_f32) <> 1 OR array_lower(p_vectors_f32, 1) <> 1 OR cardinality(p_vectors_f32) <> p_expected_point_count OR array_position(p_vectors_f32, NULL) IS NOT NULL THEN
    RAISE EXCEPTION '完整清單凍結參數無效' USING ERRCODE = '22023';
  END IF;

  SELECT * INTO sc FROM vector_index.scope('vector_worker');
  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION '清單凍結來源授權無效' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO mr FROM vector_index.model_registry r
    WHERE r.model_spec_hash = src.model_spec_hash AND r.state = 'active';
  IF NOT FOUND THEN
    RAISE EXCEPTION '未登錄或已停用的向量模型規格' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION '清單凍結工作狀態無效' USING ERRCODE = '42501';
  END IF;
  IF vector_index.is_execution_blocked(sc.tenant_id, j) THEN
    RAISE EXCEPTION '執行資源已被持久封鎖' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  PERFORM 1 FROM vector_index.stage_permits sp
    WHERE sp.tenant_id = sc.tenant_id AND sp.build_id = curr_build.id ORDER BY sp.permit_id FOR SHARE;
  SELECT * INTO existing_m FROM vector_index.manifests mf WHERE (mf.tenant_id, mf.build_id) = (sc.tenant_id, curr_build.id);

  now_ts := clock_timestamp();
  IF curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts THEN
    RAISE EXCEPTION '清單凍結租約無效或已過期' USING ERRCODE = '42501';
  END IF;

  SELECT count(*)::integer, min(dc.chunk_index), max(dc.chunk_index)
    INTO actual_cnt, min_idx, max_idx
    FROM public.document_chunks dc
    WHERE dc.tenant_id = sc.tenant_id
      AND dc.document_id = src.document_id
      AND dc.document_version_id = src.version_id
      AND dc.generation = src.generation;
  IF actual_cnt <> p_expected_point_count OR min_idx <> 0 OR max_idx <> actual_cnt - 1 THEN
    RAISE EXCEPTION '清單點數與文件區塊總數不符' USING ERRCODE = '22023';
  END IF;

  SELECT count(*)::integer INTO matched_chunks
    FROM unnest(p_chunk_indices, p_page_starts, p_page_ends, p_content_hashes, p_vectors_f32)
      AS u(chunk_index, page_start, page_end, content_hash, vector_f32)
    JOIN public.document_chunks dc
      ON dc.tenant_id = sc.tenant_id
     AND dc.document_id = src.document_id
     AND dc.document_version_id = src.version_id
     AND dc.generation = src.generation
     AND dc.chunk_index = u.chunk_index
     AND dc.page_start = u.page_start
     AND dc.page_end = u.page_end
     AND dc.content_hash = u.content_hash
     AND dc.parser_version = p_parser_version
     AND dc.chunker_version = p_chunker_version
    WHERE u.chunk_index BETWEEN 0 AND p_expected_point_count - 1
      AND octet_length(u.vector_f32) = mr.dimensions * 4;
  IF matched_chunks <> p_expected_point_count THEN
    RAISE EXCEPTION '清單區塊中繼資料或向量維度與來源不符' USING ERRCODE = '22023';
  END IF;

  IF curr_build.state = 'frozen' AND existing_m.manifest_id IS NOT NULL THEN
    IF (existing_m.manifest_hash, existing_m.expected_point_count, existing_m.parser_version, existing_m.chunker_version, existing_m.dimensions)
       IS DISTINCT FROM (p_manifest_hash, p_expected_point_count, p_parser_version, p_chunker_version, mr.dimensions) THEN
      RAISE EXCEPTION '已凍結清單不可變更參數重播' USING ERRCODE = '22023';
    END IF;
    SELECT count(*)::integer INTO mismatch_cnt
      FROM unnest(p_chunk_indices, p_page_starts, p_page_ends, p_content_hashes, p_point_ids, p_vectors_f32)
        AS u(chunk_index, page_start, page_end, content_hash, point_id, vector_f32)
      FULL OUTER JOIN (
        SELECT mc0.chunk_index, mc0.page_start, mc0.page_end, mc0.content_hash, mc0.point_id, mc0.vector_f32
          FROM vector_index.manifest_chunks mc0
         WHERE mc0.tenant_id = sc.tenant_id AND mc0.build_id = curr_build.id
      ) mc
        ON mc.chunk_index = u.chunk_index
      WHERE mc.chunk_index IS NULL OR u.chunk_index IS NULL
         OR (mc.page_start, mc.page_end, mc.content_hash, mc.point_id, mc.vector_f32)
            IS DISTINCT FROM (u.page_start, u.page_end, u.content_hash, u.point_id, u.vector_f32);
    IF mismatch_cnt <> 0 THEN
      RAISE EXCEPTION '已凍結清單區塊內容重播衝突' USING ERRCODE = '22023';
    END IF;
    RETURN QUERY SELECT existing_m.manifest_id, curr_build.id, curr_build.state,
      existing_m.manifest_hash, existing_m.expected_point_count, existing_m.frozen_at, 'replayed'::text;
    RETURN;
  END IF;

  IF curr_build.state <> 'collecting' OR existing_m.manifest_id IS NOT NULL THEN
    RAISE EXCEPTION '目前建置狀態不允許凍結清單' USING ERRCODE = '42501';
  END IF;

  IF EXISTS (
    SELECT 1 FROM vector_index.stage_permits sp
      WHERE sp.tenant_id = sc.tenant_id AND sp.build_id = curr_build.id
        AND sp.state = 'active' AND sp.expires_at > now_ts
  ) THEN
    RAISE EXCEPTION '仍有未結束的活躍許可，禁止凍結清單' USING ERRCODE = '42501';
  END IF;

  IF EXISTS (
    SELECT 1 FROM generate_series(0, actual_cnt - 1) AS gs(idx)
      WHERE NOT EXISTS (
        SELECT 1 FROM vector_index.stage_permits sp
          WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.build_id = curr_build.id
            AND sp.stage = 'embed' AND sp.state = 'consumed'
            AND gs.idx BETWEEN sp.batch_start AND sp.batch_end
      )
  ) THEN
    RAISE EXCEPTION '尚有未完成受控 embed 許可覆蓋之區塊，禁止凍結清單' USING ERRCODE = '42501';
  END IF;

  INSERT INTO vector_index.manifests (
    tenant_id, job_id, grant_id, build_id, lease_id, lease_token, binding_id,
    document_id, version_id, source_generation, model_spec_hash, source_completion_hash,
    manifest_hash, expected_point_count, parser_version, chunker_version, dimensions, frozen_at
  ) VALUES (
    sc.tenant_id, work.id, work.grant_id, curr_build.id, curr_lease.lease_id, tok, sc.binding_id,
    src.document_id, src.version_id, src.generation, src.model_spec_hash, src.source_completion_hash,
    p_manifest_hash, p_expected_point_count, p_parser_version, p_chunker_version, mr.dimensions, now_ts
  ) RETURNING vector_index.manifests.manifest_id INTO new_mid;

  INSERT INTO vector_index.manifest_chunks (
    tenant_id, manifest_id, build_id, chunk_index, page_start, page_end, content_hash, point_id, vector_f32
  )
  SELECT sc.tenant_id, new_mid, curr_build.id, u.chunk_index, u.page_start, u.page_end, u.content_hash, u.point_id, u.vector_f32
    FROM unnest(p_chunk_indices, p_page_starts, p_page_ends, p_content_hashes, p_point_ids, p_vectors_f32)
      AS u(chunk_index, page_start, page_end, content_hash, point_id, vector_f32);

  UPDATE vector_index.builds b SET state = 'frozen', frozen_at = now_ts, manifest_hash = p_manifest_hash
    WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);

  RETURN QUERY SELECT new_mid, curr_build.id, 'frozen'::text, p_manifest_hash, p_expected_point_count, now_ts, 'frozen'::text;
END $$;
ALTER FUNCTION vector_index.record_manifest_with_chunks(
  uuid, uuid, uuid, uuid, text, integer, text, text,
  integer[], integer[], integer[], text[], uuid[], bytea[]
) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.record_manifest_with_chunks(
  uuid, uuid, uuid, uuid, text, integer, text, text,
  integer[], integer[], integer[], text[], uuid[], bytea[]
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.record_manifest_with_chunks(
  uuid, uuid, uuid, uuid, text, integer, text, text,
  integer[], integer[], integer[], text[], uuid[], bytea[]
) TO agent_vector_worker;

-- 8. 崩潰重啟重建完整 Manifest 與查詢未決操作／活躍 Qdrant 許可
CREATE FUNCTION vector_index.load_manifest_for_reconcile(j uuid, tok uuid, bld uuid, gen uuid)
RETURNS TABLE (
  manifest_id uuid, build_id uuid, tenant_id uuid, document_id uuid, version_id uuid,
  source_generation uuid, model_spec_hash text, source_completion_hash text,
  manifest_hash text, expected_point_count integer, parser_version text, chunker_version text,
  dimensions integer, chunk_index integer, page_start integer, page_end integer,
  content_hash text, point_id uuid, vector_f32 bytea
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  m vector_index.manifests;
  now_ts timestamptz;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL THEN
    RAISE EXCEPTION '清單讀取參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');
  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION '清單讀取來源授權無效' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR SHARE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION '清單讀取工作狀態無效' USING ERRCODE = '42501';
  END IF;
  IF vector_index.is_execution_blocked(sc.tenant_id, j) THEN
    RAISE EXCEPTION '執行資源已被持久封鎖' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR SHARE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR SHARE;
  now_ts := clock_timestamp();
  IF curr_build.state <> 'frozen' OR curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts THEN
    RAISE EXCEPTION '清單讀取租約或建置狀態無效' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO m FROM vector_index.manifests mf WHERE (mf.tenant_id, mf.build_id) = (sc.tenant_id, curr_build.id);
  IF NOT FOUND THEN
    RAISE EXCEPTION '找不到已凍結之向量清單' USING ERRCODE = '42501';
  END IF;
  RETURN QUERY SELECT
    m.manifest_id, m.build_id, m.tenant_id, m.document_id, m.version_id,
    m.source_generation, m.model_spec_hash, m.source_completion_hash,
    m.manifest_hash, m.expected_point_count, m.parser_version, m.chunker_version,
    m.dimensions, mc.chunk_index, mc.page_start, mc.page_end,
    mc.content_hash, mc.point_id, mc.vector_f32
    FROM vector_index.manifest_chunks mc
    WHERE mc.tenant_id = sc.tenant_id AND mc.build_id = curr_build.id
    ORDER BY mc.chunk_index ASC;
END $$;
ALTER FUNCTION vector_index.load_manifest_for_reconcile(uuid, uuid, uuid, uuid) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.load_manifest_for_reconcile(uuid, uuid, uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.load_manifest_for_reconcile(uuid, uuid, uuid, uuid) TO agent_vector_worker;

CREATE FUNCTION vector_index.list_build_operations(j uuid, tok uuid, bld uuid, gen uuid)
RETURNS TABLE (
  operation_id uuid, operation_key uuid, permit_id uuid, permit_expires_at timestamptz,
  collection_name text, batch_start integer, batch_end integer, state text,
  readback_outcome text, supersedes_operation_id uuid, is_leaf boolean,
  active_qdrant_permit_id uuid, active_qdrant_permit_expires_at timestamptz
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  act_p vector_index.stage_permits;
  now_ts timestamptz;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL THEN
    RAISE EXCEPTION '操作查詢參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');
  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION '操作查詢來源授權無效' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR SHARE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION '操作查詢工作狀態無效' USING ERRCODE = '42501';
  END IF;
  IF vector_index.is_execution_blocked(sc.tenant_id, j) THEN
    RAISE EXCEPTION '執行資源已被持久封鎖' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR SHARE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR SHARE;
  now_ts := clock_timestamp();
  IF curr_build.state <> 'frozen' OR curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts THEN
    RAISE EXCEPTION '操作查詢租約或建置狀態無效' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO act_p FROM vector_index.stage_permits sp
    WHERE sp.tenant_id = sc.tenant_id AND sp.build_id = curr_build.id
      AND sp.stage = 'qdrant_write' AND sp.state = 'active' AND sp.expires_at > now_ts
    ORDER BY sp.issued_at DESC LIMIT 1;

  IF NOT EXISTS (SELECT 1 FROM vector_index.operations op WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id) THEN
    IF act_p.permit_id IS NOT NULL THEN
      RETURN QUERY SELECT
        NULL::uuid, NULL::uuid, NULL::uuid, NULL::timestamptz,
        NULL::text, NULL::integer, NULL::integer, NULL::text,
        NULL::text, NULL::uuid, false,
        act_p.permit_id, act_p.expires_at;
    END IF;
    RETURN;
  END IF;

  RETURN QUERY SELECT
    op.operation_id, op.operation_key, op.permit_id, sp.expires_at,
    op.collection_name, op.batch_start, op.batch_end, op.state,
    op.readback_outcome, op.supersedes_operation_id,
    NOT EXISTS (
      SELECT 1 FROM vector_index.operations nxt
        WHERE nxt.tenant_id = sc.tenant_id AND nxt.build_id = curr_build.id
          AND nxt.supersedes_operation_id = op.operation_id
    ) AS is_leaf,
    act_p.permit_id, act_p.expires_at
    FROM vector_index.operations op
    JOIN vector_index.stage_permits sp ON (sp.tenant_id, sp.permit_id) = (op.tenant_id, op.permit_id)
    WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
    ORDER BY op.prepared_at ASC, op.operation_id ASC;
END $$;
ALTER FUNCTION vector_index.list_build_operations(uuid, uuid, uuid, uuid) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.list_build_operations(uuid, uuid, uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.list_build_operations(uuid, uuid, uuid, uuid) TO agent_vector_worker;

-- 9. 強化 begin_qdrant_operation / reconcile_qdrant_operation / complete_build（驗證權威 collection_name、active model 與 manifest_chunks 完整性）
CREATE OR REPLACE FUNCTION vector_index.begin_qdrant_operation(
  j uuid, tok uuid, bld uuid, gen uuid, permit_id uuid, operation_key uuid,
  collection_name text, manifest_hash text, p_batch_start integer, p_batch_end integer
)
RETURNS TABLE (
  operation_id uuid, operation_state text, batch_start integer, batch_end integer, prepared_at timestamptz, outcome text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  p vector_index.stage_permits;
  m vector_index.manifests;
  existing_op vector_index.operations;
  prev_unknown vector_index.operations;
  now_ts timestamptz;
  new_oid uuid;
  expected_col text;
  chunk_cnt integer;
  min_idx integer;
  max_idx integer;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR begin_qdrant_operation.permit_id IS NULL
     OR begin_qdrant_operation.operation_key IS NULL OR begin_qdrant_operation.collection_name IS NULL
     OR begin_qdrant_operation.collection_name !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'
     OR begin_qdrant_operation.manifest_hash IS NULL OR begin_qdrant_operation.manifest_hash !~ '^[0-9a-f]{64}$'
     OR p_batch_start IS NULL OR p_batch_end IS NULL OR p_batch_start < 0 OR p_batch_end < p_batch_start OR p_batch_end > 999 THEN
    RAISE EXCEPTION 'Qdrant 操作參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION 'Qdrant 操作來源授權無效' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION 'Qdrant 操作工作狀態無效' USING ERRCODE = '42501';
  END IF;
  IF vector_index.is_execution_blocked(sc.tenant_id, j) THEN
    RAISE EXCEPTION '執行資源已被持久封鎖' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  SELECT * INTO p FROM vector_index.stage_permits sp WHERE (sp.tenant_id, sp.permit_id) = (sc.tenant_id, begin_qdrant_operation.permit_id) FOR UPDATE;
  SELECT * INTO m FROM vector_index.manifests mf WHERE (mf.tenant_id, mf.build_id) = (sc.tenant_id, curr_build.id);
  PERFORM 1 FROM vector_index.operations op WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id ORDER BY op.operation_id FOR UPDATE;

  now_ts := clock_timestamp();
  IF curr_build.state <> 'frozen' OR m.manifest_id IS NULL OR m.manifest_hash IS DISTINCT FROM begin_qdrant_operation.manifest_hash
     OR m.model_spec_hash IS DISTINCT FROM src.model_spec_hash
     OR curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts THEN
    RAISE EXCEPTION 'Qdrant 操作許可、清單或租約無效' USING ERRCODE = '42501';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM vector_index.model_registry mr WHERE mr.model_spec_hash = m.model_spec_hash AND mr.state = 'active'
  ) THEN
    RAISE EXCEPTION '未登錄或已停用的向量模型規格' USING ERRCODE = '42501';
  END IF;

  expected_col := 'vec_' || replace(sc.tenant_id::text, '-', '') || '_' || left(m.model_spec_hash, 12);
  IF begin_qdrant_operation.collection_name IS DISTINCT FROM expected_col THEN
    RAISE EXCEPTION 'Qdrant collection 名稱與租戶模型綁定不符' USING ERRCODE = '42501';
  END IF;

  SELECT count(*)::integer, min(mc.chunk_index), max(mc.chunk_index)
    INTO chunk_cnt, min_idx, max_idx
    FROM vector_index.manifest_chunks mc
    WHERE mc.tenant_id = sc.tenant_id AND mc.build_id = curr_build.id;
  IF chunk_cnt <> m.expected_point_count OR min_idx <> 0 OR max_idx <> m.expected_point_count - 1 THEN
    RAISE EXCEPTION '完整向量清單區塊持久化不完整' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO existing_op FROM vector_index.operations op
    WHERE (op.tenant_id, op.operation_key) = (sc.tenant_id, begin_qdrant_operation.operation_key);
  IF FOUND THEN
    IF existing_op.job_id IS DISTINCT FROM j OR existing_op.build_id IS DISTINCT FROM bld THEN
      RAISE EXCEPTION 'operation_key 不可跨工作或 build 重複使用' USING ERRCODE = '22023';
    END IF;
    IF existing_op.binding_id IS DISTINCT FROM sc.binding_id THEN
      RAISE EXCEPTION 'operation_key 不可跨綁定重複使用' USING ERRCODE = '42501';
    END IF;
    IF (existing_op.collection_name, existing_op.manifest_hash, existing_op.batch_start, existing_op.batch_end)
       IS DISTINCT FROM (begin_qdrant_operation.collection_name, begin_qdrant_operation.manifest_hash, p_batch_start, p_batch_end) THEN
      RAISE EXCEPTION 'operation_key 重播參數衝突' USING ERRCODE = '22023';
    END IF;
    RETURN QUERY SELECT existing_op.operation_id, existing_op.state, existing_op.batch_start, existing_op.batch_end,
      existing_op.prepared_at, 'replayed'::text;
    RETURN;
  END IF;

  IF p.permit_id IS NULL OR p.state <> 'active' OR p.stage <> 'qdrant_write' OR p.expires_at <= now_ts
     OR (p.job_id, p.build_id, p.lease_id, p.lease_token, p.source_generation, p.binding_id)
        IS DISTINCT FROM (work.id, curr_build.id, curr_lease.lease_id, tok, gen, sc.binding_id)
     OR p_batch_start < p.batch_start OR p_batch_end > p.batch_end
     OR p_batch_end >= m.expected_point_count THEN
    RAISE EXCEPTION 'Qdrant 操作許可、清單或租約無效' USING ERRCODE = '42501';
  END IF;

  IF EXISTS (
    SELECT 1 FROM vector_index.operations op
      WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
        AND op.batch_start <= p_batch_end AND op.batch_end >= p_batch_start
        AND NOT EXISTS (
          SELECT 1 FROM vector_index.operations op2
            WHERE op2.tenant_id = sc.tenant_id AND op2.build_id = curr_build.id
              AND op2.supersedes_operation_id = op.operation_id
        )
        AND (
          op.state IN ('prepared', 'submitted', 'reconciled', 'mismatch')
          OR (op.state = 'unknown' AND op.readback_outcome IS DISTINCT FROM 'missing_points')
          OR (op.state = 'unknown' AND op.readback_outcome = 'missing_points'
              AND (op.batch_start, op.batch_end) IS DISTINCT FROM (p_batch_start, p_batch_end))
        )
  ) THEN
    RAISE EXCEPTION '存在衝突或尚未完成讀回對帳的 Qdrant 操作' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO prev_unknown FROM vector_index.operations op
    WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
      AND op.state = 'unknown' AND op.readback_outcome = 'missing_points'
      AND (op.batch_start, op.batch_end) = (p_batch_start, p_batch_end)
      AND NOT EXISTS (
        SELECT 1 FROM vector_index.operations op2
          WHERE op2.tenant_id = sc.tenant_id AND op2.build_id = curr_build.id
            AND op2.supersedes_operation_id = op.operation_id
      )
    ORDER BY op.prepared_at DESC LIMIT 1;

  INSERT INTO vector_index.operations (
    tenant_id, job_id, grant_id, build_id, lease_id, permit_id, binding_id,
    manifest_hash, expected_point_count, operation_key, collection_name,
    batch_start, batch_end, supersedes_operation_id, prepared_at, updated_at
  ) VALUES (
    sc.tenant_id, work.id, work.grant_id, curr_build.id, curr_lease.lease_id, p.permit_id, sc.binding_id,
    m.manifest_hash, m.expected_point_count, begin_qdrant_operation.operation_key, begin_qdrant_operation.collection_name,
    p_batch_start, p_batch_end, prev_unknown.operation_id, now_ts, now_ts
  ) RETURNING operations.operation_id INTO new_oid;

  RETURN QUERY SELECT new_oid, 'prepared'::text, p_batch_start, p_batch_end, now_ts, 'created'::text;
END $$;

-- 10. 重建 reconcile_build：新增回傳 completed_build_id 避免新 candidate_head 更新導致舊 initial 誤判
DROP FUNCTION vector_index.reconcile_build(uuid, uuid, uuid, uuid);
CREATE FUNCTION vector_index.reconcile_build(j uuid, tok uuid, bld uuid, gen uuid)
RETURNS TABLE (
  lease_found boolean, job_status text, build_state text, manifest_hash text,
  is_blocked boolean, reconciled_op_count integer, unresolved_op_count integer,
  candidate_head_build_id uuid, completed_build_id uuid
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  l vector_index.leases;
  jv vector_index.jobs;
  b vector_index.builds;
  vg vector_index.grants;
  ch_bld uuid;
  rec_cnt integer;
  unres_cnt integer;
  blocked_flag boolean;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL THEN
    RAISE EXCEPTION '建置對帳參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO jv FROM vector_index.jobs j2 WHERE (j2.tenant_id, j2.id) = (sc.tenant_id, j) FOR SHARE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT false, NULL::text, NULL::text, NULL::text, false, 0, 0, NULL::uuid, NULL::uuid;
    RETURN;
  END IF;
  blocked_flag := vector_index.is_execution_blocked(sc.tenant_id, j);
  SELECT * INTO b FROM vector_index.builds b2 WHERE (b2.tenant_id, b2.id) = (sc.tenant_id, bld) FOR SHARE;
  SELECT * INTO l FROM vector_index.leases l2
    WHERE (l2.tenant_id, l2.job_id, l2.lease_token, l2.build_id, l2.source_generation, l2.binding_id)
      = (sc.tenant_id, j, tok, bld, gen, sc.binding_id) FOR SHARE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT false, NULL::text, NULL::text, NULL::text, blocked_flag, 0, 0, NULL::uuid, NULL::uuid;
    RETURN;
  END IF;

  SELECT count(*)::integer INTO rec_cnt FROM vector_index.operations op
    WHERE op.tenant_id = sc.tenant_id AND op.build_id = bld AND op.state = 'reconciled';
  SELECT count(*)::integer INTO unres_cnt FROM vector_index.operations op
    WHERE op.tenant_id = sc.tenant_id AND op.build_id = bld
      AND op.state IN ('prepared', 'submitted', 'unknown', 'mismatch')
      AND NOT EXISTS (
        SELECT 1 FROM vector_index.operations sup
          WHERE sup.tenant_id = op.tenant_id AND sup.build_id = op.build_id
            AND sup.supersedes_operation_id = op.operation_id
      );
  SELECT * INTO vg FROM vector_index.grants g WHERE (g.tenant_id, g.id) = (sc.tenant_id, jv.grant_id);
  SELECT ch.build_id INTO ch_bld FROM vector_index.candidate_heads ch
    WHERE (ch.tenant_id, ch.version_id, ch.model_spec_hash) = (sc.tenant_id, vg.version_id, vg.model_spec_hash);

  RETURN QUERY SELECT true, jv.status, b.state, b.manifest_hash, blocked_flag, rec_cnt, unres_cnt, ch_bld, jv.completed_build_id;
END $$;
ALTER FUNCTION vector_index.reconcile_build(uuid, uuid, uuid, uuid) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.reconcile_build(uuid, uuid, uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.reconcile_build(uuid, uuid, uuid, uuid) TO agent_vector_worker;

-- 11. Postflight 權限閉包驗證
DO $$ BEGIN
  IF has_table_privilege('agent_vector_owner', 'vector_index.model_registry', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('agent_vector_owner', 'vector_index.manifest_chunks', 'UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('agent_vector_worker', 'vector_index.model_registry', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('agent_vector_worker', 'vector_index.manifest_chunks', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('agent_runtime', 'vector_index.model_registry', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('agent_runtime', 'vector_index.manifest_chunks', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_function_privilege('agent_vector_worker', 'vector_index.record_manifest(uuid,uuid,uuid,uuid,text,integer)', 'EXECUTE')
     OR has_function_privilege('public', 'vector_index.accept_internal(uuid,uuid,uuid,uuid,text,uuid,text)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.accept_internal(uuid,uuid,uuid,uuid,text,uuid,text)', 'EXECUTE')
     OR has_function_privilege('agent_vector_worker', 'vector_index.accept_internal(uuid,uuid,uuid,uuid,text,uuid,text)', 'EXECUTE')
     OR has_function_privilege('public', 'vector_index.worker_runtime_binding(text)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.worker_runtime_binding(text)', 'EXECUTE')
     OR has_function_privilege('public', 'vector_index.record_manifest_with_chunks(uuid,uuid,uuid,uuid,text,integer,text,text,integer[],integer[],integer[],text[],uuid[],bytea[])', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.record_manifest_with_chunks(uuid,uuid,uuid,uuid,text,integer,text,text,integer[],integer[],integer[],text[],uuid[],bytea[])', 'EXECUTE')
     OR has_function_privilege('public', 'vector_index.load_manifest_for_reconcile(uuid,uuid,uuid,uuid)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.load_manifest_for_reconcile(uuid,uuid,uuid,uuid)', 'EXECUTE')
     OR has_function_privilege('public', 'vector_index.list_build_operations(uuid,uuid,uuid,uuid)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.list_build_operations(uuid,uuid,uuid,uuid)', 'EXECUTE')
     OR NOT has_function_privilege('agent_vector_worker', 'vector_index.worker_runtime_binding(text)', 'EXECUTE')
     OR NOT has_function_privilege('agent_vector_worker', 'vector_index.record_manifest_with_chunks(uuid,uuid,uuid,uuid,text,integer,text,text,integer[],integer[],integer[],text[],uuid[],bytea[])', 'EXECUTE')
     OR NOT has_function_privilege('agent_vector_worker', 'vector_index.load_manifest_for_reconcile(uuid,uuid,uuid,uuid)', 'EXECUTE')
     OR NOT has_function_privilege('agent_vector_worker', 'vector_index.list_build_operations(uuid,uuid,uuid,uuid)', 'EXECUTE')
     OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'vector_index' AND p.proname = 'accept_internal') <> 1
     OR (SELECT p.prosecdef FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'vector_index' AND p.proname = 'accept_internal')
     OR (SELECT r.rolname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         JOIN pg_roles r ON r.oid = p.proowner
         WHERE n.nspname = 'vector_index' AND p.proname = 'accept_internal') <> 'agent_vector_owner'
     OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'vector_index' AND p.proname = 'claim') <> 1
     OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (current_user::regrole, 'agent_vector_owner'::regrole))
     OR (SELECT count(*) FROM pg_trigger
         WHERE tgrelid IN ('vector_index.model_registry'::regclass, 'vector_index.manifest_chunks'::regclass)
           AND NOT tgisinternal AND tgenabled = 'A') <> 4
  THEN
    RAISE EXCEPTION '0021 Postflight 權限與不可變觸發器驗證失敗';
  END IF;
END $$;
