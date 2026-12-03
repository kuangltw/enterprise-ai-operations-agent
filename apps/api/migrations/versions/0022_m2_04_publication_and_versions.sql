-- 正式 Migration：M2-04-A 新版上傳預約、目標版本精準換鍵、固定發布關聯與受控查詢授權介面。
-- 維護窗口內以 pg_advisory_xact_lock(1201201) 序列化結構與權限變更；支援含 0021 存量資料平滑升級。
-- SQLSTATE: P1201=無權限/未通過上傳資格, P1202=冪等鍵/版本/CAS衝突, P1203=儲存或依賴不可用,
--           P1204=租戶或文件/版本不存在或不可見, P1205=文件可見但無操作資格,
--           P1206=使用者或工作階段失效(401), P1207=知識查詢授權來源已變更(409)

SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '10000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.users, public.sessions, public.tenants, public.memberships,
  public.documents, public.document_acl, public.document_user_acl,
  public.document_versions, public.document_storage_keys, upload_recovery.attempts,
  public.document_index_jobs, index_auth_grant.accepted, public.document_chunks,
  vector_index.grants, vector_index.jobs, vector_index.admission,
  vector_index.builds, vector_index.manifests, vector_index.manifest_chunks,
  vector_index.candidate_heads
  IN ACCESS EXCLUSIVE MODE NOWAIT;

DO $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_prepared_xacts)
     OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid())
     OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole IN (
       current_user::regrole, 'agent_upload_owner'::regrole, 'agent_vector_owner'::regrole,
       'agent_index_owner'::regrole, 'agent_auth_epoch_owner'::regrole))
     OR EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_publication_owner')
     OR to_regnamespace('document_publication') IS NOT NULL
     OR EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
       AND (pg_has_role(r.oid, current_user::regrole, 'MEMBER')
         OR pg_has_role(r.oid, current_user::regrole, 'SET')))
     OR EXISTS (SELECT FROM pg_roles r WHERE NOT r.rolsuper
       AND r.oid NOT IN ('pg_read_all_data'::regrole, 'pg_write_all_data'::regrole,
         'pg_execute_server_program'::regrole, 'pg_read_server_files'::regrole, 'pg_write_server_files'::regrole)
       AND (pg_has_role(r.oid, 'pg_read_all_data', 'MEMBER')
         OR pg_has_role(r.oid, 'pg_write_all_data', 'MEMBER')
         OR pg_has_role(r.oid, 'pg_execute_server_program', 'MEMBER')
         OR pg_has_role(r.oid, 'pg_read_server_files', 'MEMBER')
         OR pg_has_role(r.oid, 'pg_write_server_files', 'MEMBER')))
     OR pg_has_role('agent_upload_owner', 'agent_vector_owner', 'MEMBER')
     OR pg_has_role('agent_vector_owner', 'agent_upload_owner', 'MEMBER')
  THEN
    RAISE EXCEPTION 'M2-04-A 維護窗口或權限前置條件不符';
  END IF;
END $$;

-- 1. 建立窄權限發布擁有者角色與 document_publication Schema
CREATE ROLE agent_publication_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE SCHEMA document_publication;
REVOKE ALL ON SCHEMA document_publication FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA document_publication TO agent_publication_owner;
GRANT USAGE ON SCHEMA document_publication TO agent_runtime;

-- 2. A1：擴充 document_versions 操作種類與複合唯一鍵（保留 0006–0021 歷史資料）
ALTER TABLE public.document_versions
  ADD COLUMN upload_operation text NOT NULL DEFAULT 'create_document'
    CHECK (upload_operation IN ('create_document', 'add_version')),
  ADD CONSTRAINT uq_document_versions_tenant_doc_id_version
    UNIQUE (tenant_id, document_id, id, version),
  ADD CONSTRAINT uq_document_versions_tenant_doc_id_ver_gen
    UNIQUE (tenant_id, document_id, id, version, storage_generation);

CREATE OR REPLACE FUNCTION public.protect_document_version_identity() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
  IF (NEW.id, NEW.tenant_id, NEW.document_id, NEW.recovery_managed, NEW.upload_operation)
     IS DISTINCT FROM (OLD.id, OLD.tenant_id, OLD.document_id, OLD.recovery_managed, OLD.upload_operation)
     OR (NEW.active_storage_key IS DISTINCT FROM OLD.active_storage_key
         AND (current_user <> 'agent_upload_owner' OR NOT OLD.recovery_managed))
     OR (OLD.recovery_managed AND
         ((NEW.version, NEW.sha256, NEW.idempotency_key)
          IS DISTINCT FROM (OLD.version, OLD.sha256, OLD.idempotency_key)
          OR (NEW.storage_status IS DISTINCT FROM OLD.storage_status AND
              (current_user <> 'agent_upload_owner' OR OLD.storage_status = 'stored')))) THEN
    RAISE EXCEPTION '版本身分或儲存狀態不可變更' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END
$body$;

-- 3. A2：上游 vector_index 複合唯一鍵與不可變 Hybrid 建置證據介面
ALTER TABLE vector_index.builds
  ADD CONSTRAINT uq_vector_builds_pub_identity
    UNIQUE (tenant_id, id, job_id, grant_id, source_generation, state);

ALTER TABLE vector_index.jobs
  ADD CONSTRAINT uq_vector_jobs_pub_identity
    UNIQUE (tenant_id, id, grant_id, status);

ALTER TABLE vector_index.manifests
  ADD CONSTRAINT uq_vector_manifests_pub_identity
    UNIQUE (tenant_id, build_id, job_id, grant_id, document_id, version_id,
            source_generation, model_spec_hash, source_completion_hash,
            manifest_id, manifest_hash, expected_point_count);

CREATE TABLE document_publication.hybrid_build_evidence (
  tenant_id uuid NOT NULL,
  build_id uuid NOT NULL,
  job_id uuid NOT NULL,
  grant_id uuid NOT NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  source_generation uuid NOT NULL,
  source_completion_hash text NOT NULL CHECK (source_completion_hash ~ '^[0-9a-f]{64}$'),
  model_spec_hash text NOT NULL CHECK (model_spec_hash ~ '^[0-9a-f]{64}$'),
  manifest_id uuid NOT NULL,
  manifest_hash text NOT NULL CHECK (manifest_hash ~ '^[0-9a-f]{64}$'),
  expected_point_count integer NOT NULL CHECK (expected_point_count BETWEEN 1 AND 1000),
  profile_version text NOT NULL DEFAULT 'hybrid_v1' CHECK (profile_version = 'hybrid_v1'),
  verified_build_state text GENERATED ALWAYS AS ('verified'::text) STORED NOT NULL,
  completed_job_status text GENERATED ALWAYS AS ('completed'::text) STORED NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, build_id),
  UNIQUE (tenant_id, build_id, document_id, version_id),
  FOREIGN KEY (tenant_id, build_id, job_id, grant_id, source_generation, verified_build_state)
    REFERENCES vector_index.builds (tenant_id, id, job_id, grant_id, source_generation, state)
    ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, job_id, grant_id, completed_job_status)
    REFERENCES vector_index.jobs (tenant_id, id, grant_id, status)
    ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, build_id, job_id, grant_id, document_id, version_id,
               source_generation, model_spec_hash, source_completion_hash,
               manifest_id, manifest_hash, expected_point_count)
    REFERENCES vector_index.manifests (tenant_id, build_id, job_id, grant_id, document_id, version_id,
                                       source_generation, model_spec_hash, source_completion_hash,
                                       manifest_id, manifest_hash, expected_point_count)
    ON DELETE RESTRICT
);
REVOKE ALL ON document_publication.hybrid_build_evidence FROM PUBLIC;

CREATE FUNCTION document_publication.protect_hybrid_build_evidence() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  RAISE EXCEPTION 'Hybrid 建置證據不可更改或刪除';
END $$;
REVOKE ALL ON FUNCTION document_publication.protect_hybrid_build_evidence() FROM PUBLIC;
CREATE TRIGGER protect_hybrid_build_evidence_row
  BEFORE UPDATE OR DELETE ON document_publication.hybrid_build_evidence
  FOR EACH ROW EXECUTE FUNCTION document_publication.protect_hybrid_build_evidence();
CREATE TRIGGER protect_hybrid_build_evidence_truncate
  BEFORE TRUNCATE ON document_publication.hybrid_build_evidence
  FOR EACH STATEMENT EXECUTE FUNCTION document_publication.protect_hybrid_build_evidence();
ALTER TABLE document_publication.hybrid_build_evidence ENABLE ALWAYS TRIGGER protect_hybrid_build_evidence_row;
ALTER TABLE document_publication.hybrid_build_evidence ENABLE ALWAYS TRIGGER protect_hybrid_build_evidence_truncate;

-- 4. A2：每文件單一目前發布關聯表（published_by 僅參照 users，避免阻塞 membership 撤權）
CREATE TABLE document_publication.current_publications (
  tenant_id uuid NOT NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  version integer NOT NULL,
  build_id uuid NOT NULL,
  revision bigint NOT NULL CHECK (revision >= 1),
  published_by uuid NOT NULL REFERENCES public.users(id),
  published_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, document_id),
  FOREIGN KEY (tenant_id, document_id)
    REFERENCES public.documents (tenant_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, document_id, version_id, version)
    REFERENCES public.document_versions (tenant_id, document_id, id, version) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, build_id, document_id, version_id)
    REFERENCES document_publication.hybrid_build_evidence (tenant_id, build_id, document_id, version_id)
    ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, build_id)
    REFERENCES vector_index.manifests (tenant_id, build_id) ON DELETE RESTRICT
);
REVOKE ALL ON document_publication.current_publications FROM PUBLIC;

CREATE FUNCTION document_publication.protect_current_publications() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
    RAISE EXCEPTION '目前發布關聯不可刪除或清空';
  END IF;
  IF current_user <> 'agent_publication_owner' AND NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
    RAISE EXCEPTION '僅限受控發布擁有者寫入發布關聯' USING ERRCODE = '42501';
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.revision <> 1 THEN
      RAISE EXCEPTION '初次發布 revision 必須為 1' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.tenant_id, NEW.document_id) IS DISTINCT FROM (OLD.tenant_id, OLD.document_id)
     OR NEW.revision <> OLD.revision + 1
     OR NEW.version < OLD.version
     OR (NEW.version_id, NEW.build_id) IS NOT DISTINCT FROM (OLD.version_id, OLD.build_id) THEN
    RAISE EXCEPTION '發布關聯更新違反單調或不可變契約' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION document_publication.protect_current_publications() FROM PUBLIC;
CREATE TRIGGER protect_current_publications_row
  BEFORE INSERT OR UPDATE OR DELETE ON document_publication.current_publications
  FOR EACH ROW EXECUTE FUNCTION document_publication.protect_current_publications();
CREATE TRIGGER protect_current_publications_truncate
  BEFORE TRUNCATE ON document_publication.current_publications
  FOR EACH STATEMENT EXECUTE FUNCTION document_publication.protect_current_publications();
ALTER TABLE document_publication.current_publications ENABLE ALWAYS TRIGGER protect_current_publications_row;
ALTER TABLE document_publication.current_publications ENABLE ALWAYS TRIGGER protect_current_publications_truncate;

CREATE FUNCTION document_publication.verify_publication_sync() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  target_doc_id uuid;
  doc_ver integer;
  pub_ver integer;
BEGIN
  IF TG_TABLE_NAME = 'documents' THEN
    target_doc_id := NEW.id;
  ELSE
    target_doc_id := NEW.document_id;
  END IF;
  SELECT current_version INTO doc_ver FROM public.documents
    WHERE (tenant_id, id) = (NEW.tenant_id, target_doc_id);
  SELECT version INTO pub_ver FROM document_publication.current_publications
    WHERE (tenant_id, document_id) = (NEW.tenant_id, target_doc_id);
  IF pub_ver IS NOT NULL AND doc_ver IS DISTINCT FROM pub_ver THEN
    RAISE EXCEPTION 'documents.current_version 與發布關聯不一致' USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION document_publication.verify_publication_sync() FROM PUBLIC, agent_runtime;
ALTER FUNCTION document_publication.verify_publication_sync() OWNER TO agent_publication_owner;
CREATE CONSTRAINT TRIGGER sync_current_publication_row
  AFTER INSERT OR UPDATE ON document_publication.current_publications
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION document_publication.verify_publication_sync();
CREATE CONSTRAINT TRIGGER sync_document_current_version_row
  AFTER UPDATE OF current_version ON public.documents
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION document_publication.verify_publication_sync();

-- 5. A1/A2 上傳預約與精準目標版本換鍵更新（保留原 0012/0014 契約）
GRANT USAGE ON SCHEMA document_publication TO agent_upload_owner;
GRANT SELECT, UPDATE (tenant_id) ON public.document_acl TO agent_upload_owner;
GRANT SELECT ON document_publication.current_publications TO agent_upload_owner;
GRANT SELECT ON index_auth_grant.accepted TO agent_upload_owner;

CREATE OR REPLACE FUNCTION upload_recovery.lock_request(t uuid, u uuid, s uuid, request_id uuid)
RETURNS void LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' OR request_id IS NULL THEN
    RAISE EXCEPTION '上傳需要 READ COMMITTED 與冪等鍵' USING ERRCODE = '22023';
  END IF;
  IF NOT pg_has_role(session_user, 'agent_runtime', 'USAGE')
     OR EXISTS (SELECT FROM pg_roles WHERE rolname = session_user
       AND (rolsuper OR rolcreaterole OR rolbypassrls OR rolreplication))
     OR has_column_privilege(session_user, 'public.document_versions', 'active_storage_key', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_versions', 'storage_generation', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_storage_keys', 'storage_key', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_versions', 'storage_status', 'UPDATE')
     OR has_any_column_privilege(session_user, 'public.document_index_jobs', 'INSERT')
     OR pg_has_role(session_user, 'agent_upload_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_publication_owner', 'MEMBER') THEN
    RAISE SQLSTATE 'P1203';
  END IF;
  PERFORM pg_advisory_xact_lock_shared(1201201);
  PERFORM FROM public.users WHERE id = u AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1201'; END IF;
  PERFORM FROM public.sessions WHERE id = s AND user_id = u
    AND revoked_at IS NULL AND expires_at > clock_timestamp() FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1201'; END IF;
  PERFORM FROM public.tenants WHERE id = t AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1201'; END IF;
  PERFORM FROM public.memberships WHERE (tenant_id, user_id) = (t, u)
    AND role IN ('admin', 'manager', 'staff') FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1201'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('document-upload:' || t || ':' || request_id, 0));
END
$body$;

-- 對 documents 改用 FOR SHARE 以對齊全域鎖序並允許同文件多版本並行上傳
CREATE OR REPLACE FUNCTION upload_recovery.lock_version(t uuid, u uuid, request_id uuid)
RETURNS public.document_versions LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
DECLARE
  target public.document_versions;
BEGIN
  SELECT * INTO target FROM public.document_versions WHERE (tenant_id, idempotency_key) = (t, request_id);
  IF NOT FOUND THEN RETURN NULL; END IF;
  PERFORM FROM public.documents WHERE (tenant_id, id, owner_id, status) = (t, target.document_id, u, 'active')
    FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;
  PERFORM FROM public.document_user_acl WHERE (tenant_id, document_id, user_id) = (t, target.document_id, u)
    FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;
  SELECT * INTO STRICT target FROM public.document_versions WHERE (tenant_id, id) = (t, target.id) FOR UPDATE;
  PERFORM FROM public.document_storage_keys WHERE (namespace, storage_key, state)
    = ('documents', target.active_storage_key, 'live') FOR UPDATE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1203'; END IF;
  RETURN target;
END
$body$;

CREATE OR REPLACE FUNCTION upload_recovery.claim(
  t uuid, u uuid, s uuid, request_id uuid, label text, digest text, size_bytes integer,
  replace_attempt uuid DEFAULT NULL
) RETURNS TABLE (document_id uuid, version_id uuid, storage_key text, generation uuid,
                 attempt_id uuid, action text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
DECLARE
  target public.document_versions;
  prior upload_recovery.attempts;
  doc uuid;
  ver uuid;
  gen uuid;
  key text;
BEGIN
  IF pg_has_role(session_user, 'agent_publication_owner', 'MEMBER') THEN
    RAISE SQLSTATE 'P1203';
  END IF;
  PERFORM upload_recovery.lock_request(t, u, s, request_id);
  IF label IS NULL OR length(label) NOT BETWEEN 1 AND 255 OR digest IS NULL
     OR digest !~ '^[0-9a-f]{64}$' OR size_bytes IS NULL OR size_bytes NOT BETWEEN 5 AND 10485760 THEN
    RAISE SQLSTATE '22023';
  END IF;
  target := upload_recovery.lock_version(t, u, request_id);
  IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND user_id = u
                 AND revoked_at IS NULL AND expires_at > clock_timestamp()) THEN
    RAISE SQLSTATE 'P1201';
  END IF;
  IF target.id IS NULL THEN
    IF replace_attempt IS NOT NULL THEN RAISE SQLSTATE 'P1202'; END IF;
    doc := gen_random_uuid();
    ver := gen_random_uuid();
    gen := gen_random_uuid();
    key := t || '/' || doc || '/' || ver || '/' || gen || '.pdf';
    INSERT INTO public.documents (id, tenant_id, title, owner_id) VALUES (doc, t, label, u);
    INSERT INTO public.document_versions
      (id, tenant_id, document_id, version, active_storage_key, sha256, idempotency_key,
       recovery_managed, upload_operation)
      VALUES (ver, t, doc, 1, key, digest, request_id, true, 'create_document');
    INSERT INTO public.document_user_acl (tenant_id, document_id, user_id) VALUES (t, doc, u);
  ELSE
    IF target.upload_operation IS DISTINCT FROM 'create_document' THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    doc := target.document_id;
    ver := target.id;
    gen := target.storage_generation;
    key := target.active_storage_key;
    IF target.sha256 <> digest OR NOT EXISTS
       (SELECT FROM public.documents WHERE (tenant_id, id, title) = (t, doc, label)) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    SELECT * INTO prior FROM upload_recovery.attempts a
      WHERE (a.namespace, a.storage_key) = ('documents', key) FOR UPDATE;
    IF prior.id IS NOT NULL AND (prior.expected_size <> size_bytes OR prior.actor_id <> u) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    IF replace_attempt IS NULL THEN
      IF prior.id IS NULL AND (target.recovery_managed OR target.storage_status <> 'stored') THEN
        RAISE SQLSTATE 'P1203';
      END IF;
      RETURN QUERY SELECT doc, ver, key, gen, prior.id, 'verify'::text;
      RETURN;
    END IF;
    -- 先阻擋已發布目標版本（409），再保留 stored 缺物件回 503，最後檢查尚未入隊/未索引條件（409）
    IF EXISTS (SELECT FROM public.documents d WHERE (d.tenant_id, d.id) = (t, doc) AND d.current_version = target.version)
       OR EXISTS (SELECT FROM document_publication.current_publications cp
                  WHERE (cp.tenant_id, cp.document_id, cp.version_id) = (t, doc, ver)) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    IF target.storage_status = 'stored' AND prior.id = replace_attempt THEN
      RAISE SQLSTATE 'P1203';
    END IF;
    IF NOT target.recovery_managed OR target.storage_status NOT IN ('pending_upload', 'failed')
       OR target.indexing_status <> 'pending'
       OR prior.id IS DISTINCT FROM replace_attempt
       OR prior.state NOT IN ('armed', 'uncertain')
       OR EXISTS (SELECT FROM public.document_index_jobs dij WHERE (dij.tenant_id, dij.document_version_id) = (t, ver))
       OR EXISTS (SELECT FROM index_auth_grant.accepted ag WHERE (ag.tenant_id, ag.version_id) = (t, ver)) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    IF prior.state = 'armed' AND prior.armed_at > clock_timestamp() - interval '2 minutes' THEN
      RAISE SQLSTATE 'P1203';
    END IF;
    gen := gen_random_uuid();
    key := t || '/' || doc || '/' || ver || '/' || gen || '.pdf';
    INSERT INTO public.document_storage_keys
      (storage_key, tenant_id, document_id, document_version_id, generation, state)
      VALUES (key, t, doc, ver, gen, 'live');
    UPDATE public.document_versions v SET active_storage_key = key, storage_status = 'pending_upload'
      WHERE (v.tenant_id, v.id, v.storage_generation) = (t, ver, target.storage_generation);
    IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;
    UPDATE public.document_storage_keys k SET state = 'retired', retired_at = clock_timestamp()
      WHERE (k.namespace, k.storage_key, k.state) = ('documents', target.active_storage_key, 'live');
    IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;
    UPDATE upload_recovery.attempts SET state = 'waiting_fence' WHERE id = prior.id;
  END IF;
  INSERT INTO upload_recovery.attempts (tenant_id, document_id, version_id, actor_id,
                                    generation, storage_key, expected_size)
    VALUES (t, doc, ver, u, gen, key, size_bytes) RETURNING id INTO prior.id;
  RETURN QUERY SELECT doc, ver, key, gen, prior.id, 'put'::text;
END
$body$;

-- A1：既有文件新增版本預約（嚴禁更新 documents 列，保全 document_epoch）
CREATE FUNCTION upload_recovery.claim_version(
  t uuid, u uuid, s uuid, doc_id uuid, request_id uuid, digest text, size_bytes integer,
  replace_attempt uuid DEFAULT NULL
) RETURNS TABLE (document_id uuid, version_id uuid, version integer, storage_key text,
                 generation uuid, attempt_id uuid, action text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
DECLARE
  doc_row public.documents;
  m_role text;
  has_role_acl boolean;
  has_user_acl boolean;
  target public.document_versions;
  prior upload_recovery.attempts;
  next_ver integer;
  ver uuid;
  gen uuid;
  key text;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR current_setting('role') <> 'none'
     OR request_id IS NULL OR doc_id IS NULL THEN
    RAISE EXCEPTION '新版上傳需要 READ COMMITTED、文件與冪等鍵' USING ERRCODE = '22023';
  END IF;
  IF NOT pg_has_role(session_user, 'agent_runtime', 'USAGE')
     OR EXISTS (SELECT FROM pg_roles WHERE rolname = session_user
       AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolreplication))
     OR has_column_privilege(session_user, 'public.document_versions', 'active_storage_key', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_versions', 'storage_generation', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_storage_keys', 'storage_key', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_versions', 'storage_status', 'UPDATE')
     OR has_any_column_privilege(session_user, 'public.document_index_jobs', 'INSERT')
     OR pg_has_role(session_user, 'agent_upload_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_publication_owner', 'MEMBER') THEN
    RAISE SQLSTATE 'P1203';
  END IF;
  IF digest IS NULL OR digest !~ '^[0-9a-f]{64}$' OR size_bytes IS NULL OR size_bytes NOT BETWEEN 5 AND 10485760 THEN
    RAISE SQLSTATE '22023';
  END IF;

  -- L0–L8 全域線性鎖序
  PERFORM pg_advisory_xact_lock_shared(1201201);
  PERFORM FROM public.users WHERE id = u AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.sessions WHERE id = s AND user_id = u
    AND revoked_at IS NULL AND expires_at > clock_timestamp() FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.tenants WHERE id = t AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  SELECT role INTO m_role FROM public.memberships WHERE (tenant_id, user_id) = (t, u) FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('document-upload:' || t || ':' || request_id, 0));

  SELECT * INTO doc_row FROM public.documents d WHERE (d.tenant_id, d.id, d.status) = (t, doc_id, 'active') FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  PERFORM FROM public.document_acl da WHERE (da.tenant_id, da.document_id, da.role) = (t, doc_id, m_role) FOR SHARE;
  has_role_acl := FOUND;
  PERFORM FROM public.document_user_acl dua WHERE (dua.tenant_id, dua.document_id, dua.user_id) = (t, doc_id, u) FOR SHARE;
  has_user_acl := FOUND;
  IF NOT (has_role_acl OR has_user_acl) THEN
    RAISE SQLSTATE 'P1204';
  END IF;
  IF doc_row.owner_id IS DISTINCT FROM u OR NOT has_user_acl OR m_role NOT IN ('admin', 'manager', 'staff') THEN
    RAISE SQLSTATE 'P1205';
  END IF;

  SELECT * INTO target FROM public.document_versions dv WHERE (dv.tenant_id, dv.idempotency_key) = (t, request_id);
  IF target.id IS NULL THEN
    IF replace_attempt IS NOT NULL THEN RAISE SQLSTATE 'P1202'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('document-version-seq:' || t || ':' || doc_id, 0));
    SELECT COALESCE(MAX(v.version), 0) + 1 INTO next_ver
      FROM public.document_versions v WHERE (v.tenant_id, v.document_id) = (t, doc_id);
    ver := gen_random_uuid();
    gen := gen_random_uuid();
    key := t || '/' || doc_id || '/' || ver || '/' || gen || '.pdf';
    INSERT INTO public.document_versions
      (id, tenant_id, document_id, version, active_storage_key, sha256, idempotency_key,
       recovery_managed, upload_operation)
      VALUES (ver, t, doc_id, next_ver, key, digest, request_id, true, 'add_version');
  ELSE
    -- 跨文件、跨操作或內容不符直接 409，不鎖定目標外其他文件
    IF target.document_id IS DISTINCT FROM doc_id
       OR target.upload_operation IS DISTINCT FROM 'add_version'
       OR target.sha256 <> digest THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    SELECT * INTO STRICT target FROM public.document_versions dv WHERE (dv.tenant_id, dv.id) = (t, target.id) FOR UPDATE;
    PERFORM FROM public.document_storage_keys dsk WHERE (dsk.namespace, dsk.storage_key, dsk.state)
      = ('documents', target.active_storage_key, 'live') FOR UPDATE;
    IF NOT FOUND THEN RAISE SQLSTATE 'P1203'; END IF;
    ver := target.id;
    next_ver := target.version;
    gen := target.storage_generation;
    key := target.active_storage_key;
    SELECT * INTO prior FROM upload_recovery.attempts a
      WHERE (a.namespace, a.storage_key) = ('documents', key) FOR UPDATE;
    IF prior.id IS NOT NULL AND (prior.expected_size <> size_bytes OR prior.actor_id <> u) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    IF replace_attempt IS NULL THEN
      IF prior.id IS NULL AND (target.recovery_managed OR target.storage_status <> 'stored') THEN
        RAISE SQLSTATE 'P1203';
      END IF;
      IF NOT EXISTS (SELECT FROM public.sessions ss WHERE ss.id = s AND ss.user_id = u
                     AND ss.revoked_at IS NULL AND ss.expires_at > clock_timestamp()) THEN
        RAISE SQLSTATE 'P1206';
      END IF;
      RETURN QUERY SELECT doc_id, ver, next_ver, key, gen, prior.id, 'verify'::text;
      RETURN;
    END IF;
    IF doc_row.current_version = target.version
       OR EXISTS (SELECT FROM document_publication.current_publications cp
                  WHERE (cp.tenant_id, cp.document_id, cp.version_id) = (t, doc_id, ver)) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    IF target.storage_status = 'stored' AND prior.id = replace_attempt THEN
      RAISE SQLSTATE 'P1203';
    END IF;
    IF NOT target.recovery_managed OR target.storage_status NOT IN ('pending_upload', 'failed')
       OR target.indexing_status <> 'pending'
       OR prior.id IS DISTINCT FROM replace_attempt
       OR prior.state NOT IN ('armed', 'uncertain')
       OR EXISTS (SELECT FROM public.document_index_jobs dij WHERE (dij.tenant_id, dij.document_version_id) = (t, ver))
       OR EXISTS (SELECT FROM index_auth_grant.accepted ag WHERE (ag.tenant_id, ag.version_id) = (t, ver)) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    IF prior.state = 'armed' AND prior.armed_at > clock_timestamp() - interval '2 minutes' THEN
      RAISE SQLSTATE 'P1203';
    END IF;
    gen := gen_random_uuid();
    key := t || '/' || doc_id || '/' || ver || '/' || gen || '.pdf';
    INSERT INTO public.document_storage_keys
      (storage_key, tenant_id, document_id, document_version_id, generation, state)
      VALUES (key, t, doc_id, ver, gen, 'live');
    UPDATE public.document_versions v SET active_storage_key = key, storage_status = 'pending_upload'
      WHERE (v.tenant_id, v.id, v.storage_generation) = (t, ver, target.storage_generation);
    IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;
    UPDATE public.document_storage_keys k SET state = 'retired', retired_at = clock_timestamp()
      WHERE (k.namespace, k.storage_key, k.state) = ('documents', target.active_storage_key, 'live');
    IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;
    UPDATE upload_recovery.attempts SET state = 'waiting_fence' WHERE id = prior.id;
  END IF;

  IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND user_id = u
                 AND revoked_at IS NULL AND expires_at > clock_timestamp()) THEN
    RAISE SQLSTATE 'P1206';
  END IF;
  INSERT INTO upload_recovery.attempts (tenant_id, document_id, version_id, actor_id,
                                    generation, storage_key, expected_size)
    VALUES (t, doc_id, ver, u, gen, key, size_bytes) RETURNING id INTO prior.id;
  RETURN QUERY SELECT doc_id, ver, next_ver, key, gen, prior.id, 'put'::text;
END
$body$;

REVOKE ALL ON FUNCTION upload_recovery.claim_version(uuid, uuid, uuid, uuid, uuid, text, integer, uuid)
  FROM PUBLIC, agent_runtime;
ALTER FUNCTION upload_recovery.claim_version(uuid, uuid, uuid, uuid, uuid, text, integer, uuid)
  OWNER TO agent_upload_owner;
GRANT EXECUTE ON FUNCTION upload_recovery.claim_version(uuid, uuid, uuid, uuid, uuid, text, integer, uuid)
  TO agent_runtime;

-- 6. A2：受控發布與查詢授權函式（嚴格隔離 agent_publication_owner 與 agent_runtime）
GRANT USAGE ON SCHEMA public, upload_recovery, index_auth_grant, vector_index TO agent_publication_owner;
GRANT SELECT ON public.users, public.sessions, public.tenants, public.memberships,
  public.documents, public.document_acl, public.document_user_acl,
  public.document_index_jobs, public.document_chunks,
  vector_index.grants, vector_index.jobs,
  vector_index.admission, vector_index.builds, vector_index.manifests,
  vector_index.model_registry, vector_index.execution_blocks,
  document_publication.hybrid_build_evidence, document_publication.current_publications
  TO agent_publication_owner;
-- 僅授與非敏感欄位與主鍵 UPDATE 供 FOR SHARE；排除 storage_key 與 vector_f32 敏感欄
GRANT SELECT (job_id, namespace, tenant_id, document_id, version_id, actor_id, attempt_id,
  generation, user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch)
  ON index_auth_grant.accepted TO agent_publication_owner;
GRANT SELECT (tenant_id, manifest_id, build_id, chunk_index, page_start, page_end, content_hash, point_id)
  ON vector_index.manifest_chunks TO agent_publication_owner;
GRANT SELECT (id, tenant_id, document_id, version, sha256, indexing_status, created_at,
  storage_status, idempotency_key, storage_namespace, storage_generation, storage_key_state,
  recovery_managed, upload_operation) ON public.document_versions TO agent_publication_owner;
GRANT SELECT (namespace, tenant_id, document_id, document_version_id, generation, state, retired_at)
  ON public.document_storage_keys TO agent_publication_owner;
GRANT SELECT (id, namespace, tenant_id, document_id, version_id, actor_id, generation, expected_size, state, armed_at)
  ON upload_recovery.attempts TO agent_publication_owner;

-- FOR SHARE 所需最小識別欄 UPDATE 與發布更新所需最小欄位 UPDATE
GRANT UPDATE (id) ON public.users, public.sessions, public.tenants,
  public.document_versions, public.document_index_jobs, upload_recovery.attempts TO agent_publication_owner;
GRANT UPDATE (tenant_id) ON public.memberships, public.document_acl,
  vector_index.jobs, vector_index.builds, document_publication.current_publications TO agent_publication_owner;
GRANT UPDATE (document_id) ON public.document_user_acl TO agent_publication_owner;
GRANT UPDATE (generation) ON public.document_storage_keys TO agent_publication_owner;
GRANT UPDATE (current_version) ON public.documents TO agent_publication_owner;
GRANT UPDATE (indexing_status) ON public.document_versions TO agent_publication_owner;
GRANT INSERT, UPDATE (version_id, version, build_id, revision, published_by, published_at)
  ON document_publication.current_publications TO agent_publication_owner;

CREATE FUNCTION document_publication.assert_runtime_caller() RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR current_setting('role') <> 'none'
     OR NOT EXISTS (SELECT FROM pg_roles r WHERE r.rolname = session_user AND r.rolcanlogin
       AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
     OR NOT pg_has_role(session_user, 'agent_runtime', 'USAGE')
     OR pg_has_role(session_user, 'agent_publication_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_publication_owner', 'SET')
     OR pg_has_role(session_user, 'agent_publication_owner', 'USAGE')
     OR pg_has_role(session_user, 'agent_upload_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_upload_owner', 'SET')
     OR pg_has_role(session_user, 'agent_auth_epoch_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_index_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_index_broker', 'MEMBER')
     OR pg_has_role(session_user, 'agent_index_writer', 'MEMBER')
     OR pg_has_role(session_user, 'agent_index_runtime', 'MEMBER')
     OR pg_has_role(session_user, 'agent_vector_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_vector_owner', 'SET')
     OR pg_has_role(session_user, 'agent_vector_worker', 'MEMBER')
     OR EXISTS (SELECT FROM pg_roles r WHERE (r.oid = session_user::regrole OR pg_has_role(session_user, r.oid, 'MEMBER'))
       AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
         OR has_schema_privilege(r.oid, 'document_publication', 'CREATE')
         OR has_schema_privilege(r.oid, 'vector_index', 'CREATE')
         OR has_table_privilege(r.oid, 'document_publication.current_publications', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'document_publication.hybrid_build_evidence', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'public.document_chunks', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'index_auth_grant.accepted', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'upload_recovery.attempts', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.grants', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.jobs', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.builds', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.manifests', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.manifest_chunks', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_table_privilege(r.oid, 'vector_index.candidate_heads', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         OR has_any_column_privilege(r.oid, 'public.document_chunks', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'public.document_storage_keys', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'upload_recovery.attempts', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.grants', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.jobs', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.builds', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'vector_index.candidate_heads', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'document_publication.current_publications', 'SELECT,INSERT,UPDATE,REFERENCES')
         OR has_any_column_privilege(r.oid, 'document_publication.hybrid_build_evidence', 'SELECT,INSERT,UPDATE,REFERENCES'))) THEN
    RAISE EXCEPTION '發布與查詢授權登入無權' USING ERRCODE = '42501';
  END IF;
END $$;

CREATE FUNCTION document_publication.get_document_status_info(
  t uuid, u uuid, s uuid, doc_id uuid, target_version_id uuid DEFAULT NULL
) RETURNS TABLE (
  current_version integer,
  latest_version integer,
  storage_status text,
  indexing_status text,
  publication_revision bigint,
  published_build_id uuid,
  publishable_build_id uuid
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  doc_row public.documents;
  m_role text;
  has_role_acl boolean;
  has_user_acl boolean;
  is_owner boolean;
  u_epoch bigint;
  tn_epoch bigint;
  m_epoch bigint;
  dua_epoch bigint;
  latest_ver_num integer;
  latest_stor text;
  latest_idx text;
  cand_ver_id uuid;
  cand_ver_num integer;
  cand_stor text;
  cand_gen uuid;
  cand_rec boolean;
  cp_row document_publication.current_publications;
  cp_vg vector_index.grants;
  cp_vb vector_index.builds;
  pub_rev bigint := 0;
  pub_bld uuid := NULL;
  cand_bld uuid := NULL;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM document_publication.assert_runtime_caller();
  IF t IS NULL OR u IS NULL OR s IS NULL OR doc_id IS NULL THEN
    RAISE SQLSTATE '22023';
  END IF;

  PERFORM pg_advisory_xact_lock_shared(1201201);
  SELECT auth_epoch INTO u_epoch FROM public.users WHERE id = u AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.sessions WHERE id = s AND user_id = u
    AND revoked_at IS NULL AND expires_at > clock_timestamp() FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  SELECT auth_epoch INTO tn_epoch FROM public.tenants WHERE id = t AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  SELECT role, auth_epoch INTO m_role, m_epoch FROM public.memberships WHERE (tenant_id, user_id) = (t, u) FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;

  SELECT * INTO doc_row FROM public.documents WHERE (tenant_id, id, status) = (t, doc_id, 'active') FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  PERFORM FROM public.document_acl WHERE (tenant_id, document_id, role) = (t, doc_id, m_role) FOR SHARE;
  has_role_acl := FOUND;
  SELECT auth_epoch INTO dua_epoch FROM public.document_user_acl WHERE (tenant_id, document_id, user_id) = (t, doc_id, u) FOR SHARE;
  has_user_acl := FOUND;
  IF NOT (has_role_acl OR has_user_acl) THEN
    RAISE SQLSTATE 'P1204';
  END IF;

  is_owner := (doc_row.owner_id = u AND has_user_acl AND m_role IN ('admin', 'manager', 'staff'));

  SELECT v.version, v.storage_status, v.indexing_status
    INTO latest_ver_num, latest_stor, latest_idx
    FROM public.document_versions v
    WHERE (v.tenant_id, v.document_id) = (t, doc_id)
    ORDER BY v.version DESC LIMIT 1;

  SELECT * INTO cp_row FROM document_publication.current_publications cp
    WHERE (cp.tenant_id, cp.document_id) = (t, doc_id);
  IF FOUND THEN
    pub_rev := cp_row.revision;
    IF is_owner THEN
      pub_bld := cp_row.build_id;
    END IF;
  END IF;

  IF is_owner THEN
    IF target_version_id IS NOT NULL THEN
      SELECT v.id, v.version, v.storage_status, v.storage_generation, v.recovery_managed
        INTO cand_ver_id, cand_ver_num, cand_stor, cand_gen, cand_rec
        FROM public.document_versions v
        WHERE (v.tenant_id, v.document_id, v.id) = (t, doc_id, target_version_id);
    ELSE
      SELECT v.id, v.version, v.storage_status, v.storage_generation, v.recovery_managed
        INTO cand_ver_id, cand_ver_num, cand_stor, cand_gen, cand_rec
        FROM public.document_versions v
        WHERE (v.tenant_id, v.document_id) = (t, doc_id)
        ORDER BY v.version DESC LIMIT 1;
    END IF;

    IF cand_ver_id IS NOT NULL AND cand_rec AND cand_stor = 'stored' THEN
      IF cp_row.build_id IS NOT NULL THEN
        SELECT vg.* INTO cp_vg FROM vector_index.manifests m
          JOIN vector_index.grants vg ON (vg.tenant_id, vg.id) = (m.tenant_id, m.grant_id)
          WHERE (m.tenant_id, m.build_id) = (t, cp_row.build_id);
        SELECT vb.* INTO cp_vb FROM vector_index.builds vb
          WHERE (vb.tenant_id, vb.id) = (t, cp_row.build_id);
      END IF;

      IF cand_ver_num > COALESCE(doc_row.current_version, 0)
         OR (cp_row.version_id IS NOT NULL AND cand_ver_id = cp_row.version_id) THEN
        SELECT hbe.build_id INTO cand_bld
          FROM document_publication.hybrid_build_evidence hbe
          JOIN vector_index.builds vb ON (vb.tenant_id, vb.id) = (hbe.tenant_id, hbe.build_id)
          JOIN vector_index.jobs vj ON (vj.tenant_id, vj.id) = (hbe.tenant_id, hbe.job_id)
          JOIN vector_index.grants vg ON (vg.tenant_id, vg.id) = (hbe.tenant_id, hbe.grant_id)
          JOIN vector_index.admission va ON (va.tenant_id, va.grant_id, va.job_id) = (vg.tenant_id, vg.id, vj.id)
          JOIN vector_index.model_registry mr ON mr.model_spec_hash = hbe.model_spec_hash
          JOIN index_auth_grant.accepted ag ON ag.job_id = vg.source_parse_job_id
          JOIN public.document_index_jobs dij ON (dij.id, dij.tenant_id, dij.document_version_id) = (ag.job_id, t, cand_ver_id)
          JOIN public.document_storage_keys dsk ON (dsk.namespace, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation)
            = ('documents', t, doc_id, cand_ver_id, cand_gen)
          JOIN upload_recovery.attempts ua ON (ua.id, ua.tenant_id, ua.document_id, ua.version_id, ua.generation, ua.actor_id)
            = (ag.attempt_id, t, doc_id, cand_ver_id, cand_gen, u)
          WHERE (hbe.tenant_id, hbe.document_id, hbe.version_id) = (t, doc_id, cand_ver_id)
            AND hbe.source_generation = cand_gen
            AND dsk.state = 'live' AND ua.state = 'stored' AND dij.status = 'completed'
            AND dij.completion_hash = hbe.source_completion_hash
            AND vb.state = 'verified' AND vj.status = 'completed' AND mr.state = 'active'
            AND ag.actor_id = u
            AND (vg.user_epoch, vg.tenant_epoch, vg.membership_epoch, vg.document_epoch, vg.acl_epoch)
              = (u_epoch, tn_epoch, m_epoch, doc_row.auth_epoch, dua_epoch)
            AND NOT EXISTS (SELECT 1 FROM vector_index.execution_blocks eb
              WHERE eb.tenant_id = t AND eb.state = 'blocked'
                AND (eb.job_id = hbe.job_id OR eb.build_id = hbe.build_id))
            AND (cp_row.build_id IS NULL OR cand_ver_num > COALESCE(doc_row.current_version, 0)
                 OR (hbe.build_id <> cp_row.build_id
                     AND (vg.accepted_at, vg.id, vb.created_at, vb.id)
                       > (cp_vg.accepted_at, cp_vg.id, cp_vb.created_at, cp_vb.id)))
          ORDER BY vg.accepted_at DESC, vg.id DESC, vb.created_at DESC, vb.id DESC
          LIMIT 1;
      END IF;
    END IF;
  END IF;

  IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND user_id = u
                 AND revoked_at IS NULL AND expires_at > clock_timestamp()) THEN
    RAISE SQLSTATE 'P1206';
  END IF;

  RETURN QUERY SELECT doc_row.current_version, latest_ver_num, latest_stor, latest_idx,
                      pub_rev, pub_bld, cand_bld;
END $$;

CREATE FUNCTION document_publication.publish(
  t uuid, u uuid, s uuid, doc_id uuid, ver_id uuid, target_build_id uuid, expected_revision bigint
) RETURNS TABLE (
  document_id uuid,
  version_id uuid,
  version integer,
  build_id uuid,
  publication_revision bigint
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  doc_row public.documents;
  m_role text;
  has_role_acl boolean;
  has_user_acl boolean;
  u_epoch bigint;
  tn_epoch bigint;
  m_epoch bigint;
  dua_epoch bigint;
  target_ver_num integer;
  target_stor text;
  target_idx text;
  target_gen uuid;
  target_rec boolean;
  hbe document_publication.hybrid_build_evidence;
  vb vector_index.builds;
  vj vector_index.jobs;
  vg vector_index.grants;
  ag record;
  dij_hash text;
  cp_row document_publication.current_publications;
  cp_vg vector_index.grants;
  cp_vb vector_index.builds;
  curr_rev bigint;
  new_rev bigint;
  chunk_cnt integer;
  mchunk_cnt integer;
  mismatch_cnt integer;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM document_publication.assert_runtime_caller();
  IF t IS NULL OR u IS NULL OR s IS NULL OR doc_id IS NULL OR ver_id IS NULL
     OR target_build_id IS NULL OR expected_revision IS NULL OR expected_revision < 0 THEN
    RAISE SQLSTATE '22023';
  END IF;

  -- 全域線性鎖序 L0 -> L1 -> L2 -> L3 -> L4 -> L6(U) -> L7 -> L8 -> L10(U)
  PERFORM pg_advisory_xact_lock_shared(1201201);
  SELECT auth_epoch INTO u_epoch FROM public.users WHERE id = u AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.sessions WHERE id = s AND user_id = u
    AND revoked_at IS NULL AND expires_at > clock_timestamp() FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  SELECT auth_epoch INTO tn_epoch FROM public.tenants WHERE id = t AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  SELECT role, auth_epoch INTO m_role, m_epoch FROM public.memberships WHERE (tenant_id, user_id) = (t, u) FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;

  SELECT * INTO doc_row FROM public.documents d WHERE (d.tenant_id, d.id, d.status) = (t, doc_id, 'active') FOR UPDATE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  PERFORM FROM public.document_acl da WHERE (da.tenant_id, da.document_id, da.role) = (t, doc_id, m_role) FOR SHARE;
  has_role_acl := FOUND;
  SELECT dua.auth_epoch INTO dua_epoch FROM public.document_user_acl dua WHERE (dua.tenant_id, dua.document_id, dua.user_id) = (t, doc_id, u) FOR SHARE;
  has_user_acl := FOUND;
  IF NOT (has_role_acl OR has_user_acl) THEN
    RAISE SQLSTATE 'P1204';
  END IF;
  IF doc_row.owner_id IS DISTINCT FROM u OR NOT has_user_acl OR m_role NOT IN ('admin', 'manager', 'staff') THEN
    RAISE SQLSTATE 'P1205';
  END IF;

  -- 確認合格 Owner 後才檢驗目標 version_id，防止非 Owner 透過 403/404 探測版本 UUID
  SELECT v.version, v.storage_status, v.indexing_status, v.storage_generation, v.recovery_managed
    INTO target_ver_num, target_stor, target_idx, target_gen, target_rec
    FROM public.document_versions v
    WHERE (v.tenant_id, v.document_id, v.id) = (t, doc_id, ver_id) FOR UPDATE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;

  -- L11..L15, L17
  PERFORM FROM public.document_storage_keys dsk
    WHERE (dsk.namespace, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
      = ('documents', t, doc_id, ver_id, target_gen, 'live') FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;

  SELECT * INTO hbe FROM document_publication.hybrid_build_evidence e
    WHERE (e.tenant_id, e.build_id, e.document_id, e.version_id) = (t, target_build_id, doc_id, ver_id);
  IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;

  PERFORM FROM upload_recovery.attempts a
    WHERE (a.tenant_id, a.document_id, a.version_id, a.generation, a.state)
      = (t, doc_id, ver_id, target_gen, 'stored') FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;

  SELECT dij.completion_hash INTO dij_hash FROM public.document_index_jobs dij
    WHERE (dij.tenant_id, dij.document_version_id, dij.status) = (t, ver_id, 'completed') FOR SHARE;
  IF NOT FOUND OR dij_hash IS DISTINCT FROM hbe.source_completion_hash THEN
    RAISE SQLSTATE 'P1202';
  END IF;

  SELECT * INTO vj FROM vector_index.jobs j WHERE (j.tenant_id, j.id) = (t, hbe.job_id) FOR SHARE;
  IF NOT FOUND OR vj.status <> 'completed' OR vj.completed_build_id IS DISTINCT FROM target_build_id THEN RAISE SQLSTATE 'P1202'; END IF;
  SELECT * INTO vb FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (t, target_build_id) FOR SHARE;
  IF NOT FOUND OR vb.state <> 'verified' OR vb.manifest_hash IS DISTINCT FROM hbe.manifest_hash THEN RAISE SQLSTATE 'P1202'; END IF;

  SELECT * INTO cp_row FROM document_publication.current_publications cp
    WHERE (cp.tenant_id, cp.document_id) = (t, doc_id) FOR UPDATE;
  curr_rev := COALESCE(cp_row.revision, 0);

  IF expected_revision IS DISTINCT FROM curr_rev THEN
    RAISE SQLSTATE 'P1202';
  END IF;

  -- No-op 重播：目標已發布且 revision 相符，不更新 documents 或推進 epoch
  IF cp_row.document_id IS NOT NULL AND cp_row.version_id = ver_id AND cp_row.build_id = target_build_id THEN
    IF doc_row.current_version IS DISTINCT FROM target_ver_num
       OR NOT target_rec OR target_stor <> 'stored' OR target_idx <> 'ready' THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND user_id = u
                   AND revoked_at IS NULL AND expires_at > clock_timestamp()) THEN
      RAISE SQLSTATE 'P1206';
    END IF;
    RETURN QUERY SELECT doc_id, ver_id, target_ver_num, target_build_id, cp_row.revision;
    RETURN;
  END IF;

  -- 非 no-op 發布嚴格檢查版號單調、不可變建置證據、5 維 auth_epoch 與 Chunk 完整性
  IF NOT target_rec OR target_stor <> 'stored' OR target_idx NOT IN ('pending', 'ready') THEN
    RAISE SQLSTATE 'P1202';
  END IF;
  IF cp_row.document_id IS NULL THEN
    IF target_ver_num <= COALESCE(doc_row.current_version, 0) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
  ELSE
    IF target_ver_num < cp_row.version THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    IF target_ver_num = cp_row.version THEN
      SELECT vg2.* INTO cp_vg FROM vector_index.manifests m2
        JOIN vector_index.grants vg2 ON (vg2.tenant_id, vg2.id) = (m2.tenant_id, m2.grant_id)
        WHERE (m2.tenant_id, m2.build_id) = (t, cp_row.build_id);
      SELECT vb2.* INTO cp_vb FROM vector_index.builds vb2
        WHERE (vb2.tenant_id, vb2.id) = (t, cp_row.build_id);
      SELECT * INTO vg FROM vector_index.grants g WHERE (g.tenant_id, g.id) = (t, hbe.grant_id);
      IF (vg.accepted_at, vg.id, vb.created_at, vb.id) <= (cp_vg.accepted_at, cp_vg.id, cp_vb.created_at, cp_vb.id) THEN
        RAISE SQLSTATE 'P1202';
      END IF;
    END IF;
  END IF;

  SELECT * INTO vg FROM vector_index.grants g WHERE (g.tenant_id, g.id) = (t, hbe.grant_id);
  IF NOT FOUND THEN RAISE SQLSTATE 'P1202'; END IF;
  SELECT a.job_id, a.tenant_id, a.document_id, a.version_id, a.actor_id, a.attempt_id, a.generation
    INTO ag FROM index_auth_grant.accepted a WHERE a.job_id = vg.source_parse_job_id;
  IF NOT FOUND OR ag.actor_id IS DISTINCT FROM u
     OR ag.generation IS DISTINCT FROM target_gen
     OR (ag.tenant_id, ag.document_id, ag.version_id) IS DISTINCT FROM (t, doc_id, ver_id)
     OR NOT EXISTS (SELECT 1 FROM upload_recovery.attempts ua
                    WHERE (ua.id, ua.tenant_id, ua.document_id, ua.version_id, ua.generation, ua.actor_id, ua.state)
                        = (ag.attempt_id, t, doc_id, ver_id, target_gen, u, 'stored')) THEN
    RAISE SQLSTATE 'P1202';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM vector_index.admission va
                 WHERE (va.tenant_id, va.grant_id, va.job_id) = (t, vg.id, vj.id))
     OR NOT EXISTS (SELECT 1 FROM vector_index.model_registry mr
                    WHERE mr.model_spec_hash = hbe.model_spec_hash AND mr.state = 'active')
     OR EXISTS (SELECT 1 FROM vector_index.execution_blocks eb
                WHERE eb.tenant_id = t AND eb.state = 'blocked'
                  AND (eb.job_id = hbe.job_id OR eb.build_id = hbe.build_id)) THEN
    RAISE SQLSTATE 'P1202';
  END IF;
  IF (vg.user_epoch, vg.tenant_epoch, vg.membership_epoch, vg.document_epoch, vg.acl_epoch)
     IS DISTINCT FROM (u_epoch, tn_epoch, m_epoch, doc_row.auth_epoch, dua_epoch) THEN
    RAISE SQLSTATE 'P1202';
  END IF;

  SELECT count(*)::integer INTO chunk_cnt FROM public.document_chunks dc
    WHERE (dc.tenant_id, dc.document_id, dc.document_version_id, dc.generation)
      = (t, doc_id, ver_id, target_gen);
  SELECT count(*)::integer INTO mchunk_cnt FROM vector_index.manifest_chunks mc
    WHERE (mc.tenant_id, mc.build_id) = (t, target_build_id);
  SELECT count(*)::integer INTO mismatch_cnt
    FROM vector_index.manifest_chunks mc
    LEFT JOIN public.document_chunks dc
      ON (dc.tenant_id, dc.document_version_id, dc.chunk_index) = (mc.tenant_id, ver_id, mc.chunk_index)
    WHERE (mc.tenant_id, mc.build_id) = (t, target_build_id)
      AND (dc.chunk_index IS NULL
        OR dc.generation IS DISTINCT FROM target_gen
        OR dc.content_hash IS DISTINCT FROM mc.content_hash
        OR dc.page_start IS DISTINCT FROM mc.page_start
        OR dc.page_end IS DISTINCT FROM mc.page_end);
  IF chunk_cnt <> hbe.expected_point_count OR mchunk_cnt <> hbe.expected_point_count OR mismatch_cnt <> 0 THEN
    RAISE SQLSTATE 'P1202';
  END IF;

  IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND user_id = u
                 AND revoked_at IS NULL AND expires_at > clock_timestamp()) THEN
    RAISE SQLSTATE 'P1206';
  END IF;

  UPDATE public.document_versions v SET indexing_status = 'ready'
    WHERE (v.tenant_id, v.id) = (t, ver_id) AND v.indexing_status <> 'ready';

  INSERT INTO document_publication.current_publications
    (tenant_id, document_id, version_id, version, build_id, revision, published_by, published_at)
  VALUES (t, doc_id, ver_id, target_ver_num, target_build_id, 1, u, clock_timestamp())
  ON CONFLICT ON CONSTRAINT current_publications_pkey DO UPDATE
    SET version_id = EXCLUDED.version_id,
        version = EXCLUDED.version,
        build_id = EXCLUDED.build_id,
        revision = document_publication.current_publications.revision + 1,
        published_by = EXCLUDED.published_by,
        published_at = clock_timestamp()
  RETURNING document_publication.current_publications.revision INTO new_rev;

  UPDATE public.documents d SET current_version = target_ver_num
    WHERE (d.tenant_id, d.id) = (t, doc_id);

  RETURN QUERY SELECT doc_id, ver_id, target_ver_num, target_build_id, new_rev;
END $$;

-- 查詢前置篩選：僅回傳具當前授權與 Hybrid 發布證據的發布識別
CREATE FUNCTION document_publication.list_authorized_publications(
  t uuid, u uuid, s uuid
) RETURNS TABLE (
  document_id uuid,
  version_id uuid,
  version integer,
  build_id uuid,
  publication_revision bigint,
  model_spec_hash text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  m_role text;
  doc_ids uuid[];
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM document_publication.assert_runtime_caller();
  IF t IS NULL OR u IS NULL OR s IS NULL THEN RAISE SQLSTATE '22023'; END IF;

  PERFORM pg_advisory_xact_lock_shared(1201201);
  PERFORM FROM public.users WHERE id = u AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.sessions WHERE id = s AND user_id = u
    AND revoked_at IS NULL AND expires_at > clock_timestamp() FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.tenants WHERE id = t AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  SELECT role INTO m_role FROM public.memberships WHERE (tenant_id, user_id) = (t, u) FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  IF m_role NOT IN ('admin', 'manager', 'staff', 'viewer') THEN
    RAISE SQLSTATE 'P1205';
  END IF;

  SELECT COALESCE(array_agg(d.id ORDER BY d.id), ARRAY[]::uuid[]) INTO doc_ids
    FROM public.documents d
    JOIN document_publication.current_publications cp ON (cp.tenant_id, cp.document_id) = (d.tenant_id, d.id)
    WHERE d.tenant_id = t AND d.status = 'active' AND d.current_version = cp.version;

  IF cardinality(doc_ids) > 0 THEN
    PERFORM 1 FROM public.documents d WHERE d.tenant_id = t AND d.id = ANY(doc_ids) ORDER BY d.id FOR SHARE;
    PERFORM 1 FROM public.document_acl da WHERE da.tenant_id = t AND da.document_id = ANY(doc_ids)
      AND da.role = m_role ORDER BY da.document_id, da.role FOR SHARE;
    PERFORM 1 FROM public.document_user_acl dua WHERE dua.tenant_id = t AND dua.document_id = ANY(doc_ids)
      AND dua.user_id = u ORDER BY dua.document_id, dua.user_id FOR SHARE;
    PERFORM 1 FROM document_publication.current_publications cp WHERE cp.tenant_id = t
      AND cp.document_id = ANY(doc_ids) ORDER BY cp.document_id FOR SHARE;
  END IF;

  IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND user_id = u
                 AND revoked_at IS NULL AND expires_at > clock_timestamp()) THEN
    RAISE SQLSTATE 'P1206';
  END IF;

  RETURN QUERY
    SELECT cp.document_id, cp.version_id, cp.version, cp.build_id, cp.revision, hbe.model_spec_hash
    FROM document_publication.current_publications cp
    JOIN public.documents d ON (d.tenant_id, d.id) = (cp.tenant_id, cp.document_id)
    JOIN public.document_versions dv ON (dv.tenant_id, dv.document_id, dv.id, dv.version)
      = (cp.tenant_id, cp.document_id, cp.version_id, cp.version)
    JOIN document_publication.hybrid_build_evidence hbe
      ON (hbe.tenant_id, hbe.build_id, hbe.document_id, hbe.version_id)
       = (cp.tenant_id, cp.build_id, cp.document_id, cp.version_id)
    JOIN vector_index.builds vb ON (vb.tenant_id, vb.id, vb.state) = (t, cp.build_id, 'verified')
    JOIN vector_index.jobs vj ON (vj.tenant_id, vj.id, vj.status) = (t, hbe.job_id, 'completed')
    JOIN vector_index.admission va ON (va.tenant_id, va.grant_id, va.job_id) = (t, hbe.grant_id, hbe.job_id)
    JOIN vector_index.model_registry mr ON mr.model_spec_hash = hbe.model_spec_hash AND mr.state = 'active'
    JOIN index_auth_grant.accepted ag ON ag.job_id = (SELECT vg.source_parse_job_id FROM vector_index.grants vg
                                                      WHERE (vg.tenant_id, vg.id) = (t, hbe.grant_id))
    JOIN upload_recovery.attempts ua
      ON (ua.id, ua.tenant_id, ua.document_id, ua.version_id, ua.generation, ua.state)
       = (ag.attempt_id, t, cp.document_id, cp.version_id, dv.storage_generation, 'stored')
    WHERE cp.tenant_id = t AND d.status = 'active' AND d.current_version = cp.version
      AND dv.recovery_managed AND dv.storage_status = 'stored' AND dv.indexing_status = 'ready'
      AND NOT EXISTS (SELECT 1 FROM vector_index.execution_blocks eb
                      WHERE eb.tenant_id = t AND eb.state = 'blocked'
                        AND (eb.job_id = hbe.job_id OR eb.build_id = hbe.build_id))
      AND (EXISTS (SELECT 1 FROM public.document_acl da
                   WHERE (da.tenant_id, da.document_id, da.role) = (t, d.id, m_role))
        OR EXISTS (SELECT 1 FROM public.document_user_acl dua
                   WHERE (dua.tenant_id, dua.document_id, dua.user_id) = (t, d.id, u)))
    ORDER BY cp.document_id;
END $$;

-- 批次候選/固定來源核對與受控取文（strict_all=true 用於放行前/回覆前重驗，任一失效即整批拒絕）
CREATE FUNCTION document_publication.verify_query_chunks(
  t uuid,
  u uuid,
  s uuid,
  candidate_version_ids uuid[],
  candidate_chunk_indices integer[],
  expected_build_ids uuid[],
  expected_revisions bigint[],
  strict_all boolean DEFAULT false,
  expected_point_ids uuid[] DEFAULT NULL
) RETURNS TABLE (
  document_id uuid,
  version_id uuid,
  version integer,
  build_id uuid,
  publication_revision bigint,
  chunk_index integer,
  page_start integer,
  page_end integer,
  content text,
  content_hash text,
  point_id uuid
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  m_role text;
  n_items integer;
  sorted_doc_ids uuid[];
  sorted_ver_ids uuid[];
  valid_count integer;
  distinct_pair_count integer;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM document_publication.assert_runtime_caller();
  IF t IS NULL OR u IS NULL OR s IS NULL
     OR candidate_version_ids IS NULL OR candidate_chunk_indices IS NULL
     OR expected_build_ids IS NULL OR expected_revisions IS NULL THEN
    RAISE SQLSTATE '22023';
  END IF;
  n_items := cardinality(candidate_version_ids);
  IF n_items < 1 OR n_items > 100
     OR array_ndims(candidate_version_ids) <> 1 OR array_lower(candidate_version_ids, 1) <> 1
     OR array_ndims(candidate_chunk_indices) <> 1 OR array_lower(candidate_chunk_indices, 1) <> 1
     OR array_ndims(expected_build_ids) <> 1 OR array_lower(expected_build_ids, 1) <> 1
     OR array_ndims(expected_revisions) <> 1 OR array_lower(expected_revisions, 1) <> 1
     OR cardinality(candidate_chunk_indices) <> n_items
     OR cardinality(expected_build_ids) <> n_items
     OR cardinality(expected_revisions) <> n_items
     OR array_position(candidate_version_ids, NULL) IS NOT NULL
     OR array_position(candidate_chunk_indices, NULL) IS NOT NULL
     OR array_position(expected_build_ids, NULL) IS NOT NULL
     OR array_position(expected_revisions, NULL) IS NOT NULL THEN
    RAISE SQLSTATE '22023';
  END IF;
  IF expected_point_ids IS NOT NULL THEN
    IF array_ndims(expected_point_ids) <> 1 OR array_lower(expected_point_ids, 1) <> 1
       OR cardinality(expected_point_ids) <> n_items
       OR array_position(expected_point_ids, NULL) IS NOT NULL THEN
      RAISE SQLSTATE '22023';
    END IF;
  END IF;
  IF EXISTS (SELECT 1 FROM unnest(candidate_chunk_indices) AS ci(val) WHERE ci.val < 0)
     OR EXISTS (SELECT 1 FROM unnest(expected_revisions) AS er(val) WHERE er.val < 1) THEN
    RAISE SQLSTATE '22023';
  END IF;
  SELECT count(DISTINCT (r.req_ver, r.req_idx))::integer INTO distinct_pair_count
    FROM unnest(candidate_version_ids, candidate_chunk_indices) AS r(req_ver, req_idx);
  IF distinct_pair_count <> n_items THEN
    RAISE SQLSTATE '22023';
  END IF;

  -- 全域線性鎖序 L0 -> L1 -> L2 -> L3 -> L4
  PERFORM pg_advisory_xact_lock_shared(1201201);
  PERFORM FROM public.users WHERE id = u AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.sessions WHERE id = s AND user_id = u
    AND revoked_at IS NULL AND expires_at > clock_timestamp() FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1206'; END IF;
  PERFORM FROM public.tenants WHERE id = t AND status = 'active' FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  SELECT role INTO m_role FROM public.memberships WHERE (tenant_id, user_id) = (t, u) FOR SHARE;
  IF NOT FOUND THEN RAISE SQLSTATE 'P1204'; END IF;
  IF m_role NOT IN ('admin', 'manager', 'staff', 'viewer') THEN
    RAISE SQLSTATE 'P1205';
  END IF;

  SELECT COALESCE(array_agg(DISTINCT dv.document_id ORDER BY dv.document_id), ARRAY[]::uuid[]),
         COALESCE(array_agg(DISTINCT dv.id ORDER BY dv.id), ARRAY[]::uuid[])
    INTO sorted_doc_ids, sorted_ver_ids
    FROM public.document_versions dv
    WHERE dv.tenant_id = t AND dv.id = ANY(candidate_version_ids);

  -- 分步依 PK 升序加鎖 L6 -> L7 -> L8 -> L10 -> L11 -> L12 -> L13 -> L15 -> L17，杜絕 Deadlock
  IF cardinality(sorted_doc_ids) > 0 THEN
    PERFORM 1 FROM public.documents d WHERE d.tenant_id = t AND d.id = ANY(sorted_doc_ids) ORDER BY d.id FOR SHARE;
    PERFORM 1 FROM public.document_acl da WHERE da.tenant_id = t AND da.document_id = ANY(sorted_doc_ids)
      AND da.role = m_role ORDER BY da.document_id, da.role FOR SHARE;
    PERFORM 1 FROM public.document_user_acl dua WHERE dua.tenant_id = t AND dua.document_id = ANY(sorted_doc_ids)
      AND dua.user_id = u ORDER BY dua.document_id, dua.user_id FOR SHARE;
  END IF;
  IF cardinality(sorted_ver_ids) > 0 THEN
    PERFORM 1 FROM public.document_versions dv WHERE dv.tenant_id = t AND dv.id = ANY(sorted_ver_ids) ORDER BY dv.id FOR SHARE;
    PERFORM 1 FROM public.document_storage_keys dsk WHERE dsk.namespace = 'documents' AND dsk.tenant_id = t
      AND dsk.document_version_id = ANY(sorted_ver_ids) AND dsk.state = 'live' ORDER BY dsk.generation FOR SHARE;
    PERFORM 1 FROM upload_recovery.attempts ua WHERE ua.tenant_id = t
      AND ua.version_id = ANY(sorted_ver_ids) AND ua.state = 'stored' ORDER BY ua.id FOR SHARE;
    PERFORM 1 FROM public.document_index_jobs dij WHERE dij.tenant_id = t
      AND dij.document_version_id = ANY(sorted_ver_ids) ORDER BY dij.id FOR SHARE;
    PERFORM 1 FROM vector_index.builds vb WHERE vb.tenant_id = t AND vb.id = ANY(expected_build_ids) ORDER BY vb.id FOR SHARE;
  END IF;
  IF cardinality(sorted_doc_ids) > 0 THEN
    PERFORM 1 FROM document_publication.current_publications cp WHERE cp.tenant_id = t
      AND cp.document_id = ANY(sorted_doc_ids) ORDER BY cp.document_id FOR SHARE;
  END IF;

  IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND user_id = u
                 AND revoked_at IS NULL AND expires_at > clock_timestamp()) THEN
    RAISE SQLSTATE 'P1206';
  END IF;

  IF strict_all THEN
    WITH req AS (
      SELECT r.req_ver, r.req_idx, r.req_bld, r.req_rev, r.req_pid
      FROM unnest(
        candidate_version_ids, candidate_chunk_indices, expected_build_ids, expected_revisions,
        COALESCE(expected_point_ids, array_fill(NULL::uuid, ARRAY[n_items]))
      ) AS r(req_ver, req_idx, req_bld, req_rev, req_pid)
    ),
    matched AS (
      SELECT r.req_ver, r.req_idx
      FROM req r
      JOIN document_publication.current_publications cp
        ON (cp.tenant_id, cp.version_id, cp.build_id, cp.revision) = (t, r.req_ver, r.req_bld, r.req_rev)
      JOIN public.documents d ON (d.tenant_id, d.id) = (t, cp.document_id)
      JOIN public.document_versions dv ON (dv.tenant_id, dv.document_id, dv.id, dv.version)
        = (t, cp.document_id, cp.version_id, cp.version)
      JOIN public.document_storage_keys dsk
        ON (dsk.namespace, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
         = ('documents', t, cp.document_id, cp.version_id, dv.storage_generation, 'live')
      JOIN public.document_index_jobs dij
        ON (dij.tenant_id, dij.document_version_id, dij.status) = (t, cp.version_id, 'completed')
      JOIN vector_index.builds vb ON (vb.tenant_id, vb.id, vb.state) = (t, cp.build_id, 'verified')
      JOIN document_publication.hybrid_build_evidence hbe
        ON (hbe.tenant_id, hbe.build_id, hbe.document_id, hbe.version_id, hbe.source_generation, hbe.source_completion_hash)
         = (t, cp.build_id, cp.document_id, cp.version_id, dv.storage_generation, dij.completion_hash)
      JOIN vector_index.jobs vj ON (vj.tenant_id, vj.id, vj.status) = (t, hbe.job_id, 'completed')
      JOIN vector_index.admission va ON (va.tenant_id, va.grant_id, va.job_id) = (t, hbe.grant_id, hbe.job_id)
      JOIN vector_index.model_registry mr ON mr.model_spec_hash = hbe.model_spec_hash AND mr.state = 'active'
      JOIN vector_index.grants vg ON (vg.tenant_id, vg.id) = (t, hbe.grant_id)
      JOIN index_auth_grant.accepted ag ON ag.job_id = vg.source_parse_job_id
      JOIN upload_recovery.attempts ua
        ON (ua.id, ua.tenant_id, ua.document_id, ua.version_id, ua.generation, ua.state)
         = (ag.attempt_id, t, cp.document_id, cp.version_id, dv.storage_generation, 'stored')
      JOIN vector_index.manifest_chunks mc
        ON (mc.tenant_id, mc.build_id, mc.chunk_index) = (t, cp.build_id, r.req_idx)
      JOIN public.document_chunks dc
        ON (dc.tenant_id, dc.document_version_id, dc.chunk_index) = (t, cp.version_id, r.req_idx)
      WHERE d.status = 'active' AND d.current_version = cp.version
        AND dv.recovery_managed AND dv.storage_status = 'stored' AND dv.indexing_status = 'ready'
        AND dc.generation = dv.storage_generation
        AND dc.content_hash = mc.content_hash
        AND dc.page_start = mc.page_start
        AND dc.page_end = mc.page_end
        AND (r.req_pid IS NULL OR mc.point_id = r.req_pid)
        AND NOT EXISTS (SELECT 1 FROM vector_index.execution_blocks eb
                        WHERE eb.tenant_id = t AND eb.state = 'blocked'
                          AND (eb.job_id = hbe.job_id OR eb.build_id = hbe.build_id))
        AND (EXISTS (SELECT 1 FROM public.document_acl da
                     WHERE (da.tenant_id, da.document_id, da.role) = (t, d.id, m_role))
          OR EXISTS (SELECT 1 FROM public.document_user_acl dua
                     WHERE (dua.tenant_id, dua.document_id, dua.user_id) = (t, d.id, u)))
    )
    SELECT count(*)::integer INTO valid_count FROM matched;
    IF valid_count <> n_items THEN
      RAISE SQLSTATE 'P1207';
    END IF;
  END IF;

  RETURN QUERY
    WITH req AS (
      SELECT r.ord, r.req_ver, r.req_idx, r.req_bld, r.req_rev, r.req_pid
      FROM unnest(
        candidate_version_ids, candidate_chunk_indices, expected_build_ids, expected_revisions,
        COALESCE(expected_point_ids, array_fill(NULL::uuid, ARRAY[n_items]))
      ) WITH ORDINALITY AS r(req_ver, req_idx, req_bld, req_rev, req_pid, ord)
    )
    SELECT cp.document_id, cp.version_id, cp.version, cp.build_id, cp.revision,
           dc.chunk_index, dc.page_start, dc.page_end, dc.content, dc.content_hash, mc.point_id
    FROM req r
    JOIN document_publication.current_publications cp
      ON (cp.tenant_id, cp.version_id, cp.build_id, cp.revision) = (t, r.req_ver, r.req_bld, r.req_rev)
    JOIN public.documents d ON (d.tenant_id, d.id) = (t, cp.document_id)
    JOIN public.document_versions dv ON (dv.tenant_id, dv.document_id, dv.id, dv.version)
      = (t, cp.document_id, cp.version_id, cp.version)
    JOIN public.document_storage_keys dsk
      ON (dsk.namespace, dsk.tenant_id, dsk.document_id, dsk.document_version_id, dsk.generation, dsk.state)
       = ('documents', t, cp.document_id, cp.version_id, dv.storage_generation, 'live')
    JOIN public.document_index_jobs dij
      ON (dij.tenant_id, dij.document_version_id, dij.status) = (t, cp.version_id, 'completed')
    JOIN vector_index.builds vb ON (vb.tenant_id, vb.id, vb.state) = (t, cp.build_id, 'verified')
    JOIN document_publication.hybrid_build_evidence hbe
      ON (hbe.tenant_id, hbe.build_id, hbe.document_id, hbe.version_id, hbe.source_generation, hbe.source_completion_hash)
       = (t, cp.build_id, cp.document_id, cp.version_id, dv.storage_generation, dij.completion_hash)
    JOIN vector_index.jobs vj ON (vj.tenant_id, vj.id, vj.status) = (t, hbe.job_id, 'completed')
    JOIN vector_index.admission va ON (va.tenant_id, va.grant_id, va.job_id) = (t, hbe.grant_id, hbe.job_id)
    JOIN vector_index.model_registry mr ON mr.model_spec_hash = hbe.model_spec_hash AND mr.state = 'active'
    JOIN vector_index.grants vg ON (vg.tenant_id, vg.id) = (t, hbe.grant_id)
    JOIN index_auth_grant.accepted ag ON ag.job_id = vg.source_parse_job_id
    JOIN upload_recovery.attempts ua
      ON (ua.id, ua.tenant_id, ua.document_id, ua.version_id, ua.generation, ua.state)
       = (ag.attempt_id, t, cp.document_id, cp.version_id, dv.storage_generation, 'stored')
    JOIN vector_index.manifest_chunks mc
      ON (mc.tenant_id, mc.build_id, mc.chunk_index) = (t, cp.build_id, r.req_idx)
    JOIN public.document_chunks dc
      ON (dc.tenant_id, dc.document_version_id, dc.chunk_index) = (t, cp.version_id, r.req_idx)
    WHERE d.status = 'active' AND d.current_version = cp.version
      AND dv.recovery_managed AND dv.storage_status = 'stored' AND dv.indexing_status = 'ready'
      AND dc.generation = dv.storage_generation
      AND dc.content_hash = mc.content_hash
      AND dc.page_start = mc.page_start
      AND dc.page_end = mc.page_end
      AND (r.req_pid IS NULL OR mc.point_id = r.req_pid)
      AND NOT EXISTS (SELECT 1 FROM vector_index.execution_blocks eb
                      WHERE eb.tenant_id = t AND eb.state = 'blocked'
                        AND (eb.job_id = hbe.job_id OR eb.build_id = hbe.build_id))
      AND (EXISTS (SELECT 1 FROM public.document_acl da
                   WHERE (da.tenant_id, da.document_id, da.role) = (t, d.id, m_role))
        OR EXISTS (SELECT 1 FROM public.document_user_acl dua
                   WHERE (dua.tenant_id, dua.document_id, dua.user_id) = (t, d.id, u)))
    ORDER BY r.ord;
END $$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA document_publication FROM PUBLIC, agent_runtime;
ALTER FUNCTION document_publication.assert_runtime_caller() OWNER TO agent_publication_owner;
ALTER FUNCTION document_publication.get_document_status_info(uuid, uuid, uuid, uuid, uuid) OWNER TO agent_publication_owner;
ALTER FUNCTION document_publication.publish(uuid, uuid, uuid, uuid, uuid, uuid, bigint) OWNER TO agent_publication_owner;
ALTER FUNCTION document_publication.list_authorized_publications(uuid, uuid, uuid) OWNER TO agent_publication_owner;
ALTER FUNCTION document_publication.verify_query_chunks(uuid, uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[])
  OWNER TO agent_publication_owner;
GRANT EXECUTE ON FUNCTION
  document_publication.get_document_status_info(uuid, uuid, uuid, uuid, uuid),
  document_publication.publish(uuid, uuid, uuid, uuid, uuid, uuid, bigint),
  document_publication.list_authorized_publications(uuid, uuid, uuid),
  document_publication.verify_query_chunks(uuid, uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[])
  TO agent_runtime;
REVOKE CREATE ON SCHEMA document_publication FROM agent_publication_owner;

-- 7. Postflight 角色雙向閉包、敏感表與函式安全驗證
DO $$
BEGIN
  IF EXISTS (
    SELECT FROM pg_roles r WHERE r.rolname = 'agent_publication_owner'
      AND (r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)
  )
  OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole = 'agent_publication_owner'::regrole)
  OR EXISTS (
    SELECT FROM pg_roles r WHERE r.rolname <> 'agent_publication_owner' AND r.oid <> current_user::regrole
      AND (pg_has_role(r.oid, 'agent_publication_owner', 'MEMBER')
        OR pg_has_role(r.oid, 'agent_publication_owner', 'SET')
        OR pg_has_role('agent_publication_owner', r.oid, 'MEMBER')
        OR pg_has_role('agent_publication_owner', r.oid, 'SET'))
  )
  OR EXISTS (
    SELECT FROM pg_roles l JOIN pg_roles e ON (e.oid = l.oid OR pg_has_role(l.oid, e.oid, 'MEMBER'))
    WHERE l.oid <> current_user::regrole
      AND (l.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid = l.oid))
      AND (has_schema_privilege(e.oid, 'document_publication', 'CREATE')
        OR has_table_privilege(e.oid, 'document_publication.current_publications', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(e.oid, 'document_publication.hybrid_build_evidence', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_any_column_privilege(e.oid, 'document_publication.current_publications', 'SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(e.oid, 'document_publication.hybrid_build_evidence', 'SELECT,INSERT,UPDATE,REFERENCES')
        OR has_table_privilege(e.oid, 'public.document_chunks', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_any_column_privilege(e.oid, 'public.document_chunks', 'SELECT,INSERT,UPDATE,REFERENCES'))
  )
  OR has_column_privilege('agent_publication_owner', 'public.document_versions', 'active_storage_key', 'SELECT,UPDATE')
  OR has_column_privilege('agent_publication_owner', 'public.document_storage_keys', 'storage_key', 'SELECT,UPDATE')
  OR has_column_privilege('agent_publication_owner', 'index_auth_grant.accepted', 'storage_key', 'SELECT,UPDATE')
  OR has_column_privilege('agent_publication_owner', 'vector_index.manifest_chunks', 'vector_f32', 'SELECT,UPDATE')
  OR has_table_privilege('agent_publication_owner', 'upload_recovery.attempts', 'INSERT,DELETE,TRUNCATE')
  OR has_table_privilege('agent_publication_owner', 'public.document_chunks', 'INSERT,UPDATE,DELETE,TRUNCATE')
  OR has_table_privilege('agent_publication_owner', 'vector_index.grants', 'INSERT,UPDATE,DELETE,TRUNCATE')
  OR has_table_privilege('agent_publication_owner', 'vector_index.manifests', 'INSERT,UPDATE,DELETE,TRUNCATE')
  OR has_table_privilege('agent_publication_owner', 'vector_index.manifest_chunks', 'INSERT,UPDATE,DELETE,TRUNCATE')
  OR has_table_privilege('agent_publication_owner', 'vector_index.admission', 'INSERT,UPDATE,DELETE,TRUNCATE')
  OR has_table_privilege('agent_upload_owner', 'document_publication.current_publications', 'INSERT,UPDATE,DELETE,TRUNCATE')
  OR has_table_privilege('agent_upload_owner', 'document_publication.hybrid_build_evidence', 'INSERT,UPDATE,DELETE,TRUNCATE')
  OR has_table_privilege('agent_vector_owner', 'document_publication.hybrid_build_evidence', 'INSERT,UPDATE,DELETE,TRUNCATE')
  OR has_table_privilege('agent_runtime', 'document_publication.current_publications', 'SELECT,INSERT,UPDATE,DELETE')
  OR has_table_privilege('agent_runtime', 'document_publication.hybrid_build_evidence', 'SELECT,INSERT,UPDATE,DELETE')
  OR has_table_privilege('agent_runtime', 'public.document_storage_keys', 'SELECT,INSERT,UPDATE,DELETE')
  OR has_table_privilege('agent_runtime', 'index_auth_grant.accepted', 'SELECT,INSERT,UPDATE,DELETE')
  OR has_table_privilege('agent_runtime', 'upload_recovery.attempts', 'SELECT,INSERT,UPDATE,DELETE')
  OR has_table_privilege('agent_runtime', 'vector_index.manifests', 'SELECT,INSERT,UPDATE,DELETE')
  OR has_table_privilege('agent_runtime', 'vector_index.manifest_chunks', 'SELECT,INSERT,UPDATE,DELETE')
  OR EXISTS (
    SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'document_publication'
      AND p.proname IN ('get_document_status_info', 'publish', 'list_authorized_publications', 'verify_query_chunks')
      AND (p.proowner <> 'agent_publication_owner'::regrole OR NOT p.prosecdef
        OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp'])
  ) THEN
    RAISE EXCEPTION 'M2-04-A 角色權限閉包或受控函式安全驗證失敗';
  END IF;
END $$;
