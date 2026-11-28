-- 正式 Migration：以完整租約身分限制索引工作自動取消；必須於維護窗口執行。
-- 必須在維護窗口排空其他客戶端，避免舊 Broker 持有舊能力或與 DDL 並行。
SET LOCAL search_path = pg_catalog, public, pg_temp;
-- 必須先限制 advisory lock；後續的 NOWAIT 不能約束前一個鎖的等待時間。
SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '5000ms';
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE index_worker.broker_login_identities, index_worker.broker_bindings,
  index_auth_grant.accepted, public.users, public.sessions, public.tenants,
  public.memberships, public.documents, public.document_user_acl,
  public.document_versions, public.document_storage_keys, upload_recovery.attempts,
  public.document_index_jobs, index_worker.stage_permits, public.document_chunks,
  index_auth_epoch.history IN ACCESS EXCLUSIVE MODE NOWAIT;

DO $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     OR EXISTS (SELECT FROM pg_prepared_xacts)
     OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.backend_type = 'client backend'
       AND a.pid <> pg_backend_pid())
     OR EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'index_worker' AND p.proname = 'cancel_lease')
     -- 新函式由 current_user 建立。任何自訂 function default ACL 均先拒絕，
     -- 防止由第三方角色繼承意外 EXECUTE；不是只撤銷已知角色即可證明安全。
     OR /* DEFAULT_ACL_COMPONENT_BEGIN */ EXISTS (SELECT FROM pg_default_acl d
       WHERE d.defaclrole = current_user::regrole AND d.defaclobjtype = 'f'
          AND d.defaclnamespace IN (0, 'index_worker'::regnamespace)) /* DEFAULT_ACL_COMPONENT_END */
     OR EXISTS (SELECT FROM pg_default_acl d
       WHERE d.defaclrole = current_user::regrole
          OR (d.defaclrole = 'agent_index_owner'::regrole AND d.defaclobjtype = 'f'
              AND d.defaclnamespace IN (0, 'index_worker'::regnamespace)))
     -- 1) 不可登入核心角色屬性與禁止核心 NOLOGIN 角色任何相互繼承/SET
     OR EXISTS (SELECT FROM pg_roles r WHERE r.rolname IN (
       'agent_index_owner', 'agent_index_runtime', 'agent_index_broker', 'agent_index_writer',
       'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_runtime')
       AND (r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls))
     OR EXISTS (SELECT FROM pg_roles r JOIN pg_roles target ON target.oid <> r.oid
       WHERE r.rolname IN (
         'agent_index_owner', 'agent_index_runtime', 'agent_index_broker', 'agent_index_writer',
         'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_runtime')
         AND (pg_has_role(r.oid, target.oid, 'MEMBER') OR pg_has_role(r.oid, target.oid, 'SET')))
     -- 2) 雙向角色閉包：任何角色不得反向繼承高權限 NOLOGIN 或 current_user；
     --    僅直接登記於 broker_login_identities 的活躍 LOGIN（INHERIT TRUE, SET FALSE, ADMIN FALSE 且無他角與轉授）可持有 broker/writer。
     OR EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole
       AND (pg_has_role(r.oid, current_user::regrole, 'MEMBER')
         OR pg_has_role(r.oid, current_user::regrole, 'SET')))
     OR EXISTS (SELECT FROM pg_roles r JOIN pg_roles target ON target.oid <> r.oid
       WHERE target.rolname IN ('agent_index_owner', 'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_index_runtime')
         AND r.oid <> current_user::regrole
         AND (pg_has_role(r.oid, target.oid, 'MEMBER')
           OR pg_has_role(r.oid, target.oid, 'SET')
           OR pg_has_role(r.oid, target.oid, 'USAGE')))
     OR EXISTS (
       SELECT FROM pg_roles r JOIN pg_roles target ON target.oid <> r.oid
       WHERE target.rolname IN ('agent_index_broker', 'agent_index_writer')
         AND r.oid <> current_user::regrole
         AND (pg_has_role(r.oid, target.oid, 'MEMBER')
           OR pg_has_role(r.oid, target.oid, 'SET')
           OR pg_has_role(r.oid, target.oid, 'USAGE'))
         AND NOT (
           r.rolcanlogin
           AND NOT r.rolsuper AND NOT r.rolcreaterole AND NOT r.rolcreatedb
           AND NOT r.rolreplication AND NOT r.rolbypassrls
           AND EXISTS (
             SELECT FROM pg_auth_members m
             WHERE m.member = r.oid AND m.roleid = target.oid
               AND m.inherit_option AND NOT m.set_option AND NOT m.admin_option
           )
           AND NOT EXISTS (
             SELECT FROM pg_auth_members m_bad
             WHERE m_bad.member = r.oid
               AND (m_bad.roleid <> target.oid OR NOT m_bad.inherit_option OR m_bad.set_option OR m_bad.admin_option)
           )
           AND NOT EXISTS (
             SELECT FROM pg_auth_members m_in
             WHERE m_in.roleid = r.oid
           )
           AND EXISTS (
             SELECT FROM index_worker.broker_login_identities bli
             WHERE bli.login_name = r.rolname AND bli.login_oid = r.oid
               AND ((target.rolname = 'agent_index_broker' AND bli.purpose = 'index_broker')
                 OR (target.rolname = 'agent_index_writer' AND bli.purpose = 'index_writer'))
           )
         )
     )
     -- 3) 登入角色及群組角色不得具備敏感表/欄/序列/函式之直接或越權權限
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
           OR (
             NOT EXISTS (
               SELECT FROM index_worker.broker_login_identities bli
               WHERE bli.login_name = login_role.rolname AND bli.login_oid = login_role.oid
             )
             AND EXISTS (
               SELECT FROM pg_proc f JOIN pg_namespace n ON n.oid = f.pronamespace
               WHERE n.nspname = 'index_worker'
                 AND has_function_privilege(effective_role.oid, f.oid, 'EXECUTE')
             )
           )
         )
     )
     -- 4) Schema / 表 / 欄 / 序列 Owner、RLS 與 ACL 白名單
     OR EXISTS (
       SELECT FROM pg_namespace n WHERE n.nspname IN ('index_worker', 'index_auth_grant', 'index_auth_epoch')
         AND n.nspowner <> current_user::regrole
     )
     OR EXISTS (
       SELECT FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
       WHERE n.nspname = 'public' AND a.grantee <> n.nspowner AND a.privilege_type = 'CREATE'
     )
     OR has_schema_privilege('agent_index_owner', 'index_worker', 'CREATE')
     OR EXISTS (
       SELECT FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
       WHERE n.nspname = 'index_auth_epoch' AND a.grantee <> n.nspowner
         AND NOT (a.grantor = n.nspowner AND NOT a.is_grantable AND a.privilege_type = 'USAGE'
           AND a.grantee = 'agent_auth_epoch_owner'::regrole)
     )
     OR EXISTS (
       SELECT FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
       WHERE n.nspname = 'index_worker' AND a.grantee <> n.nspowner
         AND NOT (a.grantor = n.nspowner AND NOT a.is_grantable AND a.privilege_type = 'USAGE'
           AND a.grantee IN ('agent_index_owner'::regrole, 'agent_index_broker'::regrole, 'agent_index_writer'::regrole))
     )
     OR EXISTS (
       SELECT FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
       WHERE n.nspname = 'index_auth_grant' AND a.grantee <> n.nspowner
         AND NOT (a.grantor = n.nspowner AND NOT a.is_grantable AND a.privilege_type = 'USAGE'
           AND a.grantee IN ('agent_upload_owner'::regrole, 'agent_index_owner'::regrole))
     )
     OR EXISTS (
       SELECT FROM pg_class WHERE oid IN (
         'public.users'::regclass, 'public.sessions'::regclass, 'public.tenants'::regclass,
         'public.memberships'::regclass, 'public.documents'::regclass, 'public.document_user_acl'::regclass,
         'public.document_versions'::regclass, 'public.document_storage_keys'::regclass,
         'upload_recovery.attempts'::regclass, 'public.document_index_jobs'::regclass,
         'public.document_chunks'::regclass, 'index_auth_grant.accepted'::regclass,
         'index_auth_epoch.history'::regclass, 'index_auth_epoch.values_seq'::regclass,
         'index_worker.broker_bindings'::regclass, 'index_worker.broker_login_identities'::regclass,
         'index_worker.stage_permits'::regclass)
       AND ((oid <> 'index_auth_epoch.values_seq'::regclass AND relowner <> current_user::regrole)
         OR (oid = 'index_auth_epoch.values_seq'::regclass AND relowner <> 'agent_auth_epoch_owner'::regrole)
         OR relrowsecurity OR relforcerowsecurity)
     )
     OR EXISTS (
       SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
         LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
       WHERE ((n.nspname = 'index_worker' AND c.relname IN ('broker_bindings', 'broker_login_identities', 'stage_permits'))
          OR (n.nspname = 'public' AND c.relname IN ('document_chunks', 'document_index_jobs'))
          OR (n.nspname = 'index_auth_grant' AND c.relname = 'accepted')
          OR (n.nspname = 'index_auth_epoch' AND c.relname IN ('history', 'values_seq')))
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
               AND a.grantee = 'agent_index_owner'::regrole AND a.privilege_type = 'SELECT') OR
             (n.nspname = 'index_auth_epoch' AND c.relname = 'history'
               AND a.grantee = 'agent_auth_epoch_owner'::regrole AND a.privilege_type = 'INSERT')))
     )
     OR EXISTS (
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
     )
     -- 5) 保護觸發器、上游函式與約束檢查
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
       AND tr.tgfoid = 'index_auth_grant.protect_accepted()'::regprocedure AND tr.tgenabled = 'A') <> 2
     OR EXISTS (SELECT FROM pg_trigger tr WHERE tr.tgrelid = 'index_auth_grant.accepted'::regclass
       AND NOT tr.tgisinternal AND NOT (
         tr.tgname IN ('protect_accepted_row', 'protect_accepted_truncate')
         AND tr.tgfoid = 'index_auth_grant.protect_accepted()'::regprocedure AND tr.tgenabled = 'A'))
     OR (SELECT count(*) FROM pg_trigger tr WHERE tr.tgrelid = 'index_worker.broker_login_identities'::regclass
       AND NOT tr.tgisinternal AND tr.tgname IN ('protect_broker_login_identity', 'protect_broker_login_identities_truncate')
       AND tr.tgfoid = 'index_worker.protect_login_identity()'::regprocedure AND tr.tgenabled IN ('O', 'A')) <> 2
     OR (SELECT count(*) FROM pg_trigger tr WHERE tr.tgrelid = 'index_worker.broker_bindings'::regclass
       AND NOT tr.tgisinternal AND tr.tgname IN ('protect_broker_binding', 'protect_broker_bindings_truncate')
       AND tr.tgfoid = 'index_worker.protect_binding()'::regprocedure AND tr.tgenabled IN ('O', 'A')) <> 2
     OR (SELECT count(*) FROM pg_trigger tr WHERE tr.tgrelid = 'index_worker.stage_permits'::regclass
       AND NOT tr.tgisinternal AND tr.tgname IN ('protect_stage_permit_row', 'protect_stage_permits_truncate')
       AND tr.tgfoid = 'index_worker.protect_stage_permit()'::regprocedure AND tr.tgenabled IN ('O', 'A')) <> 2
     OR EXISTS (SELECT FROM pg_trigger tr WHERE tr.tgrelid IN (
       'index_worker.broker_login_identities'::regclass, 'index_worker.broker_bindings'::regclass,
       'index_worker.stage_permits'::regclass, 'public.document_index_jobs'::regclass,
       'public.document_chunks'::regclass)
       AND ((tr.tgisinternal AND tr.tgenabled <> 'O')
         OR (NOT tr.tgisinternal AND NOT (
           (tr.tgrelid = 'index_worker.broker_login_identities'::regclass AND tr.tgname IN ('protect_broker_login_identity', 'protect_broker_login_identities_truncate')
             AND tr.tgfoid = 'index_worker.protect_login_identity()'::regprocedure AND tr.tgenabled IN ('O', 'A')) OR
           (tr.tgrelid = 'index_worker.broker_bindings'::regclass AND tr.tgname IN ('protect_broker_binding', 'protect_broker_bindings_truncate')
             AND tr.tgfoid = 'index_worker.protect_binding()'::regprocedure AND tr.tgenabled IN ('O', 'A')) OR
           (tr.tgrelid = 'index_worker.stage_permits'::regclass AND tr.tgname IN ('protect_stage_permit_row', 'protect_stage_permits_truncate')
             AND tr.tgfoid = 'index_worker.protect_stage_permit()'::regprocedure AND tr.tgenabled IN ('O', 'A'))))))
     OR NOT EXISTS (SELECT FROM pg_constraint c WHERE c.conrelid = 'public.document_index_jobs'::regclass
       AND c.conname = 'ck_index_job_lease' AND c.convalidated)
     OR NOT EXISTS (SELECT FROM pg_constraint c WHERE c.conrelid = 'index_auth_grant.accepted'::regclass
       AND c.conname = 'uq_accepted_stage_permit_auth' AND c.convalidated)
     OR NOT EXISTS (SELECT FROM pg_class cl JOIN pg_index i ON i.indexrelid = cl.oid
       WHERE i.indrelid = 'index_worker.stage_permits'::regclass AND cl.relname = 'uq_active_stage_permit' AND i.indisvalid)
     OR (SELECT count(*) FROM pg_constraint c WHERE c.conrelid = 'index_worker.stage_permits'::regclass
       AND c.contype = 'c' AND c.convalidated) < 3
     OR (SELECT count(*) FROM pg_constraint c WHERE c.conrelid = 'index_worker.stage_permits'::regclass
       AND c.contype = 'f' AND c.convalidated) < 3
     OR (SELECT count(*) FROM pg_class cl JOIN pg_index i ON i.indexrelid = cl.oid
       WHERE i.indrelid = 'index_worker.broker_bindings'::regclass
         AND cl.relname IN ('uq_active_broker_login_name', 'uq_active_broker_login_oid') AND i.indisvalid) <> 2
     -- 6) 完整 index_worker 15 個函式之指紋、Owner、SECURITY DEFINER、search_path 與 ACL 白名單
     OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'index_worker') <> 15
     OR EXISTS (
       SELECT FROM (VALUES
         ('index_worker.broker_ready()', true, 'c93583c81061eb540521de54401e5749f0b66d00568965cb3ad4debe7ca9c130'),
         ('index_worker.cancel_job(uuid,text)', true, 'c2b7cc5dcd14397dc0e31e4c0d47dcbdb5a1fa8e07e9235c4beade479d5714fd'),
         ('index_worker.candidates()', true, 'ac250c4889d112b49874f4db709e6da243f1b1c216d0e4ab244596f11a10025f'),
         ('index_worker.claim(uuid)', true, 'c077d5396905ae7e488ae39df1f29d0e60de3104f52deb20724ace255000effa'),
         ('index_worker.compute_completion_hash(jsonb)', false, '5125b9cafc97df9740b1dc244f9aacd90a48d77b760d307b4e1664eaef9b39df'),
         ('index_worker.fail(uuid,uuid,uuid,text)', true, 'f3bd9b989994af793b0256f441b52b33fa6dbd929ae48de794fea63c15ad6f0b'),
         ('index_worker.finish(uuid,uuid,uuid,uuid,jsonb)', true, '5388967dbc4e12a06a669e347fe03026d9dfd96a146d5c87efd66ab8cbb17aea'),
         ('index_worker.issue_stage_permit(uuid,uuid,uuid,text,integer,uuid)', true, 'f5f974bae501858478daf9030151d820cfa7b5bacf9be39d3ef06ab70a876859'),
         ('index_worker.lock_source(uuid,uuid)', false, '973ee4c0553e72b0d14843f3765051bb52b4c17420233ff0cfbd8f90c07fd988'),
         ('index_worker.protect_binding()', false, '61bef5da06ae57fad9436f555d48180b7579418b2792b8680cad0ab97e8f994b'),
         ('index_worker.protect_login_identity()', false, 'a60e691b6a23e26465fa1bc57b87789df4429ae1d595e94093ebc18e7d8b3886'),
         ('index_worker.protect_stage_permit()', false, '5078186a6157583ec3046897bdcf5a5825450577c314f127217023d72f4f96d9'),
         ('index_worker.reconcile_completion(uuid,uuid,uuid,text)', true, '50b413bf5dbef9b52810f0c5a96a475011cc80944654e57c621614a169a3c1cf'),
         ('index_worker.renew_stage_permit(uuid,uuid,uuid,uuid,integer)', true, '5eb97d390dc941d840ecfb0774ca9ea02c745a31ec178700e7f2e1652dc75bf3'),
         ('index_worker.scope(text)', true, 'af9bd232eb3a0cb920f3975a8043334ccc71c5ec51a9ecfc5346a2885332368a')
       ) AS expected(sig, secdef, src_sha)
       WHERE NOT EXISTS (
         SELECT FROM pg_proc p
         WHERE p.oid = to_regprocedure(expected.sig)
           AND p.proowner = 'agent_index_owner'::regrole
           AND p.prosecdef = expected.secdef
           AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
           AND encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') = expected.src_sha
       )
     )
     OR EXISTS (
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
     )
  THEN
    RAISE EXCEPTION '索引取消遷移前置條件或 0015 契約不符';
  END IF;
END $$;

CREATE FUNCTION index_worker.cancel_lease(j uuid, tok uuid, gen uuid, binding uuid, reason text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  sc record;
  work public.document_index_jobs;
BEGIN
  SET LOCAL lock_timeout = '2000ms';
  SET LOCAL statement_timeout = '5000ms';
  IF reason IS NULL OR reason NOT IN ('cancelled', 'authorization_revoked', 'watchdog_timeout') THEN
    RAISE EXCEPTION '取消原因無效' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO sc FROM index_worker.scope('index_broker');
  IF j IS NULL OR tok IS NULL OR gen IS NULL OR binding IS NULL
     OR sc.binding_id IS DISTINCT FROM binding THEN
    RETURN false;
  END IF;
  SELECT * INTO work FROM public.document_index_jobs ij
    WHERE (ij.tenant_id, ij.id) = (sc.tenant_id, j) FOR UPDATE;
  -- 交易鎖下比較全部租約身分與不可變入隊授權；舊持有者不得取消其他持有者接手的工作。
  IF NOT FOUND OR work.status <> 'processing'
     OR work.lease_token IS DISTINCT FROM tok OR work.lease_generation IS DISTINCT FROM gen
     OR work.lease_binding_id IS DISTINCT FROM binding
     OR NOT EXISTS (
       SELECT FROM index_auth_grant.accepted ag
       WHERE ag.job_id = j AND ag.tenant_id = sc.tenant_id AND ag.generation = gen
     ) THEN
    RETURN false;
  END IF;
  UPDATE index_worker.stage_permits sp SET state = 'revoked'
    WHERE sp.tenant_id = sc.tenant_id AND sp.job_id = j AND sp.lease_token = tok
      AND sp.lease_generation = gen AND sp.binding_id = binding AND sp.state = 'active';
  UPDATE public.document_index_jobs SET status = 'failed', lease_token = NULL,
    lease_generation = NULL, lease_expires_at = NULL, lease_binding_id = NULL,
    error_code = reason, next_attempt_at = NULL
    WHERE id = j AND tenant_id = sc.tenant_id;
  RETURN true;
END $$;

ALTER FUNCTION index_worker.cancel_lease(uuid,uuid,uuid,uuid,text) OWNER TO agent_index_owner;
REVOKE ALL ON FUNCTION index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)
  FROM PUBLIC, agent_runtime, agent_index_runtime, agent_index_broker, agent_index_writer;
GRANT EXECUTE ON FUNCTION index_worker.cancel_lease(uuid,uuid,uuid,uuid,text) TO agent_index_broker;
-- 回收 agent_index_broker 對舊 cancel_job 的執行權限，強制改用綁定完整租約身分的 cancel_lease，避免租約易主後誤取消工作。
REVOKE ALL ON FUNCTION index_worker.cancel_job(uuid,text) FROM agent_index_broker;

DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_stat_activity a WHERE a.backend_type = 'client backend'
       AND a.pid <> pg_backend_pid())
     OR EXISTS (SELECT FROM pg_default_acl d
       WHERE d.defaclrole = current_user::regrole
          OR (d.defaclrole = 'agent_index_owner'::regrole AND d.defaclobjtype = 'f'
              AND d.defaclnamespace IN (0, 'index_worker'::regnamespace)))
     OR EXISTS (SELECT FROM pg_roles r JOIN pg_roles target ON target.oid <> r.oid
       WHERE r.rolname IN (
         'agent_index_owner', 'agent_index_runtime', 'agent_index_broker', 'agent_index_writer',
         'agent_upload_owner', 'agent_auth_epoch_owner', 'agent_runtime')
         AND (pg_has_role(r.oid, target.oid, 'MEMBER') OR pg_has_role(r.oid, target.oid, 'SET')))
     OR EXISTS (
       SELECT FROM pg_roles r JOIN pg_roles target ON target.oid <> r.oid
       WHERE target.rolname IN ('agent_index_broker', 'agent_index_writer')
         AND r.oid <> current_user::regrole
         AND (pg_has_role(r.oid, target.oid, 'MEMBER')
           OR pg_has_role(r.oid, target.oid, 'SET')
           OR pg_has_role(r.oid, target.oid, 'USAGE'))
         AND NOT (
           r.rolcanlogin AND NOT r.rolsuper AND NOT r.rolcreaterole AND NOT r.rolcreatedb
           AND NOT r.rolreplication AND NOT r.rolbypassrls
           AND EXISTS (
             SELECT FROM pg_auth_members m
             WHERE m.member = r.oid AND m.roleid = target.oid
               AND m.inherit_option AND NOT m.set_option AND NOT m.admin_option
           )
           AND NOT EXISTS (
             SELECT FROM pg_auth_members m_bad
             WHERE m_bad.member = r.oid
               AND (m_bad.roleid <> target.oid OR NOT m_bad.inherit_option OR m_bad.set_option OR m_bad.admin_option)
           )
           AND NOT EXISTS (SELECT FROM pg_auth_members m_in WHERE m_in.roleid = r.oid)
           AND EXISTS (
             SELECT FROM index_worker.broker_login_identities bli
             WHERE bli.login_name = r.rolname AND bli.login_oid = r.oid
               AND ((target.rolname = 'agent_index_broker' AND bli.purpose = 'index_broker')
                 OR (target.rolname = 'agent_index_writer' AND bli.purpose = 'index_writer'))
           )
         )
     )
     OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'index_worker') <> 16
     OR has_function_privilege('agent_index_broker', 'index_worker.cancel_job(uuid,text)', 'EXECUTE')
     OR NOT has_function_privilege('agent_index_broker', 'index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)', 'EXECUTE')
     OR has_function_privilege('agent_index_writer', 'index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)', 'EXECUTE')
     OR has_function_privilege('agent_runtime', 'index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)', 'EXECUTE')
     OR EXISTS (
       SELECT FROM pg_proc f JOIN pg_namespace n ON n.oid = f.pronamespace,
         LATERAL aclexplode(COALESCE(f.proacl, acldefault('f', f.proowner))) a
       WHERE n.nspname = 'index_worker' AND a.grantee <> f.proowner AND NOT (
         a.grantor = f.proowner AND NOT a.is_grantable AND a.privilege_type = 'EXECUTE' AND (
           a.grantee = 'agent_index_owner'::regrole OR
           (f.proname IN ('broker_ready', 'candidates', 'claim', 'issue_stage_permit',
                          'renew_stage_permit', 'fail', 'cancel_lease', 'reconcile_completion')
             AND a.grantee = 'agent_index_broker'::regrole) OR
           (f.proname IN ('finish', 'reconcile_completion')
             AND a.grantee = 'agent_index_writer'::regrole)))
     ) OR NOT EXISTS (
       SELECT FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
       WHERE p.oid = 'index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)'::regprocedure
         AND p.proowner = 'agent_index_owner'::regrole AND p.prosecdef
         AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
         AND p.prorettype = 'boolean'::regtype AND l.lanname = 'plpgsql'
     ) THEN
    RAISE EXCEPTION '索引取消遷移後權限不符';
  END IF;
END $$;
