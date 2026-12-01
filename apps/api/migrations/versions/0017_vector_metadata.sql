-- 維護窗口內建立靜態資料結構；歷史 epoch 存在不代表目前授權有效。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '5000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.document_index_jobs, index_auth_grant.accepted, index_auth_epoch.history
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
       AND r.oid NOT IN ('pg_read_all_data'::regrole, 'pg_write_all_data'::regrole) AND
       (pg_has_role(r.oid, 'pg_read_all_data', 'MEMBER') OR pg_has_role(r.oid, 'pg_write_all_data', 'MEMBER')))
     OR to_regnamespace('vector_index') IS NOT NULL
  THEN RAISE EXCEPTION '向量中繼資料維護窗口或權限前置條件不符'; END IF;
END $$;
ALTER TABLE public.document_index_jobs ADD CONSTRAINT vector_source_identity_unique
  UNIQUE (id, tenant_id, document_version_id, status, completion_hash);
CREATE SCHEMA vector_index;
REVOKE ALL ON SCHEMA vector_index FROM PUBLIC;
CREATE TABLE vector_index.grants (
  tenant_id uuid NOT NULL, id uuid NOT NULL DEFAULT gen_random_uuid(), request_id uuid NOT NULL,
  kind text NOT NULL CHECK (kind IN ('initial', 'rebuild')),
  source_parse_job_id uuid NOT NULL REFERENCES index_auth_grant.accepted(job_id),
  version_id uuid NOT NULL,
  source_status text GENERATED ALWAYS AS ('completed'::text) STORED NOT NULL,
  source_completion_hash text NOT NULL CHECK (source_completion_hash ~ '^[0-9a-f]{64}$'),
  model_spec_hash text NOT NULL CHECK (model_spec_hash ~ '^[0-9a-f]{64}$'),
  user_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  tenant_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  membership_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  document_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  acl_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  accepted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, request_id),
  FOREIGN KEY (source_parse_job_id, tenant_id, version_id, source_status, source_completion_hash)
    REFERENCES public.document_index_jobs(id, tenant_id, document_version_id, status, completion_hash)
);
CREATE UNIQUE INDEX vector_initial_once ON vector_index.grants (tenant_id, source_parse_job_id, model_spec_hash)
 WHERE kind = 'initial';
CREATE TABLE vector_index.jobs (
  tenant_id uuid NOT NULL, id uuid NOT NULL DEFAULT gen_random_uuid(), grant_id uuid NOT NULL,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'revoked')),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(), revoked_at timestamptz, revoke_reason text,
  PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, grant_id),
  FOREIGN KEY (tenant_id, grant_id) REFERENCES vector_index.grants(tenant_id, id),
  CHECK ((status = 'pending' AND revoked_at IS NULL AND revoke_reason IS NULL) OR
         (status = 'revoked' AND revoked_at IS NOT NULL AND revoke_reason IS NOT NULL
          AND revoke_reason IN ('cancelled', 'authorization_revoked') AND revoked_at >= created_at))
);
CREATE FUNCTION vector_index.protect_grants() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
 RAISE EXCEPTION '向量中繼資料授權不可變更'; END $$;
CREATE FUNCTION vector_index.protect_jobs() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
 IF TG_OP = 'INSERT' THEN
   IF NEW.status <> 'pending' THEN RAISE EXCEPTION '向量工作必須以 pending 建立'; END IF;
   RETURN NEW;
 END IF;
 IF TG_OP <> 'UPDATE' OR OLD.status <> 'pending' OR NEW.status <> 'revoked'
    OR (NEW.tenant_id, NEW.id, NEW.grant_id, NEW.created_at) IS DISTINCT FROM
       (OLD.tenant_id, OLD.id, OLD.grant_id, OLD.created_at)
 THEN RAISE EXCEPTION '向量工作僅允許撤銷'; END IF;
 RETURN NEW; END $$;
REVOKE ALL ON ALL TABLES IN SCHEMA vector_index FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA vector_index FROM PUBLIC;
CREATE TRIGGER protect_grants_row BEFORE UPDATE OR DELETE ON vector_index.grants FOR EACH ROW EXECUTE FUNCTION vector_index.protect_grants();
CREATE TRIGGER protect_grants_truncate BEFORE TRUNCATE ON vector_index.grants FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_grants();
CREATE TRIGGER protect_jobs_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.jobs FOR EACH ROW EXECUTE FUNCTION vector_index.protect_jobs();
CREATE TRIGGER protect_jobs_truncate BEFORE TRUNCATE ON vector_index.jobs FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_jobs();
ALTER TABLE vector_index.grants ENABLE ALWAYS TRIGGER protect_grants_row;
ALTER TABLE vector_index.grants ENABLE ALWAYS TRIGGER protect_grants_truncate;
ALTER TABLE vector_index.jobs ENABLE ALWAYS TRIGGER protect_jobs_row;
ALTER TABLE vector_index.jobs ENABLE ALWAYS TRIGGER protect_jobs_truncate;
