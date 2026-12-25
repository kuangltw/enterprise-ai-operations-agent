-- M3 0027：Agent Worker 權限縮小（設計：docs/development/M3-WORKER-PRIVILEGE-DESIGN.md）。
--
-- 設計理由：
--   * Worker 原本只為了兩個知識檢索函式而加入 agent_runtime，因此取得 API 的全部權限（含密碼雜湊）。
--     改為提供綁定「執行編號＋租約」的函式，身分由該筆執行決定，Worker 不能自行指定。
--   * 檢索與授權規則移到 *_core，API 與 Worker 共用同一份，避免日後分歧；內容取自 0023，只換掉呼叫端檢查。
--   * 「屬於某角色」一律以 MEMBER 判斷。USAGE 會漏掉 INHERIT FALSE 的登入，之後可用 SET ROLE 取得權限。
--   * 鎖序不變：1201201（共享）→ 執行列 → users → sessions → tenants → memberships → 文件。
--   * 沿用 0018–0026 的排空維護視窗單交易模式；downgrade 由 .py 以例外禁止。

-- ========== Preflight ==========
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '10000ms';
SELECT pg_advisory_xact_lock(1201201);

DO $$ DECLARE bad text; BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_prepared_xacts)
     OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()) THEN
    RAISE EXCEPTION '0027 維護窗口前置條件不符（隔離等級、replication role、superuser、prepared xact 或其他連線）';
  END IF;
  IF to_regprocedure('agent_ops.claim_run()') IS NULL THEN
    RAISE EXCEPTION '0027 前置條件不符：0026 尚未套用';
  END IF;
  IF EXISTS (SELECT FROM pg_proc WHERE proname IN
      ('list_publications_core', 'verify_chunks_core', 'list_run_publications', 'verify_run_chunks')) THEN
    RAISE EXCEPTION '0027 防重套：新函式已存在';
  END IF;
  IF EXISTS (SELECT FROM pg_default_acl WHERE defaclrole = current_user::regrole) THEN
    RAISE EXCEPTION '0027 前置條件不符：current_user 存在 pg_default_acl';
  END IF;
  -- 升級後這些登入會無法運作；在此中止並指出原因，比上線後才失敗容易處理。
  SELECT string_agg(l.rolname, ', ' ORDER BY l.rolname) INTO bad FROM pg_roles l
    WHERE l.rolcanlogin AND NOT l.rolsuper AND pg_has_role(l.oid, 'agent_run_worker', 'MEMBER')
      AND (EXISTS (SELECT FROM pg_roles r WHERE r.rolname NOT IN (l.rolname, 'agent_run_worker')
             AND pg_has_role(l.oid, r.oid, 'MEMBER'))
        OR EXISTS (SELECT FROM pg_shdepend d WHERE d.refclassid = 'pg_authid'::regclass
             AND d.refobjid = l.oid AND d.deptype IN ('a', 'o')));
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '0027 前置條件不符：Worker 登入 % 具有 agent_run_worker 以外的角色、直接授權或物件，請先撤銷（例如 REVOKE agent_runtime）', bad;
  END IF;
END $$;

-- ========== 內部函式：知識查詢的唯一授權規則 ==========
CREATE FUNCTION document_publication.list_publications_core(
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
  -- 只供擁有者函式轉呼叫；若日後誤設成員，任選身分讀文件的能力不得外流（superuser 亦拒絕）。
  IF current_setting('role') <> 'none'
     OR pg_has_role(session_user, 'agent_run_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_publication_owner', 'MEMBER') THEN
    RAISE EXCEPTION '內部函式不得直接呼叫' USING ERRCODE = '42501';
  END IF;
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

CREATE FUNCTION document_publication.verify_chunks_core(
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
  -- 只供擁有者函式轉呼叫；若日後誤設成員，任選身分讀文件的能力不得外流（superuser 亦拒絕）。
  IF current_setting('role') <> 'none'
     OR pg_has_role(session_user, 'agent_run_owner', 'MEMBER')
     OR pg_has_role(session_user, 'agent_publication_owner', 'MEMBER') THEN
    RAISE EXCEPTION '內部函式不得直接呼叫' USING ERRCODE = '42501';
  END IF;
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

-- ========== API 函式：簽章、授權與行為不變 ==========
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
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM document_publication.assert_runtime_caller();
  RETURN QUERY SELECT * FROM document_publication.list_publications_core(t, u, s);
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
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM document_publication.assert_runtime_caller();
  RETURN QUERY SELECT * FROM document_publication.verify_chunks_core(t, u, s, candidate_version_ids, candidate_chunk_indices, expected_build_ids, expected_revisions, strict_all, expected_point_ids);
END $$;

-- ========== Worker 函式：身分取自租約所屬的執行 ==========
CREATE FUNCTION agent_ops.list_run_publications(run uuid, lease uuid)
RETURNS TABLE (
  document_id uuid,
  version_id uuid,
  version integer,
  build_id uuid,
  publication_revision bigint,
  model_spec_hash text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE r agent_ops.agent_runs;
BEGIN
  -- 必須在第一個鎖之前設定，否則諮詢鎖被占用時會無限等待。
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM agent_ops.assert_caller('agent_run_worker');
  r := agent_ops.lock_lease(run, lease);
  IF r.cancel_requested THEN RAISE SQLSTATE 'P1210'; END IF;
  RETURN QUERY SELECT * FROM document_publication.list_publications_core(r.tenant_id, r.user_id, r.session_id);
END $$;

CREATE FUNCTION agent_ops.verify_run_chunks(run uuid, lease uuid,
  candidate_version_ids uuid[], candidate_chunk_indices integer[], expected_build_ids uuid[],
  expected_revisions bigint[], strict_all boolean DEFAULT false, expected_point_ids uuid[] DEFAULT NULL)
RETURNS TABLE (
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
DECLARE r agent_ops.agent_runs;
BEGIN
  -- 必須在第一個鎖之前設定，否則諮詢鎖被占用時會無限等待。
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  PERFORM agent_ops.assert_caller('agent_run_worker');
  r := agent_ops.lock_lease(run, lease);
  IF r.cancel_requested THEN RAISE SQLSTATE 'P1210'; END IF;
  RETURN QUERY SELECT * FROM document_publication.verify_chunks_core(r.tenant_id, r.user_id, r.session_id, candidate_version_ids, candidate_chunk_indices, expected_build_ids, expected_revisions, strict_all, expected_point_ids);
END $$;

-- 必須檢查 session_user：在 SECURITY DEFINER 內 current_user 一律是函式擁有者。
CREATE OR REPLACE FUNCTION agent_ops.assert_caller(required_role name) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR current_setting('role') <> 'none'
     OR NOT EXISTS (SELECT FROM pg_roles r WHERE r.rolname = session_user AND r.rolcanlogin)
     OR EXISTS (SELECT FROM pg_roles r WHERE (r.rolname = session_user OR pg_has_role(session_user, r.oid, 'MEMBER'))
       AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
     OR pg_has_role(session_user, 'agent_run_owner', 'MEMBER')
     OR NOT pg_has_role(session_user, required_role, 'USAGE')
     -- API 登入不得兼任 Worker；Worker 登入不得屬於任何其他角色。
     OR (required_role <> 'agent_run_worker' AND pg_has_role(session_user, 'agent_run_worker', 'MEMBER'))
     OR (required_role = 'agent_run_worker' AND EXISTS (SELECT FROM pg_roles r
       WHERE r.rolname NOT IN (session_user, 'agent_run_worker') AND pg_has_role(session_user, r.oid, 'MEMBER'))) THEN
    RAISE EXCEPTION 'Agent 執行登入無權' USING ERRCODE = '42501';
  END IF;
  PERFORM pg_advisory_xact_lock_shared(1201201);
END $$;

-- ========== 擁有者與授權 ==========
ALTER FUNCTION document_publication.list_publications_core(uuid, uuid, uuid) OWNER TO agent_publication_owner;
ALTER FUNCTION document_publication.verify_chunks_core(uuid, uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[])
  OWNER TO agent_publication_owner;
ALTER FUNCTION agent_ops.list_run_publications(uuid, uuid) OWNER TO agent_run_owner;
ALTER FUNCTION agent_ops.verify_run_chunks(uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[]) OWNER TO agent_run_owner;
REVOKE ALL ON FUNCTION document_publication.list_publications_core(uuid, uuid, uuid),
  document_publication.verify_chunks_core(uuid, uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[]),
  agent_ops.list_run_publications(uuid, uuid),
  agent_ops.verify_run_chunks(uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[]) FROM PUBLIC;
GRANT USAGE ON SCHEMA document_publication TO agent_run_owner;
GRANT EXECUTE ON FUNCTION document_publication.list_publications_core(uuid, uuid, uuid),
  document_publication.verify_chunks_core(uuid, uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[]) TO agent_run_owner;
GRANT EXECUTE ON FUNCTION agent_ops.list_run_publications(uuid, uuid),
  agent_ops.verify_run_chunks(uuid, uuid, uuid[], integer[], uuid[], bigint[], boolean, uuid[]) TO agent_run_worker;

-- ========== Postflight ==========
DO $$
DECLARE actual text; expected text;
BEGIN
  -- 函式：擁有者、SECURITY DEFINER、search_path 與執行權必須完全符合白名單（0 為 PUBLIC）。
  SELECT string_agg(concat_ws('|', p.pronamespace::regnamespace, p.proname, p.proowner::regrole, p.prosecdef,
      array_to_string(p.proconfig, ','), (SELECT string_agg(a.grantee::regrole::text, ',' ORDER BY a.grantee::regrole::text)
       FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a WHERE a.grantee <> p.proowner)),
      E'\n' ORDER BY p.pronamespace::regnamespace::text COLLATE "C", p.proname COLLATE "C")
    INTO actual FROM pg_proc p WHERE p.pronamespace = 'agent_ops'::regnamespace
      OR (p.pronamespace = 'document_publication'::regnamespace AND p.proname IN
        ('list_authorized_publications', 'list_publications_core', 'verify_chunks_core', 'verify_query_chunks'));
  SELECT string_agg(concat_ws('|', v.nsp, v.name, v.owner, v.definer, 'search_path=pg_catalog, pg_temp', v.grantee),
      E'\n' ORDER BY v.nsp COLLATE "C", v.name COLLATE "C") INTO expected
    FROM (SELECT 'agent_ops' AS nsp, 'agent_run_owner' AS owner, a.* FROM (VALUES
        ('append_event', true, 'agent_run_worker'), ('assert_caller', false, NULL), ('assert_member', false, NULL),
        ('authorize_step', true, 'agent_run_worker'), ('cancel_run', true, 'agent_runtime'), ('claim_run', true, 'agent_run_worker'),
        ('create_run', true, 'agent_runtime'), ('current_warehouses', false, NULL), ('fail_run', true, 'agent_run_worker'),
        ('finish_run', true, 'agent_run_worker'), ('get_run', true, 'agent_runtime'),
        ('list_run_publications', true, 'agent_run_worker'), ('list_runs', true, 'agent_runtime'), ('lock_lease', false, NULL),
        ('reject_event_change', false, NULL), ('sweep_runs', false, NULL), ('verify_run_chunks', true, 'agent_run_worker')
      ) a(name, definer, grantee)
      UNION ALL SELECT 'document_publication', 'agent_publication_owner', b.* FROM (VALUES
        ('list_authorized_publications', true, 'agent_runtime'), ('list_publications_core', true, 'agent_run_owner'),
        ('verify_chunks_core', true, 'agent_run_owner'), ('verify_query_chunks', true, 'agent_runtime')
      ) b(name, definer, grantee)) v;
  IF actual IS DISTINCT FROM expected THEN RAISE EXCEPTION '0027 Postflight：函式擁有者、屬性或授權不符'; END IF;

  -- agent_run_owner 的權限必須與設計相符：欄位同 0026，另只多出 document_publication 的兩個內部函式。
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
     OR (SELECT string_agg(n.nspname || '.' || a.privilege_type, ',' ORDER BY n.nspname) FROM pg_namespace n
         CROSS JOIN LATERAL aclexplode(n.nspacl) a WHERE a.grantee = 'agent_run_owner'::regrole AND n.nspname <> 'agent_ops')
       IS DISTINCT FROM 'document_publication.USAGE,public.USAGE'
     OR (SELECT count(*) FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
         WHERE a.grantee = 'agent_run_owner'::regrole AND p.pronamespace <> 'agent_ops'::regnamespace) <> 2
     OR EXISTS (SELECT FROM pg_auth_members WHERE roleid IN ('agent_run_owner'::regrole, 'agent_publication_owner'::regrole)
       OR member IN ('agent_run_owner'::regrole, 'agent_publication_owner'::regrole, 'agent_run_worker'::regrole)) THEN
    RAISE EXCEPTION '0027 Postflight：agent_run_owner 權限或角色歸屬不符';
  END IF;

  -- 授權給群組角色時，登入本身看不出異常，因此直接核對角色：只能有 agent_ops 的 USAGE 與上面已核對的函式。
  -- 資料庫層級只禁止 CREATE：CONNECT 是部署設定，TEMPORARY 則預設就已授給 PUBLIC。
  SELECT string_agg(DISTINCT d.classid::regclass::text, ', ') INTO actual FROM pg_shdepend d
    WHERE d.refclassid = 'pg_authid'::regclass AND d.refobjid = 'agent_run_worker'::regrole
      AND d.dbid IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
      AND d.classid <> 'pg_database'::regclass
      AND NOT (d.classid = 'pg_namespace'::regclass AND d.objid = 'agent_ops'::regnamespace)
      AND NOT (d.classid = 'pg_proc'::regclass
        AND d.objid IN (SELECT oid FROM pg_proc WHERE pronamespace = 'agent_ops'::regnamespace));
  IF actual IS NOT NULL OR has_schema_privilege('agent_run_worker', 'agent_ops', 'CREATE')
     OR has_database_privilege('agent_run_worker', current_database(), 'CREATE') THEN
    RAISE EXCEPTION '0027 Postflight：agent_run_worker 具有多餘的授權或物件（類型：%）', COALESCE(actual, 'CREATE');
  END IF;

  -- 授權給 PUBLIC 不會記在任何角色名下，因此另以有效權限確認：Worker 不得直接存取任何資料表、欄位或序列。
  SELECT string_agg(c.oid::regclass::text, ', ') INTO actual FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\_t%'
      AND CASE WHEN c.relkind = 'S' THEN has_sequence_privilege('agent_run_worker', c.oid, 'USAGE,SELECT,UPDATE')
        WHEN c.relkind IN ('r', 'p', 'v', 'm', 'f') THEN
          has_table_privilege('agent_run_worker', c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
          OR has_any_column_privilege('agent_run_worker', c.oid, 'SELECT,INSERT,UPDATE,REFERENCES') ELSE false END;
  IF actual IS NOT NULL THEN
    RAISE EXCEPTION '0027 Postflight：Worker 可直接存取資料表或序列（可能授權給 PUBLIC）：%', actual;
  END IF;
END $$;
