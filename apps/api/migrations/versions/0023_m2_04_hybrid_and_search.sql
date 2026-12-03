-- M2-04-B 0023：新增 Hybrid Profile、雙向量 Manifest 持久化、A 發布證據接線與 0022 舊版保全升級。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '5000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.documents, public.document_versions, public.document_chunks,
  vector_index.model_registry, vector_index.grants, vector_index.jobs, vector_index.admission,
  vector_index.builds, vector_index.leases, vector_index.stage_permits,
  vector_index.manifests, vector_index.manifest_chunks, vector_index.operations, vector_index.candidate_heads,
  document_publication.hybrid_build_evidence, document_publication.current_publications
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
     OR to_regnamespace('document_publication') IS NULL
     OR to_regclass('document_publication.hybrid_build_evidence') IS NULL
     OR to_regclass('document_publication.current_publications') IS NULL
     OR to_regclass('vector_index.model_registry') IS NULL
     OR to_regclass('vector_index.manifest_chunks') IS NULL
     OR EXISTS (
       SELECT 1 FROM information_schema.columns
       WHERE table_schema = 'vector_index' AND table_name = 'model_registry' AND column_name = 'profile_version'
     )
     OR EXISTS (SELECT 1 FROM vector_index.jobs WHERE status = 'processing')
     OR EXISTS (SELECT 1 FROM vector_index.builds WHERE state IN ('collecting', 'frozen'))
     OR EXISTS (SELECT 1 FROM vector_index.leases WHERE state = 'active')
     OR EXISTS (SELECT 1 FROM vector_index.stage_permits WHERE state = 'active')
  THEN
    RAISE EXCEPTION '0023 維護窗口或既有向量狀態前置條件不符';
  END IF;
END $$;

-- 1. 擴充 model_registry 支援 profile_version 與 vocab_size，保留既有 dense_v1 資料並登錄 hybrid_v1
ALTER TABLE vector_index.model_registry
  ADD COLUMN profile_version text NOT NULL DEFAULT 'dense_v1'
    CHECK (profile_version IN ('dense_v1', 'hybrid_v1')),
  ADD COLUMN vocab_size integer
    CHECK (vocab_size IS NULL OR vocab_size BETWEEN 1 AND 2000000),
  ADD CONSTRAINT chk_vector_model_registry_profile_vocab CHECK (
    (profile_version = 'dense_v1' AND vocab_size IS NULL)
    OR (profile_version = 'hybrid_v1' AND vocab_size IS NOT NULL)
  ),
  ADD CONSTRAINT uq_vector_model_registry_hash_profile UNIQUE (model_spec_hash, profile_version);

CREATE OR REPLACE FUNCTION vector_index.protect_model_registry() RETURNS trigger LANGUAGE plpgsql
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
        OLD.input_policy, OLD.normalization, OLD.profile_version, OLD.vocab_size, OLD.registered_at) IS DISTINCT FROM
       (NEW.model_spec_hash, NEW.provider, NEW.model_id, NEW.revision, NEW.dimensions,
        NEW.input_policy, NEW.normalization, NEW.profile_version, NEW.vocab_size, NEW.registered_at)
       OR OLD.state = 'retired' THEN
      RAISE EXCEPTION '模型規格不可變更且停用後不可重啟';
    END IF;
  END IF;
  RETURN NEW;
END $$;

INSERT INTO vector_index.model_registry (
  model_spec_hash, provider, model_id, revision, dimensions,
  input_policy, normalization, profile_version, vocab_size, state
) VALUES (
  '8907de79dd1c0c60e7593f3cd6b628f43cd4318ffe535136f89a81d34096725d',
  'onnx-local',
  'BAAI/bge-m3',
  '5617a9f61b028005a4858fdac845db406aefb181',
  1024,
  'reject_over_limit',
  'l2-float32',
  'hybrid_v1',
  250002,
  'active'
);

-- 2. 擴充 manifests 與 manifest_chunks 支援雙向量持久化，同時保留 v1 歷史資料相容
ALTER TABLE vector_index.manifests
  ADD COLUMN profile_version text NOT NULL DEFAULT 'dense_v1'
    CHECK (profile_version IN ('dense_v1', 'hybrid_v1')),
  ADD COLUMN vocab_size integer
    CHECK (vocab_size IS NULL OR vocab_size BETWEEN 1 AND 2000000),
  ADD CONSTRAINT chk_vector_manifests_profile_vocab CHECK (
    (profile_version = 'dense_v1' AND vocab_size IS NULL)
    OR (profile_version = 'hybrid_v1' AND vocab_size IS NOT NULL)
  ),
  ADD CONSTRAINT uq_vector_manifests_tenant_build_profile UNIQUE (tenant_id, build_id, profile_version),
  ADD CONSTRAINT fk_vector_manifests_model_profile
    FOREIGN KEY (model_spec_hash, profile_version)
    REFERENCES vector_index.model_registry(model_spec_hash, profile_version) ON DELETE RESTRICT;

CREATE FUNCTION vector_index.is_valid_sparse_vector(
  indices integer[], values_f32 bytea, vocab_size integer
) RETURNS boolean LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  cnt integer;
  i integer;
  prev_idx integer := -1;
  cur_idx integer;
  b0 integer; b1 integer; b2 integer; b3 integer;
  exp_bits integer;
BEGIN
  IF indices IS NULL OR values_f32 IS NULL OR vocab_size IS NULL OR vocab_size < 1 THEN
    RETURN false;
  END IF;
  IF array_position(indices, NULL) IS NOT NULL THEN
    RETURN false;
  END IF;
  cnt := cardinality(indices);
  IF cnt = 0 THEN
    RETURN octet_length(values_f32) = 0;
  END IF;
  IF array_ndims(indices) <> 1 OR array_lower(indices, 1) <> 1 OR cnt > 512 THEN
    RETURN false;
  END IF;
  IF octet_length(values_f32) <> cnt * 4 THEN
    RETURN false;
  END IF;
  FOR i IN 1..cnt LOOP
    cur_idx := indices[i];
    IF cur_idx <= prev_idx OR cur_idx < 0 OR cur_idx >= vocab_size THEN
      RETURN false;
    END IF;
    prev_idx := cur_idx;

    b0 := get_byte(values_f32, (i - 1) * 4);
    b1 := get_byte(values_f32, (i - 1) * 4 + 1);
    b2 := get_byte(values_f32, (i - 1) * 4 + 2);
    b3 := get_byte(values_f32, (i - 1) * 4 + 3);
    -- 拒絕負數、-0.0、+0.0、Inf 與 NaN，僅允許有限正浮點數
    IF (b3 & 128) <> 0 THEN
      RETURN false;
    END IF;
    exp_bits := ((b3 & 127) << 1) | ((b2 & 128) >> 7);
    IF exp_bits = 255 THEN
      RETURN false;
    END IF;
    IF (b3 & 127) = 0 AND b2 = 0 AND b1 = 0 AND b0 = 0 THEN
      RETURN false;
    END IF;
  END LOOP;
  RETURN true;
END $$;
REVOKE ALL ON FUNCTION vector_index.is_valid_sparse_vector(integer[], bytea, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.is_valid_sparse_vector(integer[], bytea, integer) TO agent_vector_owner;

ALTER TABLE vector_index.manifest_chunks
  ADD COLUMN sparse_indices integer[],
  ADD COLUMN sparse_values_f32 bytea;
ALTER TABLE vector_index.manifest_chunks ALTER COLUMN sparse_values_f32 SET STORAGE EXTERNAL;

CREATE FUNCTION vector_index.enforce_manifest_chunk_profile() RETURNS trigger LANGUAGE plpgsql
 SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  m vector_index.manifests;
BEGIN
  SELECT * INTO m FROM vector_index.manifests mf
    WHERE (mf.tenant_id, mf.manifest_id, mf.build_id) = (NEW.tenant_id, NEW.manifest_id, NEW.build_id);
  IF NOT FOUND THEN
    RAISE EXCEPTION '找不到對應的向量清單';
  END IF;
  IF m.profile_version = 'dense_v1' THEN
    IF NEW.sparse_indices IS NOT NULL OR NEW.sparse_values_f32 IS NOT NULL THEN
      RAISE EXCEPTION 'dense_v1 清單區塊不可包含 sparse 向量' USING ERRCODE = '22023';
    END IF;
  ELSIF m.profile_version = 'hybrid_v1' THEN
    IF NOT vector_index.is_valid_sparse_vector(NEW.sparse_indices, NEW.sparse_values_f32, m.vocab_size) THEN
      RAISE EXCEPTION 'hybrid_v1 清單區塊 sparse 向量格式無效' USING ERRCODE = '22023';
    END IF;
  ELSE
    RAISE EXCEPTION '不支援的向量 profile_version' USING ERRCODE = '22023';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION vector_index.enforce_manifest_chunk_profile() FROM PUBLIC;
CREATE TRIGGER enforce_manifest_chunk_profile_row BEFORE INSERT ON vector_index.manifest_chunks
  FOR EACH ROW EXECUTE FUNCTION vector_index.enforce_manifest_chunk_profile();
ALTER TABLE vector_index.manifest_chunks ENABLE ALWAYS TRIGGER enforce_manifest_chunk_profile_row;

-- 3. 強化 hybrid_build_evidence 結構性約束並僅授與 agent_vector_owner 寫入證據權限
ALTER TABLE document_publication.hybrid_build_evidence
  ADD CONSTRAINT fk_hbe_manifest_profile
    FOREIGN KEY (tenant_id, build_id, profile_version)
    REFERENCES vector_index.manifests (tenant_id, build_id, profile_version) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_hbe_model_profile
    FOREIGN KEY (model_spec_hash, profile_version)
    REFERENCES vector_index.model_registry (model_spec_hash, profile_version) ON DELETE RESTRICT;

GRANT USAGE ON SCHEMA document_publication TO agent_vector_owner;
GRANT SELECT, INSERT ON document_publication.hybrid_build_evidence TO agent_vector_owner;

-- 4. 更新 vector_index.scope 權限閉包（納入 document_publication）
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
         OR (n.nspname = 'document_publication' AND c.relname IN ('hybrid_build_evidence', 'current_publications'))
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
     OR has_schema_privilege(session_user, 'document_publication', 'USAGE,CREATE')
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

-- 5. 重建 worker_runtime_binding 回傳 profile_version 與 vocab_size
DROP FUNCTION vector_index.worker_runtime_binding(text);
CREATE FUNCTION vector_index.worker_runtime_binding(p_model_spec_hash text)
RETURNS TABLE (
  tenant_id uuid, binding_id uuid, model_spec_hash text, provider text,
  model_id text, revision text, dimensions integer, input_policy text,
  normalization text, profile_version text, vocab_size integer, expected_collection_name text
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
    mr.profile_version,
    mr.vocab_size,
    ('vec_' || replace(sc.tenant_id::text, '-', '') || '_' || left(mr.model_spec_hash, 12))::text;
END $$;
ALTER FUNCTION vector_index.worker_runtime_binding(text) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.worker_runtime_binding(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.worker_runtime_binding(text) TO agent_vector_worker;

-- 6. 置換 record_manifest_with_chunks 支援 dense_v1 與 hybrid_v1 雙向量持久化與重播驗證
DROP FUNCTION vector_index.record_manifest_with_chunks(
  uuid, uuid, uuid, uuid, text, integer, text, text,
  integer[], integer[], integer[], text[], uuid[], bytea[]
);
CREATE FUNCTION vector_index.record_manifest_with_chunks(
  j uuid, tok uuid, bld uuid, gen uuid,
  p_manifest_hash text, p_expected_point_count integer,
  p_parser_version text, p_chunker_version text,
  p_chunk_indices integer[], p_page_starts integer[], p_page_ends integer[],
  p_content_hashes text[], p_point_ids uuid[], p_vectors_f32 bytea[],
  p_sparse_counts integer[] DEFAULT NULL,
  p_sparse_indices_flat integer[] DEFAULT NULL,
  p_sparse_values_f32 bytea[] DEFAULT NULL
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
  total_sparse integer;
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

  IF mr.profile_version = 'dense_v1' THEN
    IF p_sparse_counts IS NOT NULL OR p_sparse_indices_flat IS NOT NULL OR p_sparse_values_f32 IS NOT NULL THEN
      RAISE EXCEPTION 'dense_v1 清單不可夾帶 sparse 參數' USING ERRCODE = '22023';
    END IF;
  ELSIF mr.profile_version = 'hybrid_v1' THEN
    IF p_sparse_counts IS NULL OR p_sparse_indices_flat IS NULL OR p_sparse_values_f32 IS NULL
       OR array_ndims(p_sparse_counts) <> 1 OR array_lower(p_sparse_counts, 1) <> 1
       OR cardinality(p_sparse_counts) <> p_expected_point_count OR array_position(p_sparse_counts, NULL) IS NOT NULL
       OR array_ndims(p_sparse_values_f32) <> 1 OR array_lower(p_sparse_values_f32, 1) <> 1
       OR cardinality(p_sparse_values_f32) <> p_expected_point_count OR array_position(p_sparse_values_f32, NULL) IS NOT NULL
       OR array_position(p_sparse_indices_flat, NULL) IS NOT NULL THEN
      RAISE EXCEPTION 'hybrid_v1 sparse 清單參數無效' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (SELECT 1 FROM unnest(p_sparse_counts) AS c(val) WHERE c.val < 0 OR c.val > 512) THEN
      RAISE EXCEPTION 'hybrid_v1 sparse 數量超出範圍' USING ERRCODE = '22023';
    END IF;
    SELECT COALESCE(sum(c.val), 0)::integer INTO total_sparse FROM unnest(p_sparse_counts) AS c(val);
    IF total_sparse = 0 THEN
      IF cardinality(p_sparse_indices_flat) <> 0 THEN
        RAISE EXCEPTION 'hybrid_v1 sparse 索引總數不符' USING ERRCODE = '22023';
      END IF;
    ELSE
      IF array_ndims(p_sparse_indices_flat) <> 1 OR array_lower(p_sparse_indices_flat, 1) <> 1
         OR cardinality(p_sparse_indices_flat) <> total_sparse THEN
        RAISE EXCEPTION 'hybrid_v1 sparse 索引總數不符' USING ERRCODE = '22023';
      END IF;
    END IF;
  ELSE
    RAISE EXCEPTION '不支援的向量 profile_version' USING ERRCODE = '42501';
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
    WHERE octet_length(u.vector_f32) = mr.dimensions * 4;
  IF matched_chunks <> p_expected_point_count THEN
    RAISE EXCEPTION '清單區塊與權威文件區塊中繼資料或向量維度不符' USING ERRCODE = '22023';
  END IF;

  IF curr_build.state = 'frozen' AND existing_m.manifest_id IS NOT NULL THEN
    IF (existing_m.manifest_hash, existing_m.expected_point_count, existing_m.parser_version,
        existing_m.chunker_version, existing_m.dimensions, existing_m.profile_version, existing_m.vocab_size)
       IS DISTINCT FROM
       (p_manifest_hash, p_expected_point_count, p_parser_version, p_chunker_version,
        mr.dimensions, mr.profile_version, mr.vocab_size) THEN
      RAISE EXCEPTION '已凍結清單不可改寫' USING ERRCODE = '22023';
    END IF;
    WITH sliced AS (
      SELECT
        u.chunk_index, u.page_start, u.page_end, u.content_hash, u.point_id, u.vector_f32,
        CASE WHEN mr.profile_version = 'hybrid_v1' THEN
          CASE WHEN u.sp_cnt = 0 THEN ARRAY[]::integer[]
               ELSE p_sparse_indices_flat[u.sp_start : (u.sp_start + u.sp_cnt - 1)]
          END
        ELSE NULL::integer[] END AS sparse_indices,
        CASE WHEN mr.profile_version = 'hybrid_v1' THEN u.sp_val ELSE NULL::bytea END AS sparse_values_f32
      FROM (
        SELECT
          raw_u.*,
          COALESCE(sum(raw_u.sp_cnt) OVER (ORDER BY raw_u.ord ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) + 1 AS sp_start
        FROM unnest(
          p_chunk_indices, p_page_starts, p_page_ends, p_content_hashes, p_point_ids, p_vectors_f32,
          COALESCE(p_sparse_counts, array_fill(0, ARRAY[p_expected_point_count])),
          COALESCE(p_sparse_values_f32, array_fill(NULL::bytea, ARRAY[p_expected_point_count]))
        ) WITH ORDINALITY AS raw_u(chunk_index, page_start, page_end, content_hash, point_id, vector_f32, sp_cnt, sp_val, ord)
      ) u
    )
    SELECT count(*)::integer INTO mismatch_cnt
      FROM sliced s
      FULL OUTER JOIN (
        SELECT mc0.chunk_index, mc0.page_start, mc0.page_end, mc0.content_hash,
               mc0.point_id, mc0.vector_f32, mc0.sparse_indices, mc0.sparse_values_f32
          FROM vector_index.manifest_chunks mc0
          WHERE mc0.tenant_id = sc.tenant_id AND mc0.build_id = curr_build.id
      ) mc
        ON mc.chunk_index = s.chunk_index
      WHERE mc.chunk_index IS NULL OR s.chunk_index IS NULL
         OR (mc.page_start, mc.page_end, mc.content_hash, mc.point_id, mc.vector_f32,
             mc.sparse_indices, mc.sparse_values_f32)
            IS DISTINCT FROM
            (s.page_start, s.page_end, s.content_hash, s.point_id, s.vector_f32,
             s.sparse_indices, s.sparse_values_f32);
    IF mismatch_cnt > 0 THEN
      RAISE EXCEPTION '已凍結清單區塊內容重播衝突' USING ERRCODE = '22023';
    END IF;
    RETURN QUERY SELECT existing_m.manifest_id, curr_build.id, curr_build.state,
      existing_m.manifest_hash, existing_m.expected_point_count, curr_build.frozen_at, 'replayed'::text;
    RETURN;
  END IF;

  IF curr_build.state <> 'collecting' OR existing_m.manifest_id IS NOT NULL THEN
    RAISE EXCEPTION '建置狀態不可凍結清單' USING ERRCODE = '42501';
  END IF;

  IF EXISTS (
    SELECT 1 FROM vector_index.stage_permits sp
      WHERE sp.tenant_id = sc.tenant_id AND sp.build_id = curr_build.id
        AND sp.state = 'active' AND sp.expires_at > now_ts
  ) THEN
    RAISE EXCEPTION '仍有未結束的活躍階段許可，禁止凍結清單' USING ERRCODE = '42501';
  END IF;

  IF EXISTS (
    SELECT 1 FROM generate_series(0, p_expected_point_count - 1) AS gs(idx)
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
    manifest_hash, expected_point_count, parser_version, chunker_version,
    dimensions, profile_version, vocab_size, frozen_at
  ) VALUES (
    sc.tenant_id, work.id, work.grant_id, curr_build.id, curr_lease.lease_id, tok, sc.binding_id,
    src.document_id, src.version_id, src.generation, src.model_spec_hash, src.source_completion_hash,
    p_manifest_hash, p_expected_point_count, p_parser_version, p_chunker_version,
    mr.dimensions, mr.profile_version, mr.vocab_size, now_ts
  ) RETURNING manifests.manifest_id INTO new_mid;

  INSERT INTO vector_index.manifest_chunks (
    tenant_id, manifest_id, build_id, chunk_index, page_start, page_end,
    content_hash, point_id, vector_f32, sparse_indices, sparse_values_f32
  )
  SELECT
    sc.tenant_id, new_mid, curr_build.id, u.chunk_index, u.page_start, u.page_end,
    u.content_hash, u.point_id, u.vector_f32,
    CASE WHEN mr.profile_version = 'hybrid_v1' THEN
      CASE WHEN u.sp_cnt = 0 THEN ARRAY[]::integer[]
           ELSE p_sparse_indices_flat[u.sp_start : (u.sp_start + u.sp_cnt - 1)]
      END
    ELSE NULL::integer[] END,
    CASE WHEN mr.profile_version = 'hybrid_v1' THEN u.sp_val ELSE NULL::bytea END
  FROM (
    SELECT
      raw_u.*,
      COALESCE(sum(raw_u.sp_cnt) OVER (ORDER BY raw_u.ord ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) + 1 AS sp_start
    FROM unnest(
      p_chunk_indices, p_page_starts, p_page_ends, p_content_hashes, p_point_ids, p_vectors_f32,
      COALESCE(p_sparse_counts, array_fill(0, ARRAY[p_expected_point_count])),
      COALESCE(p_sparse_values_f32, array_fill(NULL::bytea, ARRAY[p_expected_point_count]))
    ) WITH ORDINALITY AS raw_u(chunk_index, page_start, page_end, content_hash, point_id, vector_f32, sp_cnt, sp_val, ord)
  ) u;

  UPDATE vector_index.builds b
    SET state = 'frozen', manifest_hash = p_manifest_hash, frozen_at = now_ts
    WHERE (b.tenant_id, b.id) = (sc.tenant_id, curr_build.id);

  RETURN QUERY SELECT new_mid, curr_build.id, 'frozen'::text,
    p_manifest_hash, p_expected_point_count, now_ts, 'frozen'::text;
END $$;
ALTER FUNCTION vector_index.record_manifest_with_chunks(
  uuid, uuid, uuid, uuid, text, integer, text, text,
  integer[], integer[], integer[], text[], uuid[], bytea[],
  integer[], integer[], bytea[]
) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.record_manifest_with_chunks(
  uuid, uuid, uuid, uuid, text, integer, text, text,
  integer[], integer[], integer[], text[], uuid[], bytea[],
  integer[], integer[], bytea[]
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.record_manifest_with_chunks(
  uuid, uuid, uuid, uuid, text, integer, text, text,
  integer[], integer[], integer[], text[], uuid[], bytea[],
  integer[], integer[], bytea[]
) TO agent_vector_worker;

-- 7. 重建 load_manifest_for_reconcile 回傳 profile_version, vocab_size 與 sparse 向量
DROP FUNCTION vector_index.load_manifest_for_reconcile(uuid, uuid, uuid, uuid);
CREATE FUNCTION vector_index.load_manifest_for_reconcile(j uuid, tok uuid, bld uuid, gen uuid)
RETURNS TABLE (
  manifest_id uuid, build_id uuid, tenant_id uuid, document_id uuid, version_id uuid,
  source_generation uuid, model_spec_hash text, source_completion_hash text,
  manifest_hash text, expected_point_count integer, parser_version text, chunker_version text,
  dimensions integer, profile_version text, vocab_size integer,
  chunk_index integer, page_start integer, page_end integer,
  content_hash text, point_id uuid, vector_f32 bytea,
  sparse_indices integer[], sparse_values_f32 bytea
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
    m.dimensions, m.profile_version, m.vocab_size,
    mc.chunk_index, mc.page_start, mc.page_end,
    mc.content_hash, mc.point_id, mc.vector_f32,
    mc.sparse_indices, mc.sparse_values_f32
    FROM vector_index.manifest_chunks mc
    WHERE mc.tenant_id = sc.tenant_id AND mc.build_id = curr_build.id
    ORDER BY mc.chunk_index ASC;
END $$;
ALTER FUNCTION vector_index.load_manifest_for_reconcile(uuid, uuid, uuid, uuid) OWNER TO agent_vector_owner;
REVOKE ALL ON FUNCTION vector_index.load_manifest_for_reconcile(uuid, uuid, uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vector_index.load_manifest_for_reconcile(uuid, uuid, uuid, uuid) TO agent_vector_worker;

-- 8. 強化 complete_build 與 reconcile_build：驗證模型啟用、清單完整、collection 綁定，並為 hybrid_v1 寫入發布證據
CREATE OR REPLACE FUNCTION vector_index.complete_build(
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
  mr vector_index.model_registry;
  work vector_index.jobs;
  curr_build vector_index.builds;
  curr_lease vector_index.leases;
  p vector_index.stage_permits;
  m vector_index.manifests;
  ch vector_index.candidate_heads;
  now_ts timestamptz;
  out_head_ver bigint;
  expected_col text;
  chunk_cnt integer;
  min_idx integer;
  max_idx integer;
  mismatch_cnt integer;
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
  SELECT * INTO mr FROM vector_index.model_registry r
    WHERE r.model_spec_hash = src.model_spec_hash AND r.state = 'active';
  IF NOT FOUND THEN
    RAISE EXCEPTION '未登錄或已停用的向量模型規格' USING ERRCODE = '42501';
  END IF;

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
     OR (m.profile_version, m.vocab_size, m.dimensions) IS DISTINCT FROM (mr.profile_version, mr.vocab_size, mr.dimensions)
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

  SELECT count(*)::integer, min(mc.chunk_index), max(mc.chunk_index)
    INTO chunk_cnt, min_idx, max_idx
    FROM vector_index.manifest_chunks mc
    WHERE mc.tenant_id = sc.tenant_id AND mc.build_id = curr_build.id;
  IF chunk_cnt <> m.expected_point_count OR min_idx <> 0 OR max_idx <> m.expected_point_count - 1 THEN
    RAISE EXCEPTION '完整向量清單區塊持久化不完整' USING ERRCODE = '42501';
  END IF;

  SELECT count(*)::integer INTO mismatch_cnt
    FROM vector_index.manifest_chunks mc
    LEFT JOIN public.document_chunks dc
      ON (dc.tenant_id, dc.document_version_id, dc.chunk_index) = (mc.tenant_id, src.version_id, mc.chunk_index)
    WHERE (mc.tenant_id, mc.build_id) = (sc.tenant_id, curr_build.id)
      AND (dc.chunk_index IS NULL
        OR dc.generation IS DISTINCT FROM src.generation
        OR dc.content_hash IS DISTINCT FROM mc.content_hash
        OR dc.page_start IS DISTINCT FROM mc.page_start
        OR dc.page_end IS DISTINCT FROM mc.page_end
        OR (mr.profile_version = 'hybrid_v1' AND (mc.sparse_indices IS NULL OR mc.sparse_values_f32 IS NULL)));
  IF mismatch_cnt <> 0 THEN
    RAISE EXCEPTION '向量清單與文件區塊或雙向量規格不符' USING ERRCODE = '42501';
  END IF;

  expected_col := 'vec_' || replace(sc.tenant_id::text, '-', '') || '_' || left(m.model_spec_hash, 12);
  IF EXISTS (
    SELECT 1 FROM vector_index.operations op
      WHERE op.tenant_id = sc.tenant_id AND op.build_id = curr_build.id
        AND op.state = 'reconciled'
        AND (op.collection_name IS DISTINCT FROM expected_col
          OR op.manifest_hash IS DISTINCT FROM m.manifest_hash
          OR op.expected_point_count IS DISTINCT FROM m.expected_point_count
          OR op.verification_hash IS NULL)
  ) THEN
    RAISE EXCEPTION 'Qdrant 對帳紀錄與模型集合綁定不符' USING ERRCODE = '42501';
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

  IF mr.profile_version = 'hybrid_v1' THEN
    INSERT INTO document_publication.hybrid_build_evidence (
      tenant_id, build_id, job_id, grant_id, document_id, version_id,
      source_generation, source_completion_hash, model_spec_hash,
      manifest_id, manifest_hash, expected_point_count, profile_version, recorded_at
    ) VALUES (
      sc.tenant_id, curr_build.id, work.id, vg.id, src.document_id, src.version_id,
      src.generation, src.source_completion_hash, m.model_spec_hash,
      m.manifest_id, m.manifest_hash, m.expected_point_count, 'hybrid_v1', now_ts
    );
  END IF;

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

CREATE OR REPLACE FUNCTION vector_index.reconcile_build(j uuid, tok uuid, bld uuid, gen uuid)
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
  mr vector_index.model_registry;
  ch_bld uuid;
  rec_cnt integer;
  unres_cnt integer;
  blocked_flag boolean;
  effective_state text;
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
  SELECT * INTO mr FROM vector_index.model_registry r WHERE r.model_spec_hash = vg.model_spec_hash;
  SELECT ch.build_id INTO ch_bld FROM vector_index.candidate_heads ch
    WHERE (ch.tenant_id, ch.version_id, ch.model_spec_hash) = (sc.tenant_id, vg.version_id, vg.model_spec_hash);

  effective_state := b.state;
  IF b.state = 'verified' AND mr.profile_version = 'hybrid_v1' THEN
    IF NOT EXISTS (
      SELECT 1 FROM document_publication.hybrid_build_evidence hbe
      WHERE (hbe.tenant_id, hbe.build_id) = (sc.tenant_id, bld)
    ) THEN
      effective_state := 'evidence_missing';
    END IF;
  END IF;

  RETURN QUERY SELECT true, jv.status, effective_state, b.manifest_hash, blocked_flag, rec_cnt, unres_cnt, ch_bld, jv.completed_build_id;
END $$;

-- 9. 冪等重套修正後之 0022 查詢授權函式（確保舊版 0022 環境向前升級後無 P2 ACL 競態漏洞，且限 hybrid_v1）
CREATE OR REPLACE FUNCTION document_publication.list_authorized_publications(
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
  role_acl_doc_ids uuid[] := ARRAY[]::uuid[];
  user_acl_doc_ids uuid[] := ARRAY[]::uuid[];
  allowed_doc_ids uuid[] := ARRAY[]::uuid[];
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
    SELECT COALESCE(array_agg(da.document_id ORDER BY da.document_id), ARRAY[]::uuid[])
      INTO role_acl_doc_ids
      FROM (
        SELECT da.document_id FROM public.document_acl da
        WHERE da.tenant_id = t AND da.document_id = ANY(doc_ids) AND da.role = m_role
        ORDER BY da.document_id, da.role FOR SHARE
      ) AS da;
    SELECT COALESCE(array_agg(dua.document_id ORDER BY dua.document_id), ARRAY[]::uuid[])
      INTO user_acl_doc_ids
      FROM (
        SELECT dua.document_id FROM public.document_user_acl dua
        WHERE dua.tenant_id = t AND dua.document_id = ANY(doc_ids) AND dua.user_id = u
        ORDER BY dua.document_id, dua.user_id FOR SHARE
      ) AS dua;
    allowed_doc_ids := ARRAY(SELECT DISTINCT x FROM unnest(role_acl_doc_ids || user_acl_doc_ids) AS x ORDER BY x);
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
    JOIN vector_index.model_registry mr
      ON mr.model_spec_hash = hbe.model_spec_hash AND mr.profile_version = 'hybrid_v1' AND mr.state = 'active'
    JOIN index_auth_grant.accepted ag ON ag.job_id = (SELECT vg.source_parse_job_id FROM vector_index.grants vg
                                                      WHERE (vg.tenant_id, vg.id) = (t, hbe.grant_id))
    JOIN upload_recovery.attempts ua
      ON (ua.id, ua.tenant_id, ua.document_id, ua.version_id, ua.generation, ua.state)
       = (ag.attempt_id, t, cp.document_id, cp.version_id, dv.storage_generation, 'stored')
    WHERE cp.tenant_id = t AND d.status = 'active' AND d.current_version = cp.version
      AND d.id = ANY(allowed_doc_ids)
      AND dv.recovery_managed AND dv.storage_status = 'stored' AND dv.indexing_status = 'ready'
      AND NOT EXISTS (SELECT 1 FROM vector_index.execution_blocks eb
                      WHERE eb.tenant_id = t AND eb.state = 'blocked'
                        AND (eb.job_id = hbe.job_id OR eb.build_id = hbe.build_id))
    ORDER BY cp.document_id;
END $$;

CREATE OR REPLACE FUNCTION document_publication.verify_query_chunks(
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
  role_acl_doc_ids uuid[] := ARRAY[]::uuid[];
  user_acl_doc_ids uuid[] := ARRAY[]::uuid[];
  allowed_doc_ids uuid[] := ARRAY[]::uuid[];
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

  IF cardinality(sorted_doc_ids) > 0 THEN
    PERFORM 1 FROM public.documents d WHERE d.tenant_id = t AND d.id = ANY(sorted_doc_ids) ORDER BY d.id FOR SHARE;
    SELECT COALESCE(array_agg(da.document_id ORDER BY da.document_id), ARRAY[]::uuid[])
      INTO role_acl_doc_ids
      FROM (
        SELECT da.document_id FROM public.document_acl da
        WHERE da.tenant_id = t AND da.document_id = ANY(sorted_doc_ids) AND da.role = m_role
        ORDER BY da.document_id, da.role FOR SHARE
      ) AS da;
    SELECT COALESCE(array_agg(dua.document_id ORDER BY dua.document_id), ARRAY[]::uuid[])
      INTO user_acl_doc_ids
      FROM (
        SELECT dua.document_id FROM public.document_user_acl dua
        WHERE dua.tenant_id = t AND dua.document_id = ANY(sorted_doc_ids) AND dua.user_id = u
        ORDER BY dua.document_id, dua.user_id FOR SHARE
      ) AS dua;
    allowed_doc_ids := ARRAY(SELECT DISTINCT x FROM unnest(role_acl_doc_ids || user_acl_doc_ids) AS x ORDER BY x);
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
    JOIN vector_index.model_registry mr
      ON mr.model_spec_hash = hbe.model_spec_hash AND mr.profile_version = 'hybrid_v1' AND mr.state = 'active'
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
      AND d.id = ANY(allowed_doc_ids)
      AND dv.recovery_managed AND dv.storage_status = 'stored' AND dv.indexing_status = 'ready'
      AND dc.generation = dv.storage_generation
      AND dc.content_hash = mc.content_hash
      AND dc.page_start = mc.page_start
      AND dc.page_end = mc.page_end
      AND (r.req_pid IS NULL OR mc.point_id = r.req_pid)
      AND NOT EXISTS (SELECT 1 FROM vector_index.execution_blocks eb
                      WHERE eb.tenant_id = t AND eb.state = 'blocked'
                        AND (eb.job_id = hbe.job_id OR eb.build_id = hbe.build_id))
    ORDER BY r.ord;

  IF strict_all THEN
    GET DIAGNOSTICS valid_count = ROW_COUNT;
    IF valid_count <> n_items THEN
      RAISE SQLSTATE 'P1207';
    END IF;
  END IF;
END $$;

REVOKE ALL ON FUNCTION document_publication.list_authorized_publications(uuid, uuid, uuid) FROM PUBLIC, agent_runtime;
REVOKE ALL ON FUNCTION document_publication.verify_query_chunks(uuid, uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[])
  FROM PUBLIC, agent_runtime;
ALTER FUNCTION document_publication.list_authorized_publications(uuid, uuid, uuid) OWNER TO agent_publication_owner;
ALTER FUNCTION document_publication.verify_query_chunks(uuid, uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[])
  OWNER TO agent_publication_owner;
GRANT EXECUTE ON FUNCTION
  document_publication.list_authorized_publications(uuid, uuid, uuid),
  document_publication.verify_query_chunks(uuid, uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[])
  TO agent_runtime;

-- 10. 0023 Postflight：權限閉包、受控函式指紋與觸發器驗證
DO $$
BEGIN
  IF has_table_privilege('agent_vector_owner', 'document_publication.current_publications', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
     OR has_table_privilege('agent_vector_owner', 'document_publication.hybrid_build_evidence', 'UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
     OR NOT has_table_privilege('agent_vector_owner', 'document_publication.hybrid_build_evidence', 'SELECT,INSERT')
     OR has_table_privilege('agent_runtime', 'document_publication.hybrid_build_evidence', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('agent_vector_worker', 'document_publication.hybrid_build_evidence', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('agent_publication_owner', 'vector_index.manifest_chunks', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_column_privilege('agent_publication_owner', 'vector_index.manifest_chunks', 'vector_f32', 'SELECT,UPDATE')
     OR has_column_privilege('agent_publication_owner', 'vector_index.manifest_chunks', 'sparse_indices', 'SELECT,UPDATE')
     OR has_column_privilege('agent_publication_owner', 'vector_index.manifest_chunks', 'sparse_values_f32', 'SELECT,UPDATE')
     OR has_function_privilege('public', 'vector_index.record_manifest_with_chunks(uuid,uuid,uuid,uuid,text,integer,text,text,integer[],integer[],integer[],text[],uuid[],bytea[],integer[],integer[],bytea[])', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'vector_index.record_manifest_with_chunks(uuid,uuid,uuid,uuid,text,integer,text,text,integer[],integer[],integer[],text[],uuid[],bytea[],integer[],integer[],bytea[])', 'EXECUTE')
     OR NOT has_function_privilege('agent_vector_worker', 'vector_index.record_manifest_with_chunks(uuid,uuid,uuid,uuid,text,integer,text,text,integer[],integer[],integer[],text[],uuid[],bytea[],integer[],integer[],bytea[])', 'EXECUTE')
     OR EXISTS (
       SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'vector_index'
         AND p.proname IN (
           'worker_runtime_binding', 'record_manifest_with_chunks',
           'load_manifest_for_reconcile', 'complete_build', 'reconcile_build'
         )
       GROUP BY p.proname HAVING count(*) <> 1
     )
     OR EXISTS (
       SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'vector_index'
         AND p.proname IN (
           'worker_runtime_binding', 'record_manifest_with_chunks',
           'load_manifest_for_reconcile', 'complete_build', 'reconcile_build'
         )
         AND (p.proowner <> 'agent_vector_owner'::regrole OR NOT p.prosecdef
           OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']
           OR has_function_privilege('public', p.oid, 'EXECUTE')
           OR has_function_privilege('agent_runtime', p.oid, 'EXECUTE')
           OR NOT has_function_privilege('agent_vector_worker', p.oid, 'EXECUTE'))
     )
     OR EXISTS (
       SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'document_publication'
         AND p.proname IN ('list_authorized_publications', 'verify_query_chunks')
         AND (p.proowner <> 'agent_publication_owner'::regrole OR NOT p.prosecdef
           OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']
           OR position('allowed_doc_ids' IN p.prosrc) = 0)
     )
     OR NOT EXISTS (
       SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'vector_index' AND c.relname = 'manifest_chunks'
         AND t.tgname = 'enforce_manifest_chunk_profile_row' AND t.tgenabled = 'A'
     ) THEN
    RAISE EXCEPTION '0023 權限閉包或受控函式安全驗證失敗';
  END IF;
END $$;
