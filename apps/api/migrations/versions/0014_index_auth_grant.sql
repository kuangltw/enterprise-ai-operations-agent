-- 正式 Migration：建立不可變索引入隊授權（index_auth_grant.accepted）與受控 upload_recovery.finish；必須於維護窗口執行。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.users, public.sessions, public.tenants, public.memberships,
  public.documents, public.document_user_acl, public.document_versions,
  public.document_storage_keys, upload_recovery.attempts, public.document_index_jobs
  IN ACCESS EXCLUSIVE MODE NOWAIT;
DO $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname=current_user)
     OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole=current_user::regrole)
     OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.backend_type='client backend'
       AND a.usesysid IS DISTINCT FROM current_user::regrole)
     OR EXISTS (SELECT FROM pg_class WHERE oid IN ('public.users'::regclass, 'public.sessions'::regclass,
       'public.tenants'::regclass, 'public.memberships'::regclass, 'public.documents'::regclass,
       'public.document_user_acl'::regclass, 'public.document_versions'::regclass,
       'public.document_storage_keys'::regclass, 'upload_recovery.attempts'::regclass,
       'public.document_index_jobs'::regclass) AND (relowner <> current_user::regrole OR relrowsecurity OR relforcerowsecurity))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.oid<>current_user::regrole AND
       (pg_has_role(r.oid,current_user::regrole,'MEMBER') OR pg_has_role(r.oid,current_user::regrole,'SET')))
     OR NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid='upload_recovery.finish(uuid,uuid,uuid,uuid,uuid,uuid,uuid,boolean)'::regprocedure
       AND p.proowner='agent_upload_owner'::regrole AND p.prosecdef)
     OR NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid='index_auth_epoch.assign_epoch()'::regprocedure
       AND p.proowner='agent_auth_epoch_owner'::regrole AND p.prosecdef
       AND p.proconfig=ARRAY['search_path=pg_catalog, pg_temp']
       AND encode(sha256(convert_to(p.prosrc,'UTF8')),'hex')=
         'de9b4f699e48e9949714f86f72b2187a86430c4d6137d3aebd06cffee8edfd9c')
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname IN ('agent_upload_owner','agent_auth_epoch_owner')
       AND (r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname NOT IN ('agent_upload_owner','agent_auth_epoch_owner')
       AND r.oid<>current_user::regrole
       AND (r.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid=r.oid))
       AND (pg_has_role(r.oid,'agent_upload_owner'::regrole,'MEMBER') OR
            pg_has_role(r.oid,'agent_auth_epoch_owner'::regrole,'MEMBER')))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname NOT IN ('agent_upload_owner','agent_auth_epoch_owner')
       AND pg_has_role('agent_upload_owner'::regrole,r.oid,'MEMBER'))
     OR pg_has_role('agent_upload_owner','agent_auth_epoch_owner','MEMBER')
     OR EXISTS (SELECT FROM unnest(ARRAY['public.users'::regclass,'public.tenants'::regclass,
       'public.memberships'::regclass,'public.documents'::regclass,'public.document_user_acl'::regclass]) src(oid)
       WHERE NOT EXISTS (SELECT FROM pg_trigger tr WHERE tr.tgrelid=src.oid AND NOT tr.tgisinternal
         AND tr.tgname='auth_epoch_assign' AND tr.tgfoid='index_auth_epoch.assign_epoch()'::regprocedure
         AND tr.tgenabled='A' AND tr.tgtype=23 AND tr.tgnargs=0 AND tr.tgqual IS NULL
         AND tr.tgattr::text='') OR NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid=src.oid
           AND a.attname='auth_epoch' AND a.attnotnull AND a.atttypid='bigint'::regtype AND NOT a.attisdropped))
     OR EXISTS (SELECT FROM pg_trigger tr WHERE tr.tgrelid IN ('public.users'::regclass,'public.tenants'::regclass,
       'public.memberships'::regclass,'public.documents'::regclass,'public.document_user_acl'::regclass)
       AND ((tr.tgisinternal AND tr.tgenabled<>'O') OR (NOT tr.tgisinternal AND NOT (
         (tr.tgname='auth_epoch_assign' AND tr.tgfoid='index_auth_epoch.assign_epoch()'::regprocedure AND tr.tgenabled='A') OR
         (tr.tgrelid='public.documents'::regclass AND tr.tgname='guard_managed_publication'
           AND tr.tgfoid='upload_recovery.guard_publication()'::regprocedure AND tr.tgenabled='O')))))
     OR NOT EXISTS (SELECT FROM pg_class c JOIN pg_sequence s ON s.seqrelid=c.oid
       WHERE c.oid='index_auth_epoch.values_seq'::regclass AND c.relowner='agent_auth_epoch_owner'::regrole
       AND s.seqincrement=1 AND s.seqcache=1 AND NOT s.seqcycle)
     OR (SELECT relowner FROM pg_class WHERE oid='index_auth_epoch.history'::regclass) <> current_user::regrole
     OR EXISTS (SELECT FROM pg_roles login_role JOIN pg_roles effective_role ON
       (effective_role.oid=login_role.oid OR pg_has_role(login_role.oid,effective_role.oid,'MEMBER'))
       WHERE (login_role.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid=login_role.oid))
       AND login_role.oid<>current_user::regrole AND
         (has_parameter_privilege(effective_role.oid,'session_replication_role','SET,ALTER SYSTEM') OR
          has_schema_privilege(effective_role.oid,'public','CREATE') OR EXISTS (
            SELECT FROM pg_class src WHERE src.oid IN ('public.users'::regclass,'public.tenants'::regclass,
              'public.memberships'::regclass,'public.documents'::regclass,'public.document_user_acl'::regclass)
            AND has_table_privilege(effective_role.oid,src.oid,'TRIGGER,TRUNCATE')) OR
          has_table_privilege(effective_role.oid,'index_auth_epoch.history','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') OR
          has_any_column_privilege(effective_role.oid,'index_auth_epoch.history','INSERT,UPDATE') OR
          has_sequence_privilege(effective_role.oid,'index_auth_epoch.values_seq','USAGE,UPDATE'))) THEN
    RAISE EXCEPTION '索引 grant 原型的隔離、擁有者或既有契約不符合條件';
  END IF;
END $$;

ALTER TABLE public.document_index_jobs ADD CONSTRAINT uq_index_job_grant_identity
  UNIQUE (id, tenant_id, document_version_id);
ALTER TABLE upload_recovery.attempts ADD CONSTRAINT uq_upload_attempt_grant_identity
  UNIQUE (id, tenant_id, document_id, version_id, actor_id, generation, storage_key);

CREATE SCHEMA index_auth_grant;
REVOKE ALL ON SCHEMA index_auth_grant FROM PUBLIC, agent_runtime;
GRANT USAGE ON SCHEMA index_auth_grant TO agent_upload_owner;
CREATE TABLE index_auth_grant.accepted (
  job_id uuid PRIMARY KEY,
  namespace text NOT NULL CHECK (namespace = 'documents'),
  tenant_id uuid NOT NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  actor_id uuid NOT NULL,
  attempt_id uuid NOT NULL,
  generation uuid NOT NULL,
  storage_key text NOT NULL,
  user_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  tenant_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  membership_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  document_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  acl_epoch bigint NOT NULL REFERENCES index_auth_epoch.history(value),
  FOREIGN KEY (job_id, tenant_id, version_id)
    REFERENCES public.document_index_jobs(id, tenant_id, document_version_id) ON DELETE RESTRICT,
  FOREIGN KEY (attempt_id, tenant_id, document_id, version_id, actor_id, generation, storage_key)
    REFERENCES upload_recovery.attempts(id, tenant_id, document_id, version_id, actor_id, generation, storage_key)
    ON DELETE RESTRICT,
  FOREIGN KEY (namespace, storage_key, tenant_id, document_id, version_id, generation)
    REFERENCES public.document_storage_keys(namespace, storage_key, tenant_id, document_id, document_version_id, generation)
    ON DELETE RESTRICT
);
REVOKE ALL ON index_auth_grant.accepted FROM PUBLIC, agent_runtime;
GRANT SELECT, INSERT ON index_auth_grant.accepted TO agent_upload_owner;

-- 不以 membership/ACL FK 綁定存活性；撤權可刪除原列，但快照永不跟著消失或改寫。
CREATE FUNCTION index_auth_grant.protect_accepted() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  RAISE EXCEPTION '已接受的索引授權快照不可更改或刪除';
END $$;
REVOKE ALL ON FUNCTION index_auth_grant.protect_accepted() FROM PUBLIC, agent_runtime;
CREATE TRIGGER protect_accepted_row BEFORE UPDATE OR DELETE ON index_auth_grant.accepted
  FOR EACH ROW EXECUTE FUNCTION index_auth_grant.protect_accepted();
CREATE TRIGGER protect_accepted_truncate BEFORE TRUNCATE ON index_auth_grant.accepted
  FOR EACH STATEMENT EXECUTE FUNCTION index_auth_grant.protect_accepted();
ALTER TABLE index_auth_grant.accepted ENABLE ALWAYS TRIGGER protect_accepted_row;
ALTER TABLE index_auth_grant.accepted ENABLE ALWAYS TRIGGER protect_accepted_truncate;

-- 取代函式本體，不變更已發布的 0012 migration。只在同交易完成授權快照。
CREATE OR REPLACE FUNCTION upload_recovery.finish(
  t uuid, u uuid, s uuid, request_id uuid, ver uuid, gen uuid, token uuid, verified boolean
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
DECLARE
  target public.document_versions;
  current_attempt upload_recovery.attempts;
  job uuid;
  e_user bigint; e_tenant bigint; e_membership bigint; e_document bigint; e_acl bigint;
BEGIN
  PERFORM upload_recovery.lock_request(t, u, s, request_id);
  target := upload_recovery.lock_version(t, u, request_id);
  IF target.id IS NULL OR target.id IS DISTINCT FROM ver OR target.storage_generation IS DISTINCT FROM gen
     OR verified IS NULL THEN RAISE SQLSTATE 'P1202'; END IF;
  IF NOT target.recovery_managed THEN
    IF NOT EXISTS (SELECT FROM public.sessions WHERE id=s AND user_id=u AND revoked_at IS NULL
                   AND expires_at>clock_timestamp()) THEN RAISE SQLSTATE 'P1201'; END IF;
    IF token IS NULL AND verified AND target.storage_status='stored' AND EXISTS (
      SELECT FROM public.document_index_jobs WHERE (tenant_id,document_version_id)=(t,ver)
    ) THEN RETURN; END IF;
    RAISE SQLSTATE 'P1203';
  END IF;
  SELECT * INTO current_attempt FROM upload_recovery.attempts
    WHERE id=token AND (tenant_id,document_id,version_id,generation,actor_id,storage_key)
      = (t,target.document_id,ver,gen,u,target.active_storage_key) FOR UPDATE;
  IF NOT FOUND OR current_attempt.state='waiting_fence' THEN RAISE SQLSTATE 'P1202'; END IF;
  IF current_attempt.state='stored' THEN
    IF NOT EXISTS (SELECT FROM public.sessions WHERE id=s AND user_id=u AND revoked_at IS NULL
                   AND expires_at>clock_timestamp()) THEN RAISE SQLSTATE 'P1201'; END IF;
    IF NOT verified THEN RAISE SQLSTATE 'P1203'; END IF;
    -- 舊 stored 工作缺 grant 時維持隔離；重播絕不產生或刷新快照。
    RETURN;
  END IF;
  IF verified THEN
    SELECT auth_epoch INTO STRICT e_user FROM public.users WHERE id=u AND status='active';
    SELECT auth_epoch INTO STRICT e_tenant FROM public.tenants WHERE id=t AND status='active';
    SELECT auth_epoch INTO STRICT e_membership FROM public.memberships
      WHERE (tenant_id,user_id)=(t,u) AND role IN ('admin','manager','staff');
    SELECT auth_epoch INTO STRICT e_document FROM public.documents
      WHERE (tenant_id,id,owner_id,status)=(t,target.document_id,u,'active');
    SELECT auth_epoch INTO STRICT e_acl FROM public.document_user_acl
      WHERE (tenant_id,document_id,user_id)=(t,target.document_id,u);
    UPDATE upload_recovery.attempts SET state='stored' WHERE id=token;
    UPDATE public.document_versions SET storage_status='stored'
      WHERE (tenant_id,id,storage_generation)=(t,ver,gen);
    INSERT INTO public.document_index_jobs(tenant_id,document_version_id) VALUES (t,ver) RETURNING id INTO job;
    INSERT INTO index_auth_grant.accepted(job_id,namespace,tenant_id,document_id,version_id,actor_id,
      attempt_id,generation,storage_key,user_epoch,tenant_epoch,membership_epoch,document_epoch,acl_epoch)
      VALUES(job,'documents',t,target.document_id,ver,u,token,gen,target.active_storage_key,
        e_user,e_tenant,e_membership,e_document,e_acl);
  ELSE
    UPDATE upload_recovery.attempts SET state='uncertain' WHERE id=token;
    UPDATE public.document_versions SET storage_status='failed'
      WHERE (tenant_id,id,storage_generation)=(t,ver,gen);
  END IF;
  -- 所有可能的列鎖／FK 等待後再以真實時鐘檢查；撤銷與 Session 列鎖序列化。
  IF NOT EXISTS (SELECT FROM public.sessions WHERE id=s AND user_id=u AND revoked_at IS NULL
                 AND expires_at>clock_timestamp()) THEN RAISE SQLSTATE 'P1201'; END IF;
END $body$;

-- 再核對實際物件 ACL；ACL 白名單不等於允許特權管理者或部署後修改。
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) a
    WHERE n.nspname IN ('index_auth_epoch','index_auth_grant') AND a.grantee<>n.nspowner
      AND NOT (NOT a.is_grantable AND a.grantor=n.nspowner AND a.privilege_type='USAGE' AND
        ((n.nspname='index_auth_epoch' AND a.grantee='agent_auth_epoch_owner'::regrole) OR
         (n.nspname='index_auth_grant' AND a.grantee='agent_upload_owner'::regrole))))
    OR EXISTS (SELECT FROM pg_class c, LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) a
      WHERE c.oid IN ('index_auth_epoch.history'::regclass,'index_auth_grant.accepted'::regclass)
      AND a.grantee<>c.relowner AND NOT (NOT a.is_grantable AND a.grantor=c.relowner AND
        ((c.oid='index_auth_epoch.history'::regclass AND a.grantee='agent_auth_epoch_owner'::regrole
          AND a.privilege_type='INSERT') OR
         (c.oid='index_auth_grant.accepted'::regclass AND a.grantee='agent_upload_owner'::regrole
          AND a.privilege_type IN ('SELECT','INSERT')))))
    OR EXISTS (SELECT FROM pg_attribute col JOIN pg_class c ON c.oid=col.attrelid,
      LATERAL aclexplode(col.attacl) a WHERE c.oid IN ('index_auth_epoch.history'::regclass,'index_auth_grant.accepted'::regclass)
      AND a.grantee<>c.relowner)
    OR EXISTS (SELECT FROM pg_class c, LATERAL aclexplode(COALESCE(c.relacl,acldefault('S',c.relowner))) a
      WHERE c.oid='index_auth_epoch.values_seq'::regclass AND a.grantee<>c.relowner)
    OR EXISTS (SELECT FROM pg_proc p, LATERAL aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
      WHERE p.oid IN ('index_auth_epoch.assign_epoch()'::regprocedure,'index_auth_grant.protect_accepted()'::regprocedure,
        'upload_recovery.finish(uuid,uuid,uuid,uuid,uuid,uuid,uuid,boolean)'::regprocedure)
      AND a.grantee<>p.proowner AND NOT (p.oid='upload_recovery.finish(uuid,uuid,uuid,uuid,uuid,uuid,uuid,boolean)'::regprocedure
        AND a.grantee='agent_runtime'::regrole AND a.grantor=p.proowner AND a.privilege_type='EXECUTE' AND NOT a.is_grantable))
    OR EXISTS (SELECT FROM pg_roles l JOIN pg_roles e ON (e.oid=l.oid OR pg_has_role(l.oid,e.oid,'MEMBER'))
      WHERE l.oid<>current_user::regrole AND
        (l.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid=l.oid)) AND
        (has_table_privilege(e.oid,'index_auth_grant.accepted','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR
         has_any_column_privilege(e.oid,'index_auth_grant.accepted','SELECT,INSERT,UPDATE,REFERENCES') OR
         has_schema_privilege(e.oid,'index_auth_grant','CREATE'))) THEN
    RAISE EXCEPTION '索引 grant 或 epoch 實際權限超出白名單';
  END IF;
END $$;
