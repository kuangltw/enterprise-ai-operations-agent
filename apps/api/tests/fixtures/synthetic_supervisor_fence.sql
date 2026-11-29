-- 只由隔離測試載入。固定單一 scope，沒有執行資料操作的權限介面。
CREATE SCHEMA synthetic_supervisor;
REVOKE ALL ON SCHEMA synthetic_supervisor FROM PUBLIC;

CREATE TABLE synthetic_supervisor.intent (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    intent_id uuid NOT NULL,
    owner_epoch bigint NOT NULL CHECK (owner_epoch >= 0),
    revision bigint NOT NULL CHECK (revision >= 0),
    state text NOT NULL CHECK (state IN ('intent', 'create_pending', 'unknown'))
);
INSERT INTO synthetic_supervisor.intent (intent_id, owner_epoch, revision, state)
VALUES ('00000000-0000-0000-0000-000000000001', 0, 0, 'intent');

CREATE VIEW synthetic_supervisor.observation AS
SELECT intent_id, owner_epoch, revision, state
FROM synthetic_supervisor.intent;

-- true 只代表測試資料的狀態已在本交易更新。沒有外部操作或授權。
CREATE FUNCTION synthetic_supervisor.begin_create(
    expected_intent uuid, expected_epoch bigint, expected_revision bigint
) RETURNS boolean LANGUAGE sql SET search_path = pg_catalog AS $$
    WITH changed AS (
        UPDATE synthetic_supervisor.intent
        SET revision = revision + 1, state = 'create_pending'
        WHERE singleton AND intent_id = expected_intent
          AND owner_epoch = expected_epoch AND revision = expected_revision AND state = 'intent'
        RETURNING 1
    )
    SELECT EXISTS (SELECT FROM changed);
$$;

-- UNI scope 的單列同時持有 owner epoch 與 intent，避免兩列更新不一致。
-- unknown 為吸收態，即使新 owner 持有當前版本也不能再提交建立流程。
CREATE FUNCTION synthetic_supervisor.restart_scope(expected_epoch bigint)
RETURNS boolean LANGUAGE sql SET search_path = pg_catalog AS $$
    WITH changed AS (
        UPDATE synthetic_supervisor.intent
        SET owner_epoch = owner_epoch + 1, revision = revision + 1, state = 'unknown'
        WHERE singleton AND owner_epoch = expected_epoch AND state <> 'unknown'
        RETURNING 1
    )
    SELECT EXISTS (SELECT FROM changed);
$$;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA synthetic_supervisor FROM PUBLIC;
