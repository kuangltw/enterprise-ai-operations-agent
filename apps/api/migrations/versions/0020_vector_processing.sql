-- 0020 向量處理階段許可、受控 Chunk 批次讀取、持久執行封鎖、Manifest/Operation 對帳與候選 Head；
-- 嚴禁修改 public.documents.current_version、public.document_versions.indexing_status 或授予任何查詢權。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '5000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.users, public.sessions, public.tenants, public.memberships,
  public.documents, public.document_user_acl, public.document_versions,
  public.document_storage_keys, upload_recovery.attempts, public.document_index_jobs,
  public.document_chunks, index_auth_grant.accepted, index_auth_epoch.history,
  vector_index.grants, vector_index.jobs, vector_index.admission,
  vector_index.worker_login_identities, vector_index.worker_bindings,
  vector_index.builds, vector_index.leases
  IN ACCESS EXCLUSIVE MODE NOWAIT;

DO $$
DECLARE
  c_name name;
  core_roles text[] := ARRAY[
    'agent_vector_owner', 'agent_vector_worker', 'agent_runtime', 'agent_upload_owner',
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
     OR to_regclass('vector_index.execution_blocks') IS NOT NULL
     OR to_regclass('vector_index.stage_permits') IS NOT NULL
     OR to_regclass('vector_index.manifests') IS NOT NULL
     OR to_regclass('vector_index.operations') IS NOT NULL
     OR to_regclass('vector_index.candidate_heads') IS NOT NULL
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
     OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'vector_index') <> 17
     OR (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
         JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'vector_index' AND NOT t.tgisinternal AND t.tgenabled = 'A') <> 14
  THEN
    RAISE EXCEPTION '向量處理維護窗口或前置條件不符';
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

  -- 卸除 0019 jobs/builds/leases 需擴充之 CHECK 約束
  ALTER TABLE vector_index.jobs DROP CONSTRAINT ck_vector_jobs_status;
  ALTER TABLE vector_index.jobs DROP CONSTRAINT ck_vector_jobs_state_invariants;

  FOR c_name IN
    SELECT conname FROM pg_constraint
    WHERE conrelid = 'vector_index.builds'::regclass AND contype = 'c'
      AND pg_get_constraintdef(oid) NOT LIKE '%attempt_number%'
  LOOP
    EXECUTE format('ALTER TABLE vector_index.builds DROP CONSTRAINT %I', c_name);
  END LOOP;

  FOR c_name IN
    SELECT conname FROM pg_constraint
    WHERE conrelid = 'vector_index.leases'::regclass AND contype = 'c'
      AND pg_get_constraintdef(oid) NOT LIKE '%attempt_number%'
      AND pg_get_constraintdef(oid) NOT LIKE '%expires_at > claimed_at%'
  LOOP
    EXECUTE format('ALTER TABLE vector_index.leases DROP CONSTRAINT %I', c_name);
  END LOOP;
END $$;

-- 1. 保護 public.document_chunks 不可變（ENABLE ALWAYS），並僅授 agent_vector_owner 最小欄級 SELECT
CREATE FUNCTION public.protect_document_chunks() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  RAISE EXCEPTION '文件解析區塊不可變更或刪除';
END $$;
REVOKE ALL ON FUNCTION public.protect_document_chunks() FROM PUBLIC;
CREATE TRIGGER protect_document_chunks_row BEFORE UPDATE OR DELETE ON public.document_chunks
  FOR EACH ROW EXECUTE FUNCTION public.protect_document_chunks();
CREATE TRIGGER protect_document_chunks_truncate BEFORE TRUNCATE ON public.document_chunks
  FOR EACH STATEMENT EXECUTE FUNCTION public.protect_document_chunks();
ALTER TABLE public.document_chunks ENABLE ALWAYS TRIGGER protect_document_chunks_row;
ALTER TABLE public.document_chunks ENABLE ALWAYS TRIGGER protect_document_chunks_truncate;

-- 2. 上游表最小複合唯一鍵補充（供 stage_permits 與 candidate_heads 強外鍵綁定）
ALTER TABLE index_auth_grant.accepted
  ADD CONSTRAINT uq_accepted_vector_source_identity
  UNIQUE (job_id, tenant_id, document_id, version_id, generation);

ALTER TABLE vector_index.grants
  ADD CONSTRAINT uq_vector_grant_permit_auth
  UNIQUE (tenant_id, id, version_id, model_spec_hash, user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch),
  ADD CONSTRAINT uq_vector_grant_head_scope
  UNIQUE (tenant_id, id, version_id, model_spec_hash, source_completion_hash, accepted_at);

-- 3. 擴充 vector_index.builds、leases、jobs 狀態機
ALTER TABLE vector_index.builds
  ADD COLUMN frozen_at timestamptz,
  ADD COLUMN verified_at timestamptz,
  ADD COLUMN manifest_hash text CHECK (manifest_hash IS NULL OR manifest_hash ~ '^[0-9a-f]{64}$');

ALTER TABLE vector_index.builds
  ADD CONSTRAINT ck_vector_builds_state CHECK (state IN ('collecting', 'frozen', 'verified', 'abandoned')),
  ADD CONSTRAINT ck_vector_builds_state_invariants CHECK (
    (state = 'collecting' AND frozen_at IS NULL AND verified_at IS NULL AND abandoned_at IS NULL AND abandon_reason IS NULL AND manifest_hash IS NULL)
    OR (state = 'frozen' AND frozen_at IS NOT NULL AND frozen_at >= created_at AND verified_at IS NULL AND abandoned_at IS NULL AND abandon_reason IS NULL AND manifest_hash IS NOT NULL)
    OR (state = 'verified' AND frozen_at IS NOT NULL AND frozen_at >= created_at AND verified_at IS NOT NULL AND verified_at >= frozen_at AND abandoned_at IS NULL AND abandon_reason IS NULL AND manifest_hash IS NOT NULL)
    OR (state = 'abandoned' AND abandoned_at IS NOT NULL AND abandoned_at >= COALESCE(frozen_at, created_at) AND verified_at IS NULL
        AND ((frozen_at IS NULL AND manifest_hash IS NULL) OR (frozen_at IS NOT NULL AND frozen_at >= created_at AND manifest_hash IS NOT NULL))
        AND abandon_reason IN ('retry_scheduled', 'lease_expired', 'cancelled', 'authorization_revoked', 'watchdog_timeout', 'retry_exhausted', 'permanent_error', 'execution_blocked', 'qdrant_mismatch', 'qdrant_write_unknown'))
  );

DROP INDEX vector_index.uq_active_vector_build;
CREATE UNIQUE INDEX uq_active_vector_build ON vector_index.builds(tenant_id, job_id) WHERE state IN ('collecting', 'frozen');
CREATE UNIQUE INDEX uq_verified_vector_build ON vector_index.builds(tenant_id, job_id) WHERE state = 'verified';

CREATE OR REPLACE FUNCTION vector_index.protect_build() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'collecting' OR NEW.frozen_at IS NOT NULL OR NEW.verified_at IS NOT NULL
       OR NEW.abandoned_at IS NOT NULL OR NEW.abandon_reason IS NOT NULL OR NEW.manifest_hash IS NOT NULL THEN
      RAISE EXCEPTION '向量 build 必須以 collecting 建立';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (NEW.tenant_id, NEW.id, NEW.job_id, NEW.grant_id, NEW.source_generation, NEW.attempt_number, NEW.created_at) IS DISTINCT FROM
        (OLD.tenant_id, OLD.id, OLD.job_id, OLD.grant_id, OLD.source_generation, OLD.attempt_number, OLD.created_at)
     OR OLD.state IN ('verified', 'abandoned') THEN
    RAISE EXCEPTION '向量 build 狀態轉移不合法';
  END IF;
  IF (OLD.state = 'collecting' AND NEW.state IN ('frozen', 'abandoned'))
     OR (OLD.state = 'frozen' AND NEW.state IN ('verified', 'abandoned')
         AND NEW.frozen_at IS NOT DISTINCT FROM OLD.frozen_at
         AND NEW.manifest_hash IS NOT DISTINCT FROM OLD.manifest_hash) THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION '向量 build 僅允許單向推進: % -> %', OLD.state, NEW.state;
END $$;

ALTER TABLE vector_index.leases
  ADD CONSTRAINT ck_vector_leases_state CHECK (state IN ('active', 'released_retry', 'expired', 'cancelled', 'failed', 'revoked', 'completed')),
  ADD CONSTRAINT ck_vector_leases_state_invariants CHECK (
    (state = 'active' AND ended_at IS NULL AND end_reason IS NULL)
    OR (ended_at IS NOT NULL AND ended_at >= claimed_at AND (
         (state = 'released_retry' AND end_reason = 'retry_scheduled')
      OR (state = 'expired' AND end_reason IN ('lease_expired', 'retry_exhausted'))
      OR (state = 'cancelled' AND end_reason = 'cancelled')
      OR (state = 'revoked' AND end_reason = 'authorization_revoked')
      OR (state = 'completed' AND end_reason = 'completed')
      OR (state = 'failed' AND end_reason IN ('watchdog_timeout', 'retry_exhausted', 'permanent_error', 'execution_blocked', 'qdrant_mismatch', 'qdrant_write_unknown'))
    ))
  );

ALTER TABLE vector_index.jobs
  ADD COLUMN completed_at timestamptz,
  ADD COLUMN completed_build_id uuid,
  ADD CONSTRAINT fk_vector_jobs_completed_build FOREIGN KEY (tenant_id, id, completed_build_id)
    REFERENCES vector_index.builds(tenant_id, job_id, id) ON DELETE RESTRICT,
  ADD CONSTRAINT ck_vector_jobs_status CHECK (status IN ('pending', 'processing', 'retry_wait', 'completed', 'failed', 'revoked')),
  ADD CONSTRAINT ck_vector_jobs_state_invariants CHECK (
    updated_at >= created_at
    AND (
      (status = 'pending'
        AND attempt_count = 0
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND completed_build_id IS NULL AND completed_at IS NULL
        AND next_attempt_at IS NULL AND error_code IS NULL
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'processing'
        AND attempt_count BETWEEN 1 AND 3
        AND current_lease_id IS NOT NULL AND current_build_id IS NOT NULL
        AND completed_build_id IS NULL AND completed_at IS NULL
        AND next_attempt_at IS NULL AND error_code IS NULL
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'retry_wait'
        AND attempt_count BETWEEN 1 AND 2
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND completed_build_id IS NULL AND completed_at IS NULL
        AND next_attempt_at IS NOT NULL AND next_attempt_at > updated_at
        AND error_code = 'transient_error'
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'completed'
        AND attempt_count BETWEEN 1 AND 3
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND completed_build_id IS NOT NULL AND completed_at IS NOT NULL AND completed_at >= created_at
        AND next_attempt_at IS NULL AND error_code IS NULL
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'failed'
        AND attempt_count BETWEEN 1 AND 3
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND completed_build_id IS NULL AND completed_at IS NULL
        AND next_attempt_at IS NULL
        AND error_code IN ('retry_exhausted', 'permanent_error', 'watchdog_timeout', 'execution_blocked', 'qdrant_mismatch', 'qdrant_write_unknown')
        AND revoked_at IS NULL AND revoke_reason IS NULL)
      OR (status = 'revoked'
        AND attempt_count BETWEEN 0 AND 3
        AND current_lease_id IS NULL AND current_build_id IS NULL
        AND completed_build_id IS NULL AND completed_at IS NULL
        AND next_attempt_at IS NULL AND error_code IS NULL
        AND revoked_at IS NOT NULL AND revoked_at >= created_at
        AND revoke_reason IN ('cancelled', 'authorization_revoked'))
    )
  );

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
  IF OLD.status IN ('completed', 'failed', 'revoked') THEN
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
     OR (OLD.status = 'processing' AND NEW.status IN ('retry_wait', 'completed', 'failed', 'revoked')
         AND NEW.attempt_count = OLD.attempt_count) THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION '向量工作狀態轉移不合法: % -> %', OLD.status, NEW.status;
END $$;

-- 4. 持久執行封鎖表（跨 build / 新租約 / binding 換代 / Worker 重啟持續生效；一般 Worker 與 owner 無 UPDATE 權限）
CREATE TABLE vector_index.execution_blocks (
  tenant_id uuid NOT NULL REFERENCES public.tenants(id),
  block_id uuid NOT NULL DEFAULT gen_random_uuid(),
  block_scope text NOT NULL CHECK (block_scope IN ('job', 'resource')),
  job_id uuid NOT NULL,
  build_id uuid NOT NULL,
  lease_id uuid,
  binding_id uuid NOT NULL,
  resource_key text NOT NULL CHECK (resource_key ~ '^[a-z0-9][a-z0-9_.:-]{0,127}$'),
  unit_name text CHECK (unit_name IS NULL OR (length(btrim(unit_name)) BETWEEN 1 AND 256 AND unit_name !~ '[\r\n\x00]')),
  reason text NOT NULL CHECK (reason IN ('management_observation_lost', 'cleanup_unknown', 'termination_unconfirmed', 'cgroup_not_empty', 'startup_fence_unreconciled')),
  state text NOT NULL DEFAULT 'blocked' CHECK (state IN ('blocked', 'cleared')),
  blocked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  blocked_by_login name NOT NULL,
  blocked_by_oid oid NOT NULL,
  cleared_at timestamptz,
  cleared_by_role text,
  clear_evidence_hash text CHECK (clear_evidence_hash IS NULL OR clear_evidence_hash ~ '^[0-9a-f]{64}$'),
  PRIMARY KEY (tenant_id, block_id),
  FOREIGN KEY (tenant_id, job_id) REFERENCES vector_index.jobs(tenant_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, job_id, build_id) REFERENCES vector_index.builds(tenant_id, job_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, lease_id) REFERENCES vector_index.leases(tenant_id, lease_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, binding_id) REFERENCES vector_index.worker_bindings(tenant_id, binding_id) ON DELETE RESTRICT,
  CHECK (
    (state = 'blocked' AND cleared_at IS NULL AND cleared_by_role IS NULL AND clear_evidence_hash IS NULL)
    OR (state = 'cleared' AND cleared_at IS NOT NULL AND cleared_at >= blocked_at AND cleared_by_role IS NOT NULL AND clear_evidence_hash IS NOT NULL)
  )
);
CREATE UNIQUE INDEX uq_active_exec_block_target
  ON vector_index.execution_blocks (tenant_id, job_id, build_id, block_scope, resource_key)
  WHERE state = 'blocked';
REVOKE ALL ON vector_index.execution_blocks FROM PUBLIC;

CREATE FUNCTION vector_index.protect_execution_block() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'blocked' OR NEW.cleared_at IS NOT NULL OR NEW.cleared_by_role IS NOT NULL OR NEW.clear_evidence_hash IS NOT NULL THEN
      RAISE EXCEPTION '持久封鎖必須以 blocked 建立';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (NEW.tenant_id, NEW.block_id, NEW.block_scope, NEW.job_id, NEW.build_id, NEW.lease_id,
         NEW.binding_id, NEW.resource_key, NEW.unit_name, NEW.reason, NEW.blocked_at,
         NEW.blocked_by_login, NEW.blocked_by_oid) IS DISTINCT FROM
        (OLD.tenant_id, OLD.block_id, OLD.block_scope, OLD.job_id, OLD.build_id, OLD.lease_id,
         OLD.binding_id, OLD.resource_key, OLD.unit_name, OLD.reason, OLD.blocked_at,
         OLD.blocked_by_login, OLD.blocked_by_oid)
     OR OLD.state <> 'blocked' OR NEW.state <> 'cleared' THEN
    RAISE EXCEPTION '持久封鎖不可刪除或篡改歷史';
  END IF;
  IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR current_setting('session_replication_role') <> 'origin' THEN
    RAISE EXCEPTION '僅限特權管理面於 origin 模式解除持久封鎖' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_execution_block() FROM PUBLIC;
CREATE TRIGGER protect_execution_block_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.execution_blocks
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_execution_block();
CREATE TRIGGER protect_execution_block_truncate BEFORE TRUNCATE ON vector_index.execution_blocks
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_execution_block();
ALTER TABLE vector_index.execution_blocks ENABLE ALWAYS TRIGGER protect_execution_block_row;
ALTER TABLE vector_index.execution_blocks ENABLE ALWAYS TRIGGER protect_execution_block_truncate;

-- 5. 短期階段與批次許可表（不可續期、不可重用）
CREATE TABLE vector_index.stage_permits (
  tenant_id uuid NOT NULL,
  permit_id uuid NOT NULL DEFAULT gen_random_uuid(),
  job_id uuid NOT NULL,
  grant_id uuid NOT NULL,
  source_parse_job_id uuid NOT NULL,
  build_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  binding_id uuid NOT NULL,
  lease_token uuid NOT NULL,
  source_generation uuid NOT NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  model_spec_hash text NOT NULL CHECK (model_spec_hash ~ '^[0-9a-f]{64}$'),
  user_epoch bigint NOT NULL,
  tenant_epoch bigint NOT NULL,
  membership_epoch bigint NOT NULL,
  document_epoch bigint NOT NULL,
  acl_epoch bigint NOT NULL,
  stage text NOT NULL CHECK (stage IN ('embed', 'qdrant_write')),
  batch_start integer NOT NULL CHECK (batch_start BETWEEN 0 AND 999),
  batch_end integer NOT NULL CHECK (batch_end BETWEEN batch_start AND 999),
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'consumed', 'completed', 'revoked', 'expired')),
  issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at timestamptz NOT NULL,
  lease_expires_at timestamptz NOT NULL,
  ended_at timestamptz,
  PRIMARY KEY (tenant_id, permit_id),
  FOREIGN KEY (tenant_id, job_id, grant_id) REFERENCES vector_index.jobs(tenant_id, id, grant_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, job_id, build_id) REFERENCES vector_index.builds(tenant_id, job_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, lease_id) REFERENCES vector_index.leases(tenant_id, lease_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, binding_id) REFERENCES vector_index.worker_bindings(tenant_id, binding_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, grant_id, version_id, model_spec_hash, user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch)
    REFERENCES vector_index.grants(tenant_id, id, version_id, model_spec_hash, user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch) ON DELETE RESTRICT,
  FOREIGN KEY (source_parse_job_id, tenant_id, document_id, version_id, source_generation)
    REFERENCES index_auth_grant.accepted(job_id, tenant_id, document_id, version_id, generation) ON DELETE RESTRICT,
  CHECK (expires_at > issued_at AND expires_at <= lease_expires_at),
  CHECK ((state = 'active' AND ended_at IS NULL) OR (state <> 'active' AND ended_at IS NOT NULL AND ended_at >= issued_at))
);
CREATE UNIQUE INDEX uq_active_vector_stage_permit
  ON vector_index.stage_permits (tenant_id, job_id, lease_token)
  WHERE state = 'active';
REVOKE ALL ON vector_index.stage_permits FROM PUBLIC;

CREATE FUNCTION vector_index.protect_stage_permit() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'active' OR NEW.ended_at IS NOT NULL THEN
      RAISE EXCEPTION '階段許可必須以 active 建立';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (NEW.tenant_id, NEW.permit_id, NEW.job_id, NEW.grant_id, NEW.source_parse_job_id,
         NEW.build_id, NEW.lease_id, NEW.binding_id, NEW.lease_token, NEW.source_generation,
         NEW.document_id, NEW.version_id, NEW.model_spec_hash, NEW.user_epoch, NEW.tenant_epoch,
         NEW.membership_epoch, NEW.document_epoch, NEW.acl_epoch, NEW.stage,
         NEW.batch_start, NEW.batch_end, NEW.issued_at, NEW.expires_at, NEW.lease_expires_at) IS DISTINCT FROM
        (OLD.tenant_id, OLD.permit_id, OLD.job_id, OLD.grant_id, OLD.source_parse_job_id,
         OLD.build_id, OLD.lease_id, OLD.binding_id, OLD.lease_token, OLD.source_generation,
         OLD.document_id, OLD.version_id, OLD.model_spec_hash, OLD.user_epoch, OLD.tenant_epoch,
         OLD.membership_epoch, OLD.document_epoch, OLD.acl_epoch, OLD.stage,
         OLD.batch_start, OLD.batch_end, OLD.issued_at, OLD.expires_at, OLD.lease_expires_at)
     OR OLD.state <> 'active' OR NEW.state = 'active' THEN
    RAISE EXCEPTION '階段許可僅允許單向結束且禁止延長期限';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_stage_permit() FROM PUBLIC;
CREATE TRIGGER protect_stage_permit_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.stage_permits
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_stage_permit();
CREATE TRIGGER protect_stage_permit_truncate BEFORE TRUNCATE ON vector_index.stage_permits
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_stage_permit();
ALTER TABLE vector_index.stage_permits ENABLE ALWAYS TRIGGER protect_stage_permit_row;
ALTER TABLE vector_index.stage_permits ENABLE ALWAYS TRIGGER protect_stage_permit_truncate;

-- 6. 不可變凍結清單摘要表（不含 Chunk 原文）
CREATE TABLE vector_index.manifests (
  tenant_id uuid NOT NULL,
  manifest_id uuid NOT NULL DEFAULT gen_random_uuid(),
  job_id uuid NOT NULL,
  grant_id uuid NOT NULL,
  build_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  lease_token uuid NOT NULL,
  binding_id uuid NOT NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  source_generation uuid NOT NULL,
  model_spec_hash text NOT NULL CHECK (model_spec_hash ~ '^[0-9a-f]{64}$'),
  source_completion_hash text NOT NULL CHECK (source_completion_hash ~ '^[0-9a-f]{64}$'),
  manifest_hash text NOT NULL CHECK (manifest_hash ~ '^[0-9a-f]{64}$'),
  expected_point_count integer NOT NULL CHECK (expected_point_count BETWEEN 1 AND 1000),
  frozen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, build_id),
  UNIQUE (tenant_id, manifest_id),
  UNIQUE (tenant_id, build_id, manifest_hash, expected_point_count),
  FOREIGN KEY (tenant_id, job_id, grant_id) REFERENCES vector_index.jobs(tenant_id, id, grant_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, job_id, build_id) REFERENCES vector_index.builds(tenant_id, job_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, lease_id) REFERENCES vector_index.leases(tenant_id, lease_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, binding_id) REFERENCES vector_index.worker_bindings(tenant_id, binding_id) ON DELETE RESTRICT
);
REVOKE ALL ON vector_index.manifests FROM PUBLIC;

CREATE FUNCTION vector_index.protect_manifest() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  RAISE EXCEPTION '向量清單不可變更或刪除';
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_manifest() FROM PUBLIC;
CREATE TRIGGER protect_manifest_row BEFORE UPDATE OR DELETE ON vector_index.manifests
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_manifest();
CREATE TRIGGER protect_manifest_truncate BEFORE TRUNCATE ON vector_index.manifests
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_manifest();
ALTER TABLE vector_index.manifests ENABLE ALWAYS TRIGGER protect_manifest_row;
ALTER TABLE vector_index.manifests ENABLE ALWAYS TRIGGER protect_manifest_truncate;

-- 7. 可對帳 Qdrant 寫入操作表
CREATE TABLE vector_index.operations (
  tenant_id uuid NOT NULL,
  operation_id uuid NOT NULL DEFAULT gen_random_uuid(),
  job_id uuid NOT NULL,
  grant_id uuid NOT NULL,
  build_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  permit_id uuid NOT NULL,
  binding_id uuid NOT NULL,
  manifest_hash text NOT NULL CHECK (manifest_hash ~ '^[0-9a-f]{64}$'),
  expected_point_count integer NOT NULL CHECK (expected_point_count BETWEEN 1 AND 1000),
  operation_key uuid NOT NULL,
  operation_kind text NOT NULL DEFAULT 'qdrant_upsert' CHECK (operation_kind IN ('qdrant_upsert')),
  collection_name text NOT NULL CHECK (collection_name ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'),
  batch_start integer NOT NULL CHECK (batch_start BETWEEN 0 AND 999),
  batch_end integer NOT NULL CHECK (batch_end BETWEEN batch_start AND 999),
  state text NOT NULL DEFAULT 'prepared' CHECK (state IN ('prepared', 'submitted', 'unknown', 'reconciled', 'mismatch')),
  readback_outcome text CHECK (readback_outcome IS NULL OR readback_outcome IN ('unverified', 'missing_points', 'read_failed', 'matched', 'point_mismatch', 'collection_mismatch', 'extra_points')),
  verified_point_count integer CHECK (verified_point_count IS NULL OR verified_point_count BETWEEN 0 AND 1000),
  verification_hash text CHECK (verification_hash IS NULL OR verification_hash ~ '^[0-9a-f]{64}$'),
  supersedes_operation_id uuid,
  prepared_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  submitted_at timestamptz,
  reconciled_at timestamptz,
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, operation_id),
  UNIQUE (tenant_id, build_id, operation_id),
  UNIQUE (tenant_id, operation_key),
  UNIQUE (tenant_id, build_id, supersedes_operation_id),
  FOREIGN KEY (tenant_id, job_id, grant_id) REFERENCES vector_index.jobs(tenant_id, id, grant_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, job_id, build_id) REFERENCES vector_index.builds(tenant_id, job_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, build_id, manifest_hash, expected_point_count)
    REFERENCES vector_index.manifests(tenant_id, build_id, manifest_hash, expected_point_count) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, permit_id) REFERENCES vector_index.stage_permits(tenant_id, permit_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, lease_id) REFERENCES vector_index.leases(tenant_id, lease_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, binding_id) REFERENCES vector_index.worker_bindings(tenant_id, binding_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, build_id, supersedes_operation_id)
    REFERENCES vector_index.operations(tenant_id, build_id, operation_id) ON DELETE RESTRICT,
  CHECK (batch_end < expected_point_count AND updated_at >= prepared_at),
  CHECK (
    (state = 'prepared' AND submitted_at IS NULL AND reconciled_at IS NULL AND readback_outcome IS NULL AND verified_point_count IS NULL AND verification_hash IS NULL)
    OR (state = 'submitted' AND submitted_at IS NOT NULL AND submitted_at >= prepared_at AND reconciled_at IS NULL AND readback_outcome IS NULL AND verified_point_count IS NULL AND verification_hash IS NULL)
    OR (state = 'unknown' AND reconciled_at IS NULL AND readback_outcome IN ('unverified', 'read_failed', 'missing_points')
        AND ((readback_outcome = 'missing_points' AND verified_point_count IS NOT NULL AND verified_point_count < (batch_end - batch_start + 1))
             OR (readback_outcome IN ('unverified', 'read_failed') AND verified_point_count IS NULL))
        AND verification_hash IS NULL)
    OR (state = 'reconciled' AND reconciled_at IS NOT NULL AND reconciled_at >= prepared_at AND readback_outcome = 'matched'
        AND verified_point_count = (batch_end - batch_start + 1) AND verification_hash IS NOT NULL)
    OR (state = 'mismatch' AND reconciled_at IS NOT NULL AND reconciled_at >= prepared_at
        AND readback_outcome IN ('point_mismatch', 'collection_mismatch', 'extra_points'))
  )
);
CREATE UNIQUE INDEX uq_active_qdrant_op
  ON vector_index.operations (tenant_id, build_id, batch_start, batch_end)
  WHERE state IN ('prepared', 'submitted') OR (state = 'unknown' AND readback_outcome IS DISTINCT FROM 'missing_points');
CREATE UNIQUE INDEX uq_reconciled_qdrant_op
  ON vector_index.operations (tenant_id, build_id, batch_start, batch_end)
  WHERE state = 'reconciled';
REVOKE ALL ON vector_index.operations FROM PUBLIC;

CREATE FUNCTION vector_index.protect_operation() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'prepared' THEN
      RAISE EXCEPTION 'Qdrant 操作必須以 prepared 建立';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (NEW.tenant_id, NEW.operation_id, NEW.job_id, NEW.grant_id, NEW.build_id, NEW.lease_id,
         NEW.permit_id, NEW.binding_id, NEW.manifest_hash, NEW.expected_point_count,
         NEW.operation_key, NEW.operation_kind, NEW.collection_name, NEW.batch_start,
         NEW.batch_end, NEW.supersedes_operation_id, NEW.prepared_at) IS DISTINCT FROM
        (OLD.tenant_id, OLD.operation_id, OLD.job_id, OLD.grant_id, OLD.build_id, OLD.lease_id,
         OLD.permit_id, OLD.binding_id, OLD.manifest_hash, OLD.expected_point_count,
         OLD.operation_key, OLD.operation_kind, OLD.collection_name, OLD.batch_start,
         OLD.batch_end, OLD.supersedes_operation_id, OLD.prepared_at)
     OR OLD.state IN ('reconciled', 'mismatch')
     OR NEW.updated_at < OLD.updated_at THEN
    RAISE EXCEPTION 'Qdrant 操作狀態不可逆轉或篡改識別欄位';
  END IF;
  IF (OLD.state = 'prepared' AND NEW.state IN ('submitted', 'unknown', 'reconciled', 'mismatch'))
     OR (OLD.state = 'submitted' AND NEW.state IN ('unknown', 'reconciled', 'mismatch'))
     OR (OLD.state = 'unknown' AND NEW.state IN ('unknown', 'reconciled', 'mismatch')) THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'Qdrant 操作狀態轉移不合法: % -> %', OLD.state, NEW.state;
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_operation() FROM PUBLIC;
CREATE TRIGGER protect_operation_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.operations
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_operation();
CREATE TRIGGER protect_operation_truncate BEFORE TRUNCATE ON vector_index.operations
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_operation();
ALTER TABLE vector_index.operations ENABLE ALWAYS TRIGGER protect_operation_row;
ALTER TABLE vector_index.operations ENABLE ALWAYS TRIGGER protect_operation_truncate;

-- 8. 內部候選建置指標（完全獨立於 public.documents.current_version 與發布狀態）
CREATE TABLE vector_index.candidate_heads (
  tenant_id uuid NOT NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  model_spec_hash text NOT NULL CHECK (model_spec_hash ~ '^[0-9a-f]{64}$'),
  grant_id uuid NOT NULL,
  job_id uuid NOT NULL,
  build_id uuid NOT NULL,
  source_generation uuid NOT NULL,
  source_completion_hash text NOT NULL CHECK (source_completion_hash ~ '^[0-9a-f]{64}$'),
  manifest_hash text NOT NULL CHECK (manifest_hash ~ '^[0-9a-f]{64}$'),
  expected_point_count integer NOT NULL CHECK (expected_point_count BETWEEN 1 AND 1000),
  grant_accepted_at timestamptz NOT NULL,
  head_version bigint NOT NULL DEFAULT 1 CHECK (head_version >= 1),
  verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, version_id, model_spec_hash),
  UNIQUE (tenant_id, document_id, version_id, model_spec_hash),
  FOREIGN KEY (tenant_id, document_id, version_id)
    REFERENCES public.document_versions(tenant_id, document_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, grant_id, version_id, model_spec_hash, source_completion_hash, grant_accepted_at)
    REFERENCES vector_index.grants(tenant_id, id, version_id, model_spec_hash, source_completion_hash, accepted_at) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, job_id, grant_id) REFERENCES vector_index.jobs(tenant_id, id, grant_id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, job_id, build_id) REFERENCES vector_index.builds(tenant_id, job_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (tenant_id, build_id, manifest_hash, expected_point_count)
    REFERENCES vector_index.manifests(tenant_id, build_id, manifest_hash, expected_point_count) ON DELETE RESTRICT
);
REVOKE ALL ON vector_index.candidate_heads FROM PUBLIC;

CREATE FUNCTION vector_index.protect_candidate_head() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$ BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.head_version <> 1 THEN
      RAISE EXCEPTION '候選 Head 初次建立版本必須為 1';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (NEW.tenant_id, NEW.document_id, NEW.version_id, NEW.model_spec_hash) IS DISTINCT FROM
        (OLD.tenant_id, OLD.document_id, OLD.version_id, OLD.model_spec_hash)
     OR NEW.head_version <> OLD.head_version + 1
     OR NEW.build_id IS NOT DISTINCT FROM OLD.build_id
     OR (NEW.grant_accepted_at, NEW.grant_id) <= (OLD.grant_accepted_at, OLD.grant_id)
     OR NEW.updated_at < OLD.updated_at THEN
    RAISE EXCEPTION '候選 Head 僅允許較新授權世代單調推進';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION vector_index.protect_candidate_head() FROM PUBLIC;
CREATE TRIGGER protect_candidate_head_row BEFORE INSERT OR UPDATE OR DELETE ON vector_index.candidate_heads
  FOR EACH ROW EXECUTE FUNCTION vector_index.protect_candidate_head();
CREATE TRIGGER protect_candidate_head_truncate BEFORE TRUNCATE ON vector_index.candidate_heads
  FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_candidate_head();
ALTER TABLE vector_index.candidate_heads ENABLE ALWAYS TRIGGER protect_candidate_head_row;
ALTER TABLE vector_index.candidate_heads ENABLE ALWAYS TRIGGER protect_candidate_head_truncate;

-- 9. 最小權限矩陣更新（嚴禁修改 documents.current_version / document_versions.indexing_status / execution_blocks）
GRANT SELECT (tenant_id, document_id, document_version_id, generation, chunk_index, page_start, page_end, content_hash, content)
  ON public.document_chunks TO agent_vector_owner;
GRANT SELECT, INSERT ON vector_index.execution_blocks, vector_index.manifests TO agent_vector_owner;
GRANT SELECT, INSERT, UPDATE (state, ended_at) ON vector_index.stage_permits TO agent_vector_owner;
GRANT SELECT, INSERT, UPDATE (state, readback_outcome, verified_point_count, verification_hash, submitted_at, reconciled_at, updated_at)
  ON vector_index.operations TO agent_vector_owner;
GRANT SELECT, INSERT, UPDATE (grant_id, job_id, build_id, source_generation, source_completion_hash, manifest_hash, expected_point_count, grant_accepted_at, head_version, verified_at, updated_at)
  ON vector_index.candidate_heads TO agent_vector_owner;

REVOKE UPDATE ON vector_index.builds, vector_index.jobs FROM agent_vector_owner;
GRANT UPDATE (state, frozen_at, verified_at, abandoned_at, abandon_reason, manifest_hash)
  ON vector_index.builds TO agent_vector_owner;
GRANT UPDATE (id, status, attempt_count, current_lease_id, current_build_id, completed_at, completed_build_id, next_attempt_at, error_code, revoked_at, revoke_reason, updated_at)
  ON vector_index.jobs TO agent_vector_owner;

-- 10. 同步更新 0018/0019 既有函式（納入 5 張新表閉包、步驟 15 持久封鎖與步驟 18a 殘留許可清理）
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
        OR has_table_privilege(r.oid,'vector_index.execution_blocks','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.stage_permits','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.manifests','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.operations','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_table_privilege(r.oid,'vector_index.candidate_heads','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_any_column_privilege(r.oid,'vector_index.grants','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.jobs','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.admission','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.worker_login_identities','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.worker_bindings','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.builds','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.leases','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.execution_blocks','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.stage_permits','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.manifests','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.operations','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.candidate_heads','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'public.document_chunks','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'public.document_storage_keys','SELECT,INSERT,UPDATE,REFERENCES')))
    OR has_any_column_privilege(session_user,'public.document_chunks','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'public.document_storage_keys','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_schema_privilege(session_user,'vector_index','CREATE')
    OR EXISTS (
      SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'vector_index'
        AND c.relname IN ('grants','jobs','admission','worker_login_identities','worker_bindings',
                          'builds','leases','execution_blocks','stage_permits','manifests','operations','candidate_heads')
        AND (has_table_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
          OR has_any_column_privilege(session_user, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES'))) THEN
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
           'execution_blocks', 'stage_permits', 'manifests', 'operations', 'candidate_heads')))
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

-- 內部 helper：於步驟 15 鎖定並檢查是否存在跨 build/租約/binding/重啟之活躍 execution_blocks
CREATE FUNCTION vector_index.is_execution_blocked(t uuid, j uuid)
RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  hit boolean := false;
BEGIN
  PERFORM pg_advisory_xact_lock_shared(hashtextextended('vector-exec-block:' || t::text, 0));
  PERFORM 1 FROM vector_index.execution_blocks eb
    WHERE eb.tenant_id = t AND eb.state = 'blocked'
      AND (eb.block_scope = 'resource' OR (eb.block_scope = 'job' AND eb.job_id = j));
  hit := FOUND;
  RETURN hit;
END $$;

CREATE OR REPLACE FUNCTION vector_index.candidates() RETURNS TABLE (job_id uuid)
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
        AND NOT EXISTS (
          SELECT 1 FROM vector_index.execution_blocks eb
            WHERE eb.tenant_id = sc.tenant_id AND eb.state = 'blocked'
              AND (eb.block_scope = 'resource' OR (eb.block_scope = 'job' AND eb.job_id = jv.id))
        )
        AND (
          jv.status = 'pending'
          OR (jv.status = 'retry_wait' AND jv.next_attempt_at <= now_ts)
          OR (jv.status = 'processing' AND l.lease_id IS NOT NULL AND l.expires_at <= now_ts)
        )
      ORDER BY COALESCE(jv.next_attempt_at, jv.created_at), jv.created_at, jv.id
      LIMIT 100;
END $$;

CREATE OR REPLACE FUNCTION vector_index.claim(j uuid, claim_nonce uuid, lease_ttl_seconds integer DEFAULT 120)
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

CREATE OR REPLACE FUNCTION vector_index.retry_job(j uuid, tok uuid, bld uuid, gen uuid, reason text)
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

  UPDATE vector_index.stage_permits sp SET state = 'revoked', ended_at = now_ts
    WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.state = 'active';

  IF NOT src_ok THEN
    UPDATE vector_index.leases l SET state = 'revoked', ended_at = now_ts, end_reason = 'authorization_revoked'
      WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
    UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'authorization_revoked'
      WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
    UPDATE vector_index.jobs jv SET status = 'revoked', current_lease_id = NULL, current_build_id = NULL,
      next_attempt_at = NULL, error_code = NULL, revoked_at = now_ts, revoke_reason = 'authorization_revoked', updated_at = now_ts
      WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
    RETURN QUERY SELECT 'revoked'::text, work.attempt_count, NULL::timestamptz, 'authorization_revoked'::text;
    RETURN;
  END IF;

  IF reason = 'permanent_error' OR work.attempt_count >= 3 THEN
    final_err := CASE WHEN reason = 'permanent_error' THEN 'permanent_error' ELSE 'retry_exhausted' END;
    UPDATE vector_index.leases l SET state = 'failed', ended_at = now_ts, end_reason = final_err
      WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
    UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = final_err
      WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
    UPDATE vector_index.jobs jv SET status = 'failed', current_lease_id = NULL, current_build_id = NULL,
      next_attempt_at = NULL, error_code = final_err, updated_at = now_ts
      WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
    RETURN QUERY SELECT 'failed'::text, work.attempt_count, NULL::timestamptz, final_err;
    RETURN;
  END IF;

  backoff_at := now_ts + make_interval(secs => (5 * power(2, work.attempt_count - 1))::integer);
  UPDATE vector_index.leases l SET state = 'released_retry', ended_at = now_ts, end_reason = 'retry_scheduled'
    WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
  UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'retry_scheduled'
    WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
  UPDATE vector_index.jobs jv SET status = 'retry_wait', current_lease_id = NULL, current_build_id = NULL,
    next_attempt_at = backoff_at, error_code = 'transient_error', updated_at = now_ts
    WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
  RETURN QUERY SELECT 'retry_wait'::text, work.attempt_count, backoff_at, 'retry_scheduled'::text;
END $$;

CREATE OR REPLACE FUNCTION vector_index.cancel_lease(j uuid, tok uuid, bld uuid, gen uuid, binding uuid, reason text)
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
  UPDATE vector_index.stage_permits sp SET state = 'revoked', ended_at = now_ts
    WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.state = 'active';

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

-- 11. 0020 新增公開 Worker RPC 函式（SECURITY DEFINER、owner=agent_vector_owner、僅授 agent_vector_worker EXECUTE）
-- 核發短期不可續期之階段與批次許可（stage IN ('embed', 'qdrant_write')；ttl_seconds IN 1..60 且不晚於租約到期）
CREATE FUNCTION vector_index.issue_stage_permit(
  j uuid, tok uuid, bld uuid, gen uuid, p_stage text,
  p_batch_start integer, p_batch_end integer, ttl_seconds integer DEFAULT 30
)
RETURNS TABLE (
  permit_id uuid, stage text, batch_start integer, batch_end integer,
  total_chunk_count integer, model_spec_hash text, version_id uuid,
  document_id uuid, issued_at timestamptz, expires_at timestamptz
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  active_permit vector_index.stage_permits;
  m vector_index.manifests;
  now_ts timestamptz;
  total_chunks integer := 0;
  eff_end integer;
  p_exp timestamptz;
  new_pid uuid;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR p_stage IS NULL
     OR p_stage NOT IN ('embed', 'qdrant_write')
     OR p_batch_start IS NULL OR p_batch_end IS NULL OR p_batch_start < 0 OR p_batch_end < p_batch_start OR p_batch_end > 999
     OR ttl_seconds IS NULL OR ttl_seconds NOT BETWEEN 1 AND 60 THEN
    RAISE EXCEPTION '階段許可參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION '階段許可來源授權無效' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION '階段許可工作狀態無效' USING ERRCODE = '42501';
  END IF;
  IF vector_index.is_execution_blocked(sc.tenant_id, j) THEN
    RAISE EXCEPTION '執行資源已被持久封鎖' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  SELECT * INTO active_permit FROM vector_index.stage_permits sp
    WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.lease_token = tok AND sp.state = 'active'
    ORDER BY sp.permit_id FOR UPDATE;

  IF p_stage = 'qdrant_write' THEN
    SELECT * INTO m FROM vector_index.manifests mf WHERE (mf.tenant_id, mf.build_id) = (sc.tenant_id, curr_build.id);
    PERFORM 1 FROM vector_index.operations op WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id ORDER BY op.operation_id FOR SHARE;
  END IF;

  now_ts := clock_timestamp();
  IF curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts THEN
    RAISE EXCEPTION '階段許可租約無效或已過期' USING ERRCODE = '42501';
  END IF;

  p_exp := LEAST(now_ts + make_interval(secs => ttl_seconds), curr_lease.expires_at);
  IF p_exp <= now_ts THEN
    RAISE EXCEPTION '租約剩餘期限不足' USING ERRCODE = '42501';
  END IF;

  IF active_permit.permit_id IS NOT NULL THEN
    IF active_permit.expires_at <= now_ts THEN
      UPDATE vector_index.stage_permits sp SET state = 'expired', ended_at = now_ts
        WHERE (sp.tenant_id, sp.permit_id) = (sc.tenant_id, active_permit.permit_id);
    ELSIF p_stage = 'qdrant_write' AND active_permit.stage = 'qdrant_write' THEN
      IF EXISTS (
        SELECT 1 FROM vector_index.operations op
          WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
            AND op.permit_id = active_permit.permit_id AND op.state IN ('prepared', 'submitted', 'unknown', 'mismatch')
      ) OR NOT EXISTS (
        SELECT 1 FROM vector_index.operations op
          WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
            AND op.permit_id = active_permit.permit_id AND op.state = 'reconciled'
      ) THEN
        RAISE EXCEPTION '尚有未完成對帳之活躍 Qdrant 許可' USING ERRCODE = '42501';
      END IF;
      UPDATE vector_index.stage_permits sp SET state = 'completed', ended_at = now_ts
        WHERE (sp.tenant_id, sp.permit_id) = (sc.tenant_id, active_permit.permit_id);
    ELSE
      RAISE EXCEPTION '同一租約同時僅允許一張活躍階段許可' USING ERRCODE = '42501';
    END IF;
  END IF;

  IF p_stage = 'embed' THEN
    IF curr_build.state <> 'collecting' THEN
      RAISE EXCEPTION 'Build 非處於 collecting 狀態' USING ERRCODE = '42501';
    END IF;
    SELECT count(*)::integer INTO total_chunks FROM public.document_chunks dc
      WHERE (dc.tenant_id, dc.document_id, dc.document_version_id, dc.generation)
        = (sc.tenant_id, src.document_id, src.version_id, src.generation);
    IF total_chunks <= 0 OR p_batch_start >= total_chunks THEN
      RAISE EXCEPTION '區塊批次範圍超出文件總數' USING ERRCODE = '22023';
    END IF;
    eff_end := LEAST(p_batch_end, total_chunks - 1);
    IF EXISTS (
      SELECT 1 FROM vector_index.stage_permits sp
        WHERE sp.tenant_id = sc.tenant_id AND sp.build_id = curr_build.id AND sp.stage = 'embed'
          AND sp.state = 'consumed' AND sp.batch_start <= eff_end AND sp.batch_end >= p_batch_start
    ) THEN
      RAISE EXCEPTION '同一 build 禁止重複領取相同或重疊區塊批次' USING ERRCODE = '42501';
    END IF;
  ELSE
    IF curr_build.state <> 'frozen' OR m.manifest_id IS NULL THEN
      RAISE EXCEPTION 'Build 尚未凍結清單，禁止申請寫入許可' USING ERRCODE = '42501';
    END IF;
    IF EXISTS (
      SELECT 1 FROM vector_index.operations op
        WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id AND op.state = 'mismatch'
    ) THEN
      RAISE EXCEPTION 'Build 已存在 Qdrant mismatch 封鎖' USING ERRCODE = '42501';
    END IF;
    total_chunks := m.expected_point_count;
    IF p_batch_end >= total_chunks THEN
      RAISE EXCEPTION 'Qdrant 寫入批次超出清單筆數' USING ERRCODE = '22023';
    END IF;
    eff_end := p_batch_end;
  END IF;

  INSERT INTO vector_index.stage_permits (
    tenant_id, job_id, grant_id, source_parse_job_id, build_id, lease_id, binding_id,
    lease_token, source_generation, document_id, version_id, model_spec_hash,
    user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch,
    stage, batch_start, batch_end, issued_at, expires_at, lease_expires_at
  ) VALUES (
    sc.tenant_id, work.id, work.grant_id, src.source_parse_job_id, curr_build.id, curr_lease.lease_id, sc.binding_id,
    tok, gen, src.document_id, src.version_id, src.model_spec_hash,
    src.user_epoch, src.tenant_epoch, src.membership_epoch, src.document_epoch, src.acl_epoch,
    p_stage, p_batch_start, eff_end, now_ts, p_exp, curr_lease.expires_at
  ) RETURNING vector_index.stage_permits.permit_id INTO new_pid;

  RETURN QUERY SELECT new_pid, p_stage, p_batch_start, eff_end, total_chunks,
    src.model_spec_hash, src.version_id, src.document_id, now_ts, p_exp;
END $$;

-- 一次性受控 Chunk 批次讀取：僅於有效未過期 embed permit、來源授權無撤權、無持久封鎖時放行並立即標記許可為 consumed
CREATE FUNCTION vector_index.read_chunk_batch(j uuid, tok uuid, bld uuid, gen uuid, permit_id uuid)
RETURNS TABLE (chunk_index integer, page_start integer, page_end integer, content_hash text, content text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  p vector_index.stage_permits;
  now_ts timestamptz;
  row_cnt integer;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR permit_id IS NULL THEN
    RAISE EXCEPTION '讀取區塊參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION '讀取區塊來源授權已撤銷或無效' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION '讀取區塊工作狀態無效' USING ERRCODE = '42501';
  END IF;
  IF vector_index.is_execution_blocked(sc.tenant_id, j) THEN
    RAISE EXCEPTION '執行資源已被持久封鎖' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  SELECT * INTO p FROM vector_index.stage_permits sp
    WHERE (sp.tenant_id, sp.permit_id) = (sc.tenant_id, read_chunk_batch.permit_id) FOR UPDATE;

  now_ts := clock_timestamp();
  IF curr_build.state <> 'collecting'
     OR curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts
     OR p.permit_id IS NULL OR p.state <> 'active' OR p.stage <> 'embed' OR p.expires_at <= now_ts
     OR (p.job_id, p.build_id, p.lease_id, p.lease_token, p.source_generation, p.binding_id,
         p.document_id, p.version_id, p.model_spec_hash,
         p.user_epoch, p.tenant_epoch, p.membership_epoch, p.document_epoch, p.acl_epoch) IS DISTINCT FROM
        (work.id, curr_build.id, curr_lease.lease_id, tok, gen, sc.binding_id,
         src.document_id, src.version_id, src.model_spec_hash,
         src.user_epoch, src.tenant_epoch, src.membership_epoch, src.document_epoch, src.acl_epoch) THEN
    RAISE EXCEPTION '讀取區塊許可或租約無效或已過期' USING ERRCODE = '42501';
  END IF;

  UPDATE vector_index.stage_permits sp SET state = 'consumed', ended_at = now_ts
    WHERE (sp.tenant_id, sp.permit_id) = (sc.tenant_id, p.permit_id);

  SELECT count(*)::integer INTO row_cnt FROM public.document_chunks dc
    WHERE (dc.tenant_id, dc.document_id, dc.document_version_id, dc.generation)
      = (sc.tenant_id, src.document_id, src.version_id, src.generation)
      AND dc.chunk_index BETWEEN p.batch_start AND p.batch_end;
  IF row_cnt <> (p.batch_end - p.batch_start + 1) THEN
    RAISE EXCEPTION '文件區塊筆數不完整' USING ERRCODE = '55000';
  END IF;

  RETURN QUERY
    SELECT dc.chunk_index, dc.page_start, dc.page_end, dc.content_hash, dc.content
      FROM public.document_chunks dc
      WHERE (dc.tenant_id, dc.document_id, dc.document_version_id, dc.generation)
        = (sc.tenant_id, src.document_id, src.version_id, src.generation)
        AND dc.chunk_index BETWEEN p.batch_start AND p.batch_end
      ORDER BY dc.chunk_index;
END $$;

-- 凍結不可變向量清單摘要（collecting -> frozen；要求全數區塊已被 embed 許可覆蓋）
CREATE FUNCTION vector_index.record_manifest(
  j uuid, tok uuid, bld uuid, gen uuid, p_manifest_hash text, p_expected_point_count integer
)
RETURNS TABLE (
  manifest_id uuid, build_id uuid, build_state text, manifest_hash text,
  expected_point_count integer, frozen_at timestamptz, outcome text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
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
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR p_manifest_hash IS NULL
     OR p_manifest_hash !~ '^[0-9a-f]{64}$' OR p_expected_point_count IS NULL
     OR p_expected_point_count NOT BETWEEN 1 AND 1000 THEN
    RAISE EXCEPTION '清單凍結參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION '清單凍結來源授權無效' USING ERRCODE = '42501';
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

  IF curr_build.state = 'frozen' AND existing_m.manifest_id IS NOT NULL THEN
    IF (existing_m.manifest_hash, existing_m.expected_point_count)
       IS NOT DISTINCT FROM (p_manifest_hash, p_expected_point_count) THEN
      RETURN QUERY SELECT existing_m.manifest_id, curr_build.id, curr_build.state,
        existing_m.manifest_hash, existing_m.expected_point_count, existing_m.frozen_at, 'replayed'::text;
      RETURN;
    END IF;
    RAISE EXCEPTION '同一 build 不可凍結不同清單內容' USING ERRCODE = '22023';
  END IF;

  IF curr_build.state <> 'collecting' THEN
    RAISE EXCEPTION 'Build 狀態不可凍結清單' USING ERRCODE = '42501';
  END IF;
  IF EXISTS (
    SELECT 1 FROM vector_index.stage_permits sp
      WHERE sp.tenant_id = sc.tenant_id AND sp.build_id = curr_build.id
        AND sp.state = 'active' AND sp.expires_at > now_ts
  ) THEN
    RAISE EXCEPTION '仍有未結束的活躍許可，禁止凍結清單' USING ERRCODE = '42501';
  END IF;

  SELECT count(*)::integer, min(dc.chunk_index), max(dc.chunk_index)
    INTO actual_cnt, min_idx, max_idx
    FROM public.document_chunks dc
    WHERE (dc.tenant_id, dc.document_id, dc.document_version_id, dc.generation)
      = (sc.tenant_id, src.document_id, src.version_id, src.generation);
  IF actual_cnt <> p_expected_point_count OR min_idx IS DISTINCT FROM 0 OR max_idx IS DISTINCT FROM (actual_cnt - 1) THEN
    RAISE EXCEPTION '預期向量點數與來源區塊數不符' USING ERRCODE = '22023';
  END IF;

  IF EXISTS (
    SELECT 1 FROM generate_series(0, p_expected_point_count - 1) AS gs(idx)
      WHERE NOT EXISTS (
        SELECT 1 FROM vector_index.stage_permits sp
          WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.build_id = curr_build.id
            AND sp.stage = 'embed' AND sp.state = 'consumed' AND gs.idx BETWEEN sp.batch_start AND sp.batch_end
      )
  ) THEN
    RAISE EXCEPTION '尚有區塊未完成受控 embed 許可覆蓋' USING ERRCODE = '42501';
  END IF;

  INSERT INTO vector_index.manifests (
    tenant_id, job_id, grant_id, build_id, lease_id, lease_token, binding_id,
    document_id, version_id, source_generation, model_spec_hash,
    source_completion_hash, manifest_hash, expected_point_count, frozen_at
  ) VALUES (
    sc.tenant_id, work.id, work.grant_id, curr_build.id, curr_lease.lease_id, tok, sc.binding_id,
    src.document_id, src.version_id, src.generation, src.model_spec_hash,
    src.source_completion_hash, p_manifest_hash, p_expected_point_count, now_ts
  ) RETURNING vector_index.manifests.manifest_id INTO new_mid;

  UPDATE vector_index.builds b
    SET state = 'frozen', frozen_at = now_ts, manifest_hash = p_manifest_hash
    WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);

  RETURN QUERY SELECT new_mid, curr_build.id, 'frozen'::text, p_manifest_hash,
    p_expected_point_count, now_ts, 'frozen'::text;
END $$;

-- 建立或冪等重播 Qdrant 寫入操作（嚴禁未經 missing_points 對帳前重送 unknown 操作）
CREATE FUNCTION vector_index.begin_qdrant_operation(
  j uuid, tok uuid, bld uuid, gen uuid, permit_id uuid, operation_key uuid,
  collection_name text, manifest_hash text, p_batch_start integer, p_batch_end integer
)
RETURNS TABLE (
  operation_id uuid, operation_state text, batch_start integer, batch_end integer,
  prepared_at timestamptz, outcome text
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
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR permit_id IS NULL OR operation_key IS NULL
     OR collection_name IS NULL OR collection_name !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'
     OR manifest_hash IS NULL OR manifest_hash !~ '^[0-9a-f]{64}$'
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
     OR curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts THEN
    RAISE EXCEPTION 'Qdrant 操作許可、清單或租約無效' USING ERRCODE = '42501';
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
      AND op.batch_start = p_batch_start AND op.batch_end = p_batch_end
      AND op.state = 'unknown' AND op.readback_outcome = 'missing_points'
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
  ) RETURNING vector_index.operations.operation_id INTO new_oid;

  RETURN QUERY SELECT new_oid, 'prepared'::text, p_batch_start, p_batch_end,
    now_ts, 'prepared'::text;
END $$;

-- 推進 Qdrant 操作對帳狀態（submitted / unknown / reconciled / mismatch）
CREATE FUNCTION vector_index.reconcile_qdrant_operation(
  j uuid, tok uuid, bld uuid, gen uuid, p_operation_id uuid, next_state text,
  p_readback_outcome text DEFAULT NULL, p_verified_point_count integer DEFAULT NULL, p_verification_hash text DEFAULT NULL
)
RETURNS TABLE (
  operation_id uuid, operation_state text, readback_outcome text,
  verified_point_count integer, verification_hash text, reconciled_at timestamptz
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  p vector_index.stage_permits;
  op vector_index.operations;
  now_ts timestamptz;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR p_operation_id IS NULL
     OR next_state IS NULL OR next_state NOT IN ('submitted', 'unknown', 'reconciled', 'mismatch') THEN
    RAISE EXCEPTION 'Qdrant 對帳參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION 'Qdrant 對帳來源授權無效' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION 'Qdrant 對帳工作狀態無效' USING ERRCODE = '42501';
  END IF;
  IF vector_index.is_execution_blocked(sc.tenant_id, j) THEN
    RAISE EXCEPTION '執行資源已被持久封鎖' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  SELECT * INTO p FROM vector_index.stage_permits sp
    WHERE sp.tenant_id = sc.tenant_id AND sp.build_id = curr_build.id
      AND sp.permit_id = (SELECT o2.permit_id FROM vector_index.operations o2 WHERE (o2.tenant_id, o2.operation_id) = (sc.tenant_id, p_operation_id))
    FOR SHARE;
  SELECT * INTO op FROM vector_index.operations o WHERE (o.tenant_id, o.operation_id) = (sc.tenant_id, p_operation_id) FOR UPDATE;

  now_ts := clock_timestamp();
  IF curr_build.state <> 'frozen'
     OR curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts
     OR op.operation_id IS NULL OR op.job_id IS DISTINCT FROM j OR op.build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION 'Qdrant 對帳租約或操作無效' USING ERRCODE = '42501';
  END IF;

  IF op.state = next_state
     AND op.readback_outcome IS NOT DISTINCT FROM p_readback_outcome
     AND op.verified_point_count IS NOT DISTINCT FROM p_verified_point_count
     AND op.verification_hash IS NOT DISTINCT FROM p_verification_hash THEN
    RETURN QUERY SELECT op.operation_id, op.state, op.readback_outcome, op.verified_point_count, op.verification_hash, op.reconciled_at;
    RETURN;
  END IF;

  IF next_state = 'submitted' THEN
    IF p.permit_id IS NULL OR p.state <> 'active' OR p.expires_at <= now_ts THEN
      RAISE EXCEPTION '送出 Qdrant 寫入時許可已失效' USING ERRCODE = '42501';
    END IF;
    UPDATE vector_index.operations o
      SET state = 'submitted', submitted_at = now_ts, updated_at = now_ts
      WHERE (o.tenant_id, o.operation_id) = (sc.tenant_id, op.operation_id);
    RETURN QUERY SELECT op.operation_id, 'submitted'::text, NULL::text, NULL::integer, NULL::text, NULL::timestamptz;
    RETURN;
  ELSIF next_state = 'unknown' THEN
    UPDATE vector_index.operations o
      SET state = 'unknown',
          readback_outcome = p_readback_outcome,
          verified_point_count = p_verified_point_count,
          updated_at = now_ts
      WHERE (o.tenant_id, o.operation_id) = (sc.tenant_id, op.operation_id);
    RETURN QUERY SELECT op.operation_id, 'unknown'::text, p_readback_outcome,
      p_verified_point_count, NULL::text, NULL::timestamptz;
    RETURN;
  ELSE
    UPDATE vector_index.operations o
      SET state = next_state,
          readback_outcome = p_readback_outcome,
          verified_point_count = p_verified_point_count,
          verification_hash = p_verification_hash,
          reconciled_at = now_ts,
          updated_at = now_ts
      WHERE (o.tenant_id, o.operation_id) = (sc.tenant_id, op.operation_id);
    RETURN QUERY SELECT op.operation_id, next_state, p_readback_outcome,
      p_verified_point_count, p_verification_hash, now_ts;
  END IF;
END $$;

-- 候選 build 完成交易：全量鎖序重驗 + Qdrant 全點對帳驗證 + 更新 candidate_heads（絕不修改 documents.current_version 或 ready）
CREATE FUNCTION vector_index.complete_build(
  j uuid, tok uuid, bld uuid, gen uuid, permit_id uuid, p_manifest_hash text
)
RETURNS TABLE (
  job_id uuid, build_id uuid, job_status text, build_state text,
  head_version bigint, manifest_hash text, verified_at timestamptz, outcome text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  src record;
  vg vector_index.grants;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  p vector_index.stage_permits;
  m vector_index.manifests;
  ch vector_index.candidate_heads;
  now_ts timestamptz;
  out_head_ver bigint;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR tok IS NULL OR bld IS NULL OR gen IS NULL OR permit_id IS NULL
     OR p_manifest_hash IS NULL OR p_manifest_hash !~ '^[0-9a-f]{64}$' THEN
    RAISE EXCEPTION '完成交易參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  SELECT * INTO src FROM vector_index.lock_source(sc.tenant_id, j);
  IF NOT FOUND OR src.generation IS DISTINCT FROM gen THEN
    RAISE EXCEPTION '完成交易來源授權已撤銷或無效' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO vg FROM vector_index.grants g WHERE (g.tenant_id, g.id) = (sc.tenant_id, src.grant_id);

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  IF NOT FOUND OR work.status <> 'processing' OR work.current_build_id IS DISTINCT FROM bld THEN
    RAISE EXCEPTION '完成交易工作狀態無效' USING ERRCODE = '42501';
  END IF;
  IF vector_index.is_execution_blocked(sc.tenant_id, j) THEN
    RAISE EXCEPTION '執行資源已被持久封鎖' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, work.current_build_id) FOR UPDATE;
  SELECT * INTO curr_lease FROM vector_index.leases l WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, work.current_lease_id) FOR UPDATE;
  SELECT * INTO p FROM vector_index.stage_permits sp WHERE (sp.tenant_id, sp.permit_id) = (sc.tenant_id, complete_build.permit_id) FOR UPDATE;
  SELECT * INTO m FROM vector_index.manifests mf WHERE (mf.tenant_id, mf.build_id) = (sc.tenant_id, curr_build.id);
  PERFORM 1 FROM vector_index.operations op WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id ORDER BY op.operation_id FOR SHARE;

  PERFORM pg_advisory_xact_lock(hashtextextended('vector-head:' || sc.tenant_id::text || ':' || src.version_id::text || ':' || src.model_spec_hash, 0));
  SELECT * INTO ch FROM vector_index.candidate_heads ch2
    WHERE (ch2.tenant_id, ch2.version_id, ch2.model_spec_hash) = (sc.tenant_id, src.version_id, src.model_spec_hash) FOR UPDATE;

  now_ts := clock_timestamp();
  IF curr_build.state <> 'frozen' OR m.manifest_id IS NULL OR m.manifest_hash IS DISTINCT FROM p_manifest_hash
     OR curr_lease.lease_id IS NULL OR curr_lease.state <> 'active'
     OR (curr_lease.lease_token, curr_lease.build_id, curr_lease.source_generation, curr_lease.binding_id)
        IS DISTINCT FROM (tok, bld, gen, sc.binding_id)
     OR curr_lease.expires_at <= now_ts
     OR p.permit_id IS NULL OR p.state <> 'active' OR p.stage <> 'qdrant_write' OR p.expires_at <= now_ts
     OR (p.job_id, p.build_id, p.lease_id, p.lease_token, p.source_generation, p.binding_id,
         p.user_epoch, p.tenant_epoch, p.membership_epoch, p.document_epoch, p.acl_epoch) IS DISTINCT FROM
        (work.id, curr_build.id, curr_lease.lease_id, tok, gen, sc.binding_id,
         src.user_epoch, src.tenant_epoch, src.membership_epoch, src.document_epoch, src.acl_epoch) THEN
    RAISE EXCEPTION '完成交易許可、清單或租約無效' USING ERRCODE = '42501';
  END IF;

  IF EXISTS (
    WITH RECURSIVE op_chain AS (
      SELECT op.operation_id AS root_id, op.operation_id AS cur_id, op.state AS cur_state
        FROM vector_index.operations op
        WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
      UNION ALL
      SELECT oc.root_id, nxt.operation_id, nxt.state
        FROM op_chain oc
        JOIN vector_index.operations nxt
          ON nxt.tenant_id = sc.tenant_id AND nxt.build_id = curr_build.id
         AND nxt.supersedes_operation_id = oc.cur_id
    )
    SELECT 1 FROM vector_index.operations op
      WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
        AND (op.state IN ('prepared', 'submitted', 'mismatch')
             OR (op.state = 'unknown' AND NOT EXISTS (
               SELECT 1 FROM op_chain oc
                 WHERE oc.root_id = op.operation_id AND oc.cur_state = 'reconciled'
             )))
  ) THEN
    RAISE EXCEPTION '尚有未對帳或異常之 Qdrant 操作，禁止完成' USING ERRCODE = '42501';
  END IF;

  IF EXISTS (
    SELECT 1 FROM generate_series(0, m.expected_point_count - 1) AS gs(idx)
      WHERE NOT EXISTS (
        SELECT 1 FROM vector_index.operations op
          WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
            AND op.state = 'reconciled' AND gs.idx BETWEEN op.batch_start AND op.batch_end
      )
  ) THEN
    RAISE EXCEPTION 'Qdrant 全量對帳點位覆蓋不完整' USING ERRCODE = '42501';
  END IF;

  UPDATE vector_index.stage_permits sp SET state = 'consumed', ended_at = now_ts
    WHERE (sp.tenant_id, sp.permit_id) = (sc.tenant_id, p.permit_id);
  UPDATE vector_index.builds b SET state = 'verified', verified_at = now_ts
    WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
  UPDATE vector_index.leases l SET state = 'completed', ended_at = now_ts, end_reason = 'completed'
    WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
  UPDATE vector_index.jobs jv SET status = 'completed', current_lease_id = NULL, current_build_id = NULL,
    completed_at = now_ts, completed_build_id = curr_build.id, next_attempt_at = NULL, error_code = NULL, updated_at = now_ts
    WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);

  IF ch.build_id IS NULL THEN
    INSERT INTO vector_index.candidate_heads (
      tenant_id, document_id, version_id, model_spec_hash, grant_id, job_id, build_id,
      source_generation, source_completion_hash, manifest_hash, expected_point_count,
      grant_accepted_at, head_version, verified_at, updated_at
    ) VALUES (
      sc.tenant_id, src.document_id, src.version_id, src.model_spec_hash, vg.id, work.id, curr_build.id,
      src.generation, src.source_completion_hash, m.manifest_hash, m.expected_point_count,
      vg.accepted_at, 1, now_ts, now_ts
    );
    out_head_ver := 1;
  ELSIF (vg.accepted_at, vg.id) > (ch.grant_accepted_at, ch.grant_id) THEN
    out_head_ver := ch.head_version + 1;
    UPDATE vector_index.candidate_heads ch2
      SET grant_id = vg.id, job_id = work.id, build_id = curr_build.id,
          source_generation = src.generation, source_completion_hash = src.source_completion_hash,
          manifest_hash = m.manifest_hash, expected_point_count = m.expected_point_count,
          grant_accepted_at = vg.accepted_at, head_version = out_head_ver,
          verified_at = now_ts, updated_at = now_ts
      WHERE (ch2.tenant_id, ch2.version_id, ch2.model_spec_hash) = (sc.tenant_id, src.version_id, src.model_spec_hash);
  ELSE
    out_head_ver := ch.head_version;
  END IF;

  RETURN QUERY SELECT work.id, curr_build.id, 'completed'::text, 'verified'::text,
    out_head_ver, m.manifest_hash, now_ts, 'completed'::text;
END $$;

-- 唯讀無副作用完成對帳（供提交回覆不明時從新連線查詢權威狀態）
CREATE FUNCTION vector_index.reconcile_build(j uuid, tok uuid, bld uuid, gen uuid)
RETURNS TABLE (
  lease_found boolean, job_status text, build_state text, manifest_hash text,
  is_blocked boolean, reconciled_op_count integer, unresolved_op_count integer,
  candidate_head_build_id uuid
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
    RETURN QUERY SELECT false, NULL::text, NULL::text, NULL::text, false, 0, 0, NULL::uuid;
    RETURN;
  END IF;
  blocked_flag := vector_index.is_execution_blocked(sc.tenant_id, j);
  SELECT * INTO b FROM vector_index.builds b2 WHERE (b2.tenant_id, b2.id) = (sc.tenant_id, bld) FOR SHARE;
  SELECT * INTO l FROM vector_index.leases l2
    WHERE (l2.tenant_id, l2.job_id, l2.lease_token, l2.build_id, l2.source_generation, l2.binding_id)
      = (sc.tenant_id, j, tok, bld, gen, sc.binding_id) FOR SHARE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT false, NULL::text, NULL::text, NULL::text, blocked_flag, 0, 0, NULL::uuid;
    RETURN;
  END IF;

  SELECT count(*)::integer INTO rec_cnt FROM vector_index.operations op
    WHERE op.tenant_id = sc.tenant_id AND op.build_id = bld AND op.state = 'reconciled';
  SELECT count(*)::integer INTO unres_cnt FROM vector_index.operations op
    WHERE op.tenant_id = sc.tenant_id AND op.build_id = bld AND op.state IN ('prepared', 'submitted', 'unknown', 'mismatch');
  SELECT * INTO vg FROM vector_index.grants g WHERE (g.tenant_id, g.id) = (sc.tenant_id, jv.grant_id);
  SELECT ch.build_id INTO ch_bld FROM vector_index.candidate_heads ch
    WHERE (ch.tenant_id, ch.version_id, ch.model_spec_hash) = (sc.tenant_id, vg.version_id, vg.model_spec_hash);

  RETURN QUERY SELECT true, jv.status, b.state, b.manifest_hash, blocked_flag, rec_cnt, unres_cnt, ch_bld;
END $$;

-- 寫入持久執行封鎖（fail-closed：不依賴 lock_source 也不要求租約未過期；僅限寫入 blocked，一般 Worker 與 owner 無解除權限）
CREATE FUNCTION vector_index.block_execution(
  j uuid, bld uuid, gen uuid, tok uuid DEFAULT NULL,
  p_block_scope text DEFAULT 'resource', p_resource_key text DEFAULT 'embedding_runner',
  reason text DEFAULT 'cleanup_unknown', unit_name text DEFAULT NULL
)
RETURNS TABLE (
  block_id uuid, block_scope text, resource_key text,
  block_state text, blocked_at timestamptz, outcome text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  existing_blk vector_index.execution_blocks;
  now_ts timestamptz;
  new_bid uuid;
  caller_oid oid;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF j IS NULL OR bld IS NULL OR gen IS NULL OR p_block_scope IS NULL OR p_block_scope NOT IN ('job', 'resource')
     OR p_resource_key IS NULL OR p_resource_key !~ '^[a-z0-9][a-z0-9_.:-]{0,127}$'
     OR reason IS NULL OR reason NOT IN ('management_observation_lost', 'cleanup_unknown', 'termination_unconfirmed', 'cgroup_not_empty', 'startup_fence_unreconciled')
     OR (unit_name IS NOT NULL AND (length(btrim(unit_name)) NOT BETWEEN 1 AND 256 OR unit_name ~ '[\r\n\x00]')) THEN
    RAISE EXCEPTION '持久封鎖參數無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM vector_index.scope('vector_worker');

  PERFORM FROM vector_index.jobs jv
    JOIN vector_index.admission va ON (va.tenant_id, va.job_id, va.grant_id) = (jv.tenant_id, jv.id, jv.grant_id)
    JOIN vector_index.grants vg ON (vg.tenant_id, vg.id) = (va.tenant_id, va.grant_id)
    JOIN index_auth_grant.accepted ag ON (ag.tenant_id, ag.job_id) = (vg.tenant_id, vg.source_parse_job_id)
    JOIN vector_index.builds b2 ON (b2.tenant_id, b2.job_id, b2.id) = (jv.tenant_id, jv.id, bld)
    WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) AND ag.generation = gen;
  IF NOT FOUND THEN
    RAISE EXCEPTION '持久封鎖目標無效' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO work FROM vector_index.jobs jv WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, j) FOR UPDATE;
  PERFORM pg_advisory_xact_lock(hashtextextended('vector-exec-block:' || sc.tenant_id::text, 0));
  SELECT * INTO existing_blk FROM vector_index.execution_blocks eb
    WHERE (eb.tenant_id, eb.job_id, eb.build_id, eb.block_scope, eb.resource_key)
      = (sc.tenant_id, j, bld, p_block_scope, p_resource_key)
      AND eb.state = 'blocked';
  SELECT * INTO curr_build FROM vector_index.builds b WHERE (b.tenant_id, b.id) = (sc.tenant_id, bld) FOR UPDATE;
  IF tok IS NOT NULL THEN
    SELECT * INTO curr_lease FROM vector_index.leases l
      WHERE (l.tenant_id, l.job_id, l.build_id, l.lease_token, l.source_generation, l.binding_id)
        = (sc.tenant_id, j, bld, tok, gen, sc.binding_id) FOR UPDATE;
    IF NOT FOUND THEN
      RAISE EXCEPTION '持久封鎖租約身分不符' USING ERRCODE = '42501';
    END IF;
  ELSIF work.current_lease_id IS NOT NULL THEN
    SELECT * INTO curr_lease FROM vector_index.leases l
      WHERE (l.tenant_id, l.job_id, l.build_id) = (sc.tenant_id, j, bld) FOR UPDATE;
  END IF;

  now_ts := clock_timestamp();
  IF existing_blk.block_id IS NOT NULL THEN
    RETURN QUERY SELECT existing_blk.block_id, existing_blk.block_scope, existing_blk.resource_key,
      existing_blk.state, existing_blk.blocked_at, 'replayed'::text;
    RETURN;
  END IF;

  SELECT r.oid INTO caller_oid FROM pg_roles r WHERE r.rolname = session_user;
  INSERT INTO vector_index.execution_blocks (
    tenant_id, block_scope, job_id, build_id, lease_id, binding_id,
    resource_key, unit_name, reason, blocked_at, blocked_by_login, blocked_by_oid
  ) VALUES (
    sc.tenant_id, p_block_scope, j, bld, curr_lease.lease_id, sc.binding_id,
    p_resource_key, block_execution.unit_name, block_execution.reason, now_ts, session_user, caller_oid
  ) RETURNING vector_index.execution_blocks.block_id INTO new_bid;

  IF work.status = 'processing' AND work.current_build_id = bld THEN
    UPDATE vector_index.stage_permits sp SET state = 'revoked', ended_at = now_ts
      WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = work.id AND sp.state = 'active';
    IF curr_lease.lease_id IS NOT NULL AND curr_lease.state = 'active' THEN
      UPDATE vector_index.leases l SET state = 'failed', ended_at = now_ts, end_reason = 'execution_blocked'
        WHERE (l.tenant_id, l.lease_id) = (sc.tenant_id, curr_lease.lease_id);
    END IF;
    IF curr_build.state IN ('collecting', 'frozen') THEN
      UPDATE vector_index.builds b SET state = 'abandoned', abandoned_at = now_ts, abandon_reason = 'execution_blocked'
        WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);
    END IF;
    UPDATE vector_index.jobs jv SET status = 'failed', current_lease_id = NULL, current_build_id = NULL,
      next_attempt_at = NULL, error_code = 'execution_blocked', updated_at = now_ts
      WHERE (jv.tenant_id, jv.id) = (sc.tenant_id, work.id);
  END IF;

  RETURN QUERY SELECT new_bid, p_block_scope, p_resource_key,
    'blocked'::text, now_ts, 'blocked'::text;
END $$;

-- 12. 函式擁有權、最小執行權限與 Postflight 驗證
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA vector_index FROM PUBLIC, agent_runtime, agent_vector_worker;
ALTER FUNCTION vector_index.is_execution_blocked(uuid, uuid) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.issue_stage_permit(uuid, uuid, uuid, uuid, text, integer, integer, integer) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.read_chunk_batch(uuid, uuid, uuid, uuid, uuid) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.record_manifest(uuid, uuid, uuid, uuid, text, integer) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.begin_qdrant_operation(uuid, uuid, uuid, uuid, uuid, uuid, text, text, integer, integer) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.reconcile_qdrant_operation(uuid, uuid, uuid, uuid, uuid, text, text, integer, text) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.complete_build(uuid, uuid, uuid, uuid, uuid, text) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.reconcile_build(uuid, uuid, uuid, uuid) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.block_execution(uuid, uuid, uuid, uuid, text, text, text, text) OWNER TO agent_vector_owner;

GRANT EXECUTE ON FUNCTION vector_index.accept_initial(uuid, uuid, text, uuid),
  vector_index.accept_rebuild(uuid, uuid, uuid, uuid, text, uuid) TO agent_runtime;

GRANT EXECUTE ON FUNCTION vector_index.worker_ready(),
  vector_index.candidates(),
  vector_index.claim(uuid, uuid, integer),
  vector_index.retry_job(uuid, uuid, uuid, uuid, text),
  vector_index.cancel_lease(uuid, uuid, uuid, uuid, uuid, text),
  vector_index.reconcile_lease(uuid, uuid, uuid, uuid),
  vector_index.issue_stage_permit(uuid, uuid, uuid, uuid, text, integer, integer, integer),
  vector_index.read_chunk_batch(uuid, uuid, uuid, uuid, uuid),
  vector_index.record_manifest(uuid, uuid, uuid, uuid, text, integer),
  vector_index.begin_qdrant_operation(uuid, uuid, uuid, uuid, uuid, uuid, text, text, integer, integer),
  vector_index.reconcile_qdrant_operation(uuid, uuid, uuid, uuid, uuid, text, text, integer, text),
  vector_index.complete_build(uuid, uuid, uuid, uuid, uuid, text),
  vector_index.reconcile_build(uuid, uuid, uuid, uuid),
  vector_index.block_execution(uuid, uuid, uuid, uuid, text, text, text, text) TO agent_vector_worker;

DO $$
DECLARE
  r record;
BEGIN
  IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
      WHERE n.nspname = 'vector_index') <> 31 THEN
    RAISE EXCEPTION 'vector_index 函式數量不符預期';
  END IF;
  IF (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'vector_index' AND NOT t.tgisinternal AND t.tgenabled = 'A') <> 24 THEN
    RAISE EXCEPTION 'vector_index 保護觸發器數量不符預期';
  END IF;
  IF (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'public' AND c.relname = 'document_chunks' AND NOT t.tgisinternal AND t.tgenabled = 'A') <> 2 THEN
    RAISE EXCEPTION 'public.document_chunks 保護觸發器異常';
  END IF;
  FOR r IN
    SELECT rolname FROM pg_roles WHERE rolname IN ('agent_runtime', 'agent_vector_worker', 'agent_index_broker', 'agent_index_writer')
  LOOP
    IF has_table_privilege(r.rolname, 'public.document_chunks', 'SELECT,INSERT,UPDATE,DELETE')
       OR has_any_column_privilege(r.rolname, 'public.document_chunks', 'SELECT,INSERT,UPDATE,REFERENCES') THEN
      RAISE EXCEPTION '禁止角色取得 document_chunks 權限: %', r.rolname;
    END IF;
  END LOOP;
  IF has_table_privilege('agent_vector_owner', 'public.document_chunks', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('agent_vector_owner', 'vector_index.execution_blocks', 'UPDATE,DELETE,TRUNCATE')
     OR has_column_privilege('agent_vector_owner', 'public.documents', 'current_version', 'INSERT,UPDATE')
     OR has_column_privilege('agent_vector_owner', 'public.document_versions', 'indexing_status', 'INSERT,UPDATE')
     OR has_function_privilege('agent_vector_worker', 'vector_index.is_execution_blocked(uuid,uuid)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.read_chunk_batch(uuid,uuid,uuid,uuid,uuid)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.complete_build(uuid,uuid,uuid,uuid,uuid,text)', 'EXECUTE') THEN
    RAISE EXCEPTION '0020 Postflight 權限閉包驗證失敗';
  END IF;
END $$;
