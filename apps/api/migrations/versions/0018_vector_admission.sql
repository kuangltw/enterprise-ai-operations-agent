-- 僅接受 metadata；runtime 不取得 metadata 資料表直接存取權。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '5000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.users, public.sessions, public.tenants, public.memberships,
  public.documents, public.document_user_acl, public.document_versions,
  public.document_storage_keys, upload_recovery.attempts, public.document_index_jobs,
  index_auth_grant.accepted, index_auth_epoch.history, vector_index.grants, vector_index.jobs
  IN ACCESS EXCLUSIVE MODE NOWAIT;
DO $$ BEGIN
 IF current_setting('transaction_isolation') <> 'read committed'
    OR current_setting('session_replication_role') <> 'origin'
    OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname=current_user)
    OR EXISTS (SELECT FROM pg_prepared_xacts)
    OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type='client backend' AND pid<>pg_backend_pid())
    OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole=current_user::regrole)
    OR EXISTS (SELECT FROM pg_roles WHERE rolname='agent_vector_owner')
    OR EXISTS (SELECT FROM pg_roles r WHERE r.oid<>current_user::regrole
      AND (pg_has_role(r.oid,current_user::regrole,'MEMBER') OR pg_has_role(r.oid,current_user::regrole,'SET')))
 THEN RAISE EXCEPTION '向量接受維護窗口或權限前置條件不符'; END IF;
END $$;
CREATE ROLE agent_vector_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER TABLE vector_index.jobs ADD CONSTRAINT vector_job_admission_identity UNIQUE (tenant_id,id,grant_id);
CREATE TABLE vector_index.admission (
 tenant_id uuid NOT NULL, grant_id uuid NOT NULL, job_id uuid NOT NULL,
 issuer_name name NOT NULL, issuer_oid oid NOT NULL, accepted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY (tenant_id,grant_id), UNIQUE (tenant_id,job_id),
 FOREIGN KEY (tenant_id,grant_id) REFERENCES vector_index.grants(tenant_id,id),
 FOREIGN KEY (tenant_id,job_id,grant_id) REFERENCES vector_index.jobs(tenant_id,id,grant_id)
);
REVOKE ALL ON vector_index.admission FROM PUBLIC;
CREATE TRIGGER protect_admission_row BEFORE UPDATE OR DELETE ON vector_index.admission
 FOR EACH ROW EXECUTE FUNCTION vector_index.protect_grants();
CREATE TRIGGER protect_admission_truncate BEFORE TRUNCATE ON vector_index.admission
 FOR EACH STATEMENT EXECUTE FUNCTION vector_index.protect_grants();
ALTER TABLE vector_index.admission ENABLE ALWAYS TRIGGER protect_admission_row;
ALTER TABLE vector_index.admission ENABLE ALWAYS TRIGGER protect_admission_truncate;
GRANT USAGE, CREATE ON SCHEMA vector_index TO agent_vector_owner;
GRANT USAGE ON SCHEMA public, index_auth_grant, upload_recovery TO agent_vector_owner;
GRANT SELECT ON index_auth_grant.accepted TO agent_vector_owner;
GRANT SELECT ON public.users,public.sessions,public.tenants,public.memberships,public.documents,
 public.document_user_acl,public.document_versions,public.document_storage_keys,upload_recovery.attempts,
 public.document_index_jobs TO agent_vector_owner;
GRANT UPDATE (id) ON public.users,public.sessions,public.tenants,public.documents,public.document_versions,
 public.document_index_jobs,upload_recovery.attempts TO agent_vector_owner;
GRANT UPDATE (tenant_id) ON public.memberships TO agent_vector_owner;
GRANT UPDATE (document_id) ON public.document_user_acl TO agent_vector_owner;
GRANT UPDATE (storage_key) ON public.document_storage_keys TO agent_vector_owner;
GRANT SELECT,INSERT ON vector_index.grants,vector_index.jobs,vector_index.admission TO agent_vector_owner;
GRANT UPDATE (id) ON vector_index.jobs TO agent_vector_owner;

-- 僅供 definer 封裝呼叫，全部讀取都以共同鎖序約束撤權及來源變更。
CREATE FUNCTION vector_index.accept_internal(t uuid, actor uuid, sess uuid, source_job uuid,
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
        OR has_any_column_privilege(r.oid,'vector_index.grants','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.jobs','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'vector_index.admission','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'public.document_chunks','SELECT,INSERT,UPDATE,REFERENCES')
        OR has_any_column_privilege(r.oid,'public.document_storage_keys','SELECT,INSERT,UPDATE,REFERENCES')))
    OR has_any_column_privilege(session_user,'public.document_chunks','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'public.document_storage_keys','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_schema_privilege(session_user,'vector_index','CREATE')
    OR has_table_privilege(session_user,'vector_index.grants','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_table_privilege(session_user,'vector_index.jobs','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_table_privilege(session_user,'vector_index.admission','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_any_column_privilege(session_user,'vector_index.grants','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'vector_index.jobs','SELECT,INSERT,UPDATE,REFERENCES')
    OR has_any_column_privilege(session_user,'vector_index.admission','SELECT,INSERT,UPDATE,REFERENCES') THEN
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
 -- INSERT 的唯一索引與外鍵也可能等待；等待結束後才判定 session 期限。
 now_at := clock_timestamp();
 IF request_kind='rebuild' AND expiry<=now_at THEN RAISE EXCEPTION '向量接受來源不可用' USING ERRCODE='42501'; END IF;
 RETURN QUERY SELECT new_grant,new_job,'accepted'::text,'pending'::text;
END $$;

CREATE FUNCTION vector_index.accept_initial(t uuid,source_job uuid,model_hash text,request_key uuid)
RETURNS TABLE (grant_id uuid,job_id uuid,outcome text,job_status text)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
 SELECT * FROM vector_index.accept_internal(t,NULL,NULL,source_job,model_hash,request_key,'initial') $$;
CREATE FUNCTION vector_index.accept_rebuild(t uuid,actor uuid,session_id uuid,source_job uuid,model_hash text,request_key uuid)
RETURNS TABLE (grant_id uuid,job_id uuid,outcome text,job_status text)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
 SELECT * FROM vector_index.accept_internal(t,actor,session_id,source_job,model_hash,request_key,'rebuild') $$;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA vector_index FROM PUBLIC,agent_runtime;
ALTER FUNCTION vector_index.accept_internal(uuid,uuid,uuid,uuid,text,uuid,text) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.accept_initial(uuid,uuid,text,uuid) OWNER TO agent_vector_owner;
ALTER FUNCTION vector_index.accept_rebuild(uuid,uuid,uuid,uuid,text,uuid) OWNER TO agent_vector_owner;
REVOKE CREATE ON SCHEMA vector_index FROM agent_vector_owner;
GRANT USAGE ON SCHEMA vector_index TO agent_runtime;
GRANT EXECUTE ON FUNCTION vector_index.accept_initial(uuid,uuid,text,uuid),
 vector_index.accept_rebuild(uuid,uuid,uuid,uuid,text,uuid) TO agent_runtime;
