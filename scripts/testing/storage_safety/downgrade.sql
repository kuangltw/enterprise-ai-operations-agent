-- 以單一 DO 區塊在 autocommit 下維持鎖定與檢查的原子性；keys 非空時拒絕降版。
-- 僅允許移除此一次性證明 Schema。
DO $$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'downgrade requires a fresh READ COMMITTED transaction'
            USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(740101, 0);
    LOCK TABLE storage_proof.keys IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM storage_proof.keys) THEN
        RAISE EXCEPTION 'registry identity exists, downgrade refused' USING ERRCODE = '55000';
    END IF;
    DROP SCHEMA storage_proof CASCADE;
END
$$;
