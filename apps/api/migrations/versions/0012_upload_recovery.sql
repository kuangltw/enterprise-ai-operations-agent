-- 正式 Migration：建立上傳復原契約（upload_recovery schema）、agent_upload_owner／agent_runtime 權限分離與永久儲存鍵換鍵／退役機制。
-- 以 pg_advisory_xact_lock(1201201) 作為維護窗口鎖序起點；SQLSTATE P1201=身分或會話失效、P1202=狀態或參數不符、P1203=安全或隔離前置條件違規。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.documents, public.document_versions, public.document_storage_keys,
  public.document_index_jobs IN ACCESS EXCLUSIVE MODE NOWAIT;

-- 固定角色由 Migration 建立。叢集內若已有同名角色，不能沿用未知的權限。
CREATE ROLE agent_upload_owner NOLOGIN NOSUPERUSER NOBYPASSRLS;
CREATE ROLE agent_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS;
CREATE SCHEMA upload_recovery;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public, upload_recovery TO agent_upload_owner, agent_runtime;

ALTER TABLE public.document_versions ADD COLUMN recovery_managed boolean NOT NULL DEFAULT false;
-- 舊 Uploader 用 storage_key 執行 SELECT。即使舊連線仍使用管理角色，
-- 原 SQL 也必須在 MinIO I/O 之前結構性失敗。
ALTER TABLE public.document_versions RENAME COLUMN storage_key TO active_storage_key;
ALTER TABLE public.document_storage_keys ADD CONSTRAINT uq_storage_key_identity
  UNIQUE (namespace, storage_key, tenant_id, document_id, document_version_id, generation);

CREATE TABLE upload_recovery.attempts (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  namespace text GENERATED ALWAYS AS ('documents'::text) STORED,
  tenant_id uuid NOT NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  actor_id uuid NOT NULL,
  generation uuid NOT NULL,
  storage_key text NOT NULL,
  expected_size integer NOT NULL CHECK (expected_size BETWEEN 5 AND 10485760),
  state text NOT NULL DEFAULT 'armed' CHECK (state IN ('armed', 'uncertain', 'stored', 'waiting_fence')),
  armed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (namespace, storage_key),
  FOREIGN KEY (namespace, storage_key, tenant_id, document_id, version_id, generation)
    REFERENCES public.document_storage_keys
      (namespace, storage_key, tenant_id, document_id, document_version_id, generation),
  FOREIGN KEY (actor_id) REFERENCES public.users (id)
);

CREATE OR REPLACE FUNCTION public.protect_document_version_identity() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
  IF (NEW.id, NEW.tenant_id, NEW.document_id, NEW.recovery_managed)
     IS DISTINCT FROM (OLD.id, OLD.tenant_id, OLD.document_id, OLD.recovery_managed)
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

CREATE OR REPLACE FUNCTION public.register_document_version_key() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
  INSERT INTO public.document_storage_keys
    (namespace, storage_key, tenant_id, document_id, document_version_id, generation, state)
    VALUES (NEW.storage_namespace, NEW.active_storage_key, NEW.tenant_id, NEW.document_id,
            NEW.id, NEW.storage_generation, 'live');
  RETURN NEW;
END
$body$;

CREATE FUNCTION upload_recovery.guard_publication() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
  IF NEW.current_version IS NOT NULL AND EXISTS (
    SELECT FROM public.document_versions
    WHERE (tenant_id, document_id, version) = (NEW.tenant_id, NEW.id, NEW.current_version)
      AND recovery_managed AND (storage_status <> 'stored' OR indexing_status <> 'ready')
  ) THEN
    RAISE EXCEPTION '受管版本須儲存並索引完成才能發布' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END
$body$;
CREATE TRIGGER guard_managed_publication BEFORE UPDATE OF current_version ON public.documents
  FOR EACH ROW EXECUTE FUNCTION upload_recovery.guard_publication();

-- 服務登入是可信應用邊界。使用者身分來自已驗證的 API session，
-- 不是 HTTP 自訂欄位。每次交易重新鎖定及核對授權。
CREATE FUNCTION upload_recovery.lock_request(t uuid, u uuid, s uuid, request_id uuid)
RETURNS void LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' OR request_id IS NULL THEN
    RAISE EXCEPTION '上傳需要 READ COMMITTED 與冪等鍵' USING ERRCODE = '22023';
  END IF;
  -- 既有 API 以 schema owner/初始角色連線時一律停止，避免在共用特權配置啟用換鍵。
  IF NOT pg_has_role(session_user, 'agent_runtime', 'USAGE')
     OR EXISTS (SELECT FROM pg_roles WHERE rolname = session_user
       AND (rolsuper OR rolcreaterole OR rolbypassrls OR rolreplication))
     OR has_column_privilege(session_user, 'public.document_versions', 'active_storage_key', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_versions', 'storage_generation', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_storage_keys', 'storage_key', 'SELECT')
     OR has_column_privilege(session_user, 'public.document_versions', 'storage_status', 'UPDATE')
     OR has_any_column_privilege(session_user, 'public.document_index_jobs', 'INSERT')
     OR pg_has_role(session_user, 'agent_upload_owner', 'MEMBER') THEN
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

CREATE FUNCTION upload_recovery.lock_version(t uuid, u uuid, request_id uuid)
RETURNS public.document_versions LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
DECLARE
  target public.document_versions;
BEGIN
  SELECT * INTO target FROM public.document_versions WHERE (tenant_id, idempotency_key) = (t, request_id);
  IF NOT FOUND THEN RETURN NULL; END IF;
  PERFORM FROM public.documents WHERE (tenant_id, id, owner_id, status) = (t, target.document_id, u, 'active')
    FOR UPDATE;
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

CREATE FUNCTION upload_recovery.claim(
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
  PERFORM upload_recovery.lock_request(t, u, s, request_id);
  IF label IS NULL OR length(label) NOT BETWEEN 1 AND 255 OR digest IS NULL
     OR digest !~ '^[0-9a-f]{64}$' OR size_bytes IS NULL OR size_bytes NOT BETWEEN 5 AND 10485760 THEN
    RAISE SQLSTATE '22023';
  END IF;
  target := upload_recovery.lock_version(t, u, request_id);
  IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND expires_at > clock_timestamp()) THEN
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
      (id, tenant_id, document_id, version, active_storage_key, sha256, idempotency_key, recovery_managed)
      VALUES (ver, t, doc, 1, key, digest, request_id, true);
    INSERT INTO public.document_user_acl (tenant_id, document_id, user_id) VALUES (t, doc, u);
  ELSE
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
    IF target.storage_status = 'stored' AND prior.id = replace_attempt THEN
      RAISE SQLSTATE 'P1203';
    END IF;
    IF NOT target.recovery_managed OR target.storage_status NOT IN ('pending_upload', 'failed')
       OR target.indexing_status <> 'pending' OR prior.id IS DISTINCT FROM replace_attempt
       OR prior.state NOT IN ('armed', 'uncertain')
       OR EXISTS (SELECT FROM public.documents WHERE (tenant_id, id) = (t, doc) AND current_version IS NOT NULL)
       OR EXISTS (SELECT FROM public.document_index_jobs WHERE (tenant_id, document_version_id) = (t, ver)) THEN
      RAISE SQLSTATE 'P1202';
    END IF;
    -- 期限僅授權隔離舊鍵。它不證明任何舊 PUT 已排空。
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

CREATE FUNCTION upload_recovery.finish(
  t uuid, u uuid, s uuid, request_id uuid, ver uuid, gen uuid, token uuid, verified boolean
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
DECLARE
  target public.document_versions;
  current_attempt upload_recovery.attempts;
BEGIN
  PERFORM upload_recovery.lock_request(t, u, s, request_id);
  target := upload_recovery.lock_version(t, u, request_id);
  IF NOT EXISTS (SELECT FROM public.sessions WHERE id = s AND expires_at > clock_timestamp()) THEN
    RAISE SQLSTATE 'P1201';
  END IF;
  IF target.id IS NULL OR target.id IS DISTINCT FROM ver OR target.storage_generation IS DISTINCT FROM gen
     OR verified IS NULL THEN RAISE SQLSTATE 'P1202'; END IF;
  IF NOT target.recovery_managed THEN
    IF token IS NULL AND verified AND target.storage_status = 'stored' AND EXISTS (
      SELECT FROM public.document_index_jobs WHERE (tenant_id, document_version_id) = (t, ver)
    ) THEN RETURN; END IF;
    RAISE SQLSTATE 'P1203';
  END IF;
  SELECT * INTO current_attempt FROM upload_recovery.attempts
    WHERE id = token AND (tenant_id, version_id, generation, actor_id, storage_key)
      = (t, ver, gen, u, target.active_storage_key) FOR UPDATE;
  IF NOT FOUND OR current_attempt.state = 'waiting_fence' THEN RAISE SQLSTATE 'P1202'; END IF;
  IF current_attempt.state = 'stored' THEN
    IF NOT verified THEN RAISE SQLSTATE 'P1203'; END IF;
    RETURN;
  END IF;
  IF verified THEN
    UPDATE upload_recovery.attempts SET state = 'stored' WHERE id = token;
    UPDATE public.document_versions SET storage_status = 'stored'
      WHERE (tenant_id, id, storage_generation) = (t, ver, gen);
    INSERT INTO public.document_index_jobs (tenant_id, document_version_id) VALUES (t, ver);
  ELSE
    UPDATE upload_recovery.attempts SET state = 'uncertain' WHERE id = token;
    UPDATE public.document_versions SET storage_status = 'failed'
      WHERE (tenant_id, id, storage_generation) = (t, ver, gen);
  END IF;
END
$body$;

-- API 只能查詢文件中繼資料及執行 M1 會員管理。舊版查詢在接觸物件儲存前就會失敗。
GRANT SELECT, INSERT ON public.users, public.sessions, public.memberships,
  public.membership_warehouse_scopes TO agent_runtime;
GRANT SELECT ON public.tenants, public.tenant_warehouses TO agent_runtime;
GRANT UPDATE (revoked_at) ON public.sessions TO agent_runtime;
GRANT UPDATE (role), DELETE ON public.memberships TO agent_runtime;
GRANT DELETE ON public.membership_warehouse_scopes TO agent_runtime;
GRANT SELECT ON public.documents, public.document_acl, public.document_user_acl TO agent_runtime;
GRANT SELECT (tenant_id, document_id, version, storage_status, indexing_status)
  ON public.document_versions TO agent_runtime;

GRANT SELECT ON public.users, public.sessions, public.tenants, public.memberships,
  public.documents, public.document_versions, public.document_user_acl, public.document_storage_keys,
  public.document_index_jobs TO agent_upload_owner;
GRANT UPDATE (status) ON public.users, public.tenants, public.documents TO agent_upload_owner;
GRANT UPDATE (revoked_at) ON public.sessions TO agent_upload_owner;
GRANT UPDATE (role) ON public.memberships TO agent_upload_owner;
GRANT UPDATE (user_id) ON public.document_user_acl TO agent_upload_owner;
GRANT INSERT ON public.documents, public.document_versions, public.document_user_acl TO agent_upload_owner;
GRANT UPDATE (active_storage_key, storage_status) ON public.document_versions TO agent_upload_owner;
GRANT INSERT (storage_key, tenant_id, document_id, document_version_id, generation, state),
  UPDATE (state, retired_at) ON public.document_storage_keys TO agent_upload_owner;
GRANT INSERT (tenant_id, document_version_id) ON public.document_index_jobs TO agent_upload_owner;
GRANT SELECT, INSERT ON upload_recovery.attempts TO agent_upload_owner;
GRANT UPDATE (state) ON upload_recovery.attempts TO agent_upload_owner;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA upload_recovery FROM PUBLIC;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA upload_recovery TO agent_upload_owner;
ALTER FUNCTION upload_recovery.claim(uuid, uuid, uuid, uuid, text, text, integer, uuid) OWNER TO agent_upload_owner;
ALTER FUNCTION upload_recovery.finish(uuid, uuid, uuid, uuid, uuid, uuid, uuid, boolean) OWNER TO agent_upload_owner;
GRANT EXECUTE ON FUNCTION upload_recovery.claim(uuid, uuid, uuid, uuid, text, text, integer, uuid),
  upload_recovery.finish(uuid, uuid, uuid, uuid, uuid, uuid, uuid, boolean) TO agent_runtime;
