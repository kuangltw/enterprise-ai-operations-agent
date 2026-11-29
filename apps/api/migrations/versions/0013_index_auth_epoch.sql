-- 正式 Migration：建立授權世代（auth_epoch）欄位、不可變歷史表與觸發器；必須於維護窗口由單一 superuser 連線執行。
-- 授權變更與 epoch 值在同一交易，rollback 不回捲 sequence。
SET LOCAL search_path = pg_catalog, public, pg_temp;
SELECT pg_advisory_xact_lock(1201201);
LOCK TABLE public.users, public.tenants, public.memberships, public.documents,
  public.document_user_acl IN SHARE ROW EXCLUSIVE MODE NOWAIT;
DO $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     OR current_setting('session_replication_role') <> 'origin'
     OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
     -- 角色回收或 NOLOGIN 不重設舊 session 的 replica 設定；安裝須先排空非管理連線。
     -- 此快照不能阻止之後的新連線；部署仍須在外部強制維護窗口。
     OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.backend_type = 'client backend'
       AND a.usesysid IS DISTINCT FROM current_user::regrole)
     OR EXISTS (SELECT FROM pg_default_acl WHERE defaclrole = current_user::regrole)
     OR EXISTS (SELECT FROM pg_class WHERE oid IN ('public.users'::regclass,
       'public.tenants'::regclass, 'public.memberships'::regclass, 'public.documents'::regclass,
       'public.document_user_acl'::regclass)
       AND (relowner <> current_user::regrole OR relrowsecurity OR relforcerowsecurity))
     OR EXISTS (SELECT FROM pg_roles r WHERE r.oid <> current_user::regrole AND
       (pg_has_role(r.oid, current_user::regrole, 'MEMBER') OR
        pg_has_role(r.oid, current_user::regrole, 'SET')))
     -- 超級使用者能看見所有 backend；NOLOGIN 仍可能留有舊連線。
     OR EXISTS (SELECT FROM pg_roles login_role JOIN pg_roles effective_role ON
       (effective_role.oid = login_role.oid OR pg_has_role(login_role.oid,effective_role.oid,'USAGE')
        OR pg_has_role(login_role.oid,effective_role.oid,'SET')
        OR pg_has_role(login_role.oid,effective_role.oid,'MEMBER'))
       WHERE login_role.oid <> current_user::regrole AND
         (login_role.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid=login_role.oid)) AND
         (has_parameter_privilege(effective_role.oid,'session_replication_role','SET,ALTER SYSTEM') OR
          has_schema_privilege(effective_role.oid,'public','CREATE') OR EXISTS (
           SELECT FROM pg_class source WHERE source.oid IN ('public.users'::regclass,
             'public.tenants'::regclass,'public.memberships'::regclass,'public.documents'::regclass,
             'public.document_user_acl'::regclass)
             AND has_table_privilege(effective_role.oid,source.oid,'TRIGGER,TRUNCATE'))))
     -- 允許 0012 已知且 owner 可信的 publication guard；其他使用者 trigger 一律拒絕。
     OR EXISTS (SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
       WHERE t.tgrelid IN ('public.users'::regclass,'public.tenants'::regclass,
         'public.memberships'::regclass,'public.documents'::regclass,'public.document_user_acl'::regclass)
       AND ((t.tgisinternal AND t.tgenabled <> 'O') OR (NOT t.tgisinternal AND NOT (
         t.tgrelid='public.documents'::regclass AND t.tgname='guard_managed_publication'
         AND t.tgfoid='upload_recovery.guard_publication()'::regprocedure
         AND p.proowner=current_user::regrole AND t.tgenabled='O' AND t.tgtype=19
         AND t.tgnargs=0 AND t.tgqual IS NULL AND t.tgattr::text =
           (SELECT attnum::text FROM pg_attribute WHERE attrelid=t.tgrelid AND attname='current_version'))))) THEN
    RAISE EXCEPTION 'epoch 原型的權限、資料列安全或隔離等級不符合條件';
  END IF;
END $$;

CREATE ROLE agent_auth_epoch_owner NOLOGIN NOSUPERUSER NOBYPASSRLS;
CREATE SCHEMA index_auth_epoch;
REVOKE ALL ON SCHEMA index_auth_epoch FROM PUBLIC, agent_runtime, agent_upload_owner;
GRANT USAGE, CREATE ON SCHEMA index_auth_epoch TO agent_auth_epoch_owner;

CREATE SEQUENCE index_auth_epoch.values_seq AS bigint MINVALUE 1 NO CYCLE CACHE 1;
ALTER SEQUENCE index_auth_epoch.values_seq OWNER TO agent_auth_epoch_owner;
REVOKE ALL ON SEQUENCE index_auth_epoch.values_seq FROM PUBLIC, agent_runtime, agent_upload_owner;
CREATE TABLE index_auth_epoch.history (
  value bigint PRIMARY KEY CHECK (value > 0)
);
REVOKE ALL ON index_auth_epoch.history FROM PUBLIC, agent_runtime, agent_upload_owner;
GRANT INSERT ON index_auth_epoch.history TO agent_auth_epoch_owner;

-- owner 無 LOGIN、無 UPDATE/DELETE/TRUNCATE；序列及 history 不暴露給服務角色。
CREATE FUNCTION index_auth_epoch.assign_epoch() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  NEW.auth_epoch := nextval('index_auth_epoch.values_seq'::regclass);
  INSERT INTO index_auth_epoch.history (value) VALUES (NEW.auth_epoch);
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION index_auth_epoch.assign_epoch() FROM PUBLIC, agent_runtime, agent_upload_owner;
ALTER FUNCTION index_auth_epoch.assign_epoch() OWNER TO agent_auth_epoch_owner;
REVOKE CREATE ON SCHEMA index_auth_epoch FROM agent_auth_epoch_owner;

-- 所有 UPDATE 均換代，寧可過度失效，也不遺漏尚未盤點的授權變更入口。
DO $$
DECLARE target text;
BEGIN
  FOREACH target IN ARRAY ARRAY['users', 'tenants', 'memberships', 'documents', 'document_user_acl'] LOOP
    EXECUTE format('ALTER TABLE public.%I ADD COLUMN auth_epoch bigint', target);
    EXECUTE format('CREATE TRIGGER auth_epoch_assign BEFORE INSERT OR UPDATE ON public.%I '
                   'FOR EACH ROW EXECUTE FUNCTION index_auth_epoch.assign_epoch()', target);
    EXECUTE format('ALTER TABLE public.%I ENABLE ALWAYS TRIGGER auth_epoch_assign', target);
    EXECUTE format('UPDATE public.%I SET auth_epoch = 0', target);
    EXECUTE format('ALTER TABLE public.%I ALTER COLUMN auth_epoch SET NOT NULL', target);
    EXECUTE format('ALTER TABLE public.%I ADD CONSTRAINT auth_epoch_positive CHECK (auth_epoch > 0)', target);
  END LOOP;
END $$;

-- 防範登入經預定義全域資料角色或繼承寫入 history／操控 sequence。
DO $$ BEGIN
  IF EXISTS (
    SELECT FROM pg_roles login_role JOIN pg_roles effective_role ON
      (effective_role.oid = login_role.oid OR pg_has_role(login_role.oid, effective_role.oid, 'USAGE')
       OR pg_has_role(login_role.oid, effective_role.oid, 'SET')
       OR pg_has_role(login_role.oid, effective_role.oid, 'MEMBER'))
    WHERE (login_role.rolcanlogin OR EXISTS (SELECT FROM pg_stat_activity a WHERE a.usesysid=login_role.oid))
      AND login_role.oid <> current_user::regrole AND
      (has_table_privilege(effective_role.oid, 'index_auth_epoch.history',
         'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') OR
       has_any_column_privilege(effective_role.oid, 'index_auth_epoch.history', 'INSERT,UPDATE') OR
       has_sequence_privilege(effective_role.oid, 'index_auth_epoch.values_seq', 'USAGE,UPDATE'))
  ) THEN
    RAISE EXCEPTION '登入角色可竄改 epoch 歷史或序列';
  END IF;
END $$;
