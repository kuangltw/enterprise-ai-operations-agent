"""僅用無網路、tmpfs PostgreSQL 測試未接入的意圖草稿。"""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import time
import unittest
from uuid import uuid4


@unittest.skipUnless(os.environ.get("RUN_SUPERVISOR_DRAFT_TEST") == "1", "需要一次性 Docker PostgreSQL")
class SupervisorIntentDraftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.container = "m2-intent-test-" + uuid4().hex
        subprocess.run([
            "docker", "run", "-d", "--rm", "--name", cls.container,
            "--network", "none", "--tmpfs", "/var/lib/postgresql/data:rw,size=128m",
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "--pull=never", "postgres:16-alpine",
        ], check=True, stdout=subprocess.DEVNULL, timeout=30)
        cls.addClassCleanup(cls._cleanup)
        for _ in range(100):
            ready = subprocess.run(["docker", "exec", cls.container, "pg_isready", "-U", "postgres"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            if ready.returncode == 0:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("isolated PostgreSQL did not start")
        cls.sql("CREATE TABLE public.document_index_jobs (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, "
                "document_version_id uuid NOT NULL, UNIQUE (id, tenant_id, document_version_id));")
        draft = Path(__file__).resolve().parents[3] / "docs/development/drafts/m2-02/supervisor_intent.sql.draft"
        cls.sql(draft.read_text(encoding="utf-8"))

    @classmethod
    def _cleanup(cls):
        subprocess.run(["docker", "stop", "-t", "1", cls.container], check=True,
                       stdout=subprocess.DEVNULL, timeout=15)

    @classmethod
    def sql(cls, script):
        subprocess.run(["docker", "exec", "-i", cls.container, "psql", "-U", "postgres",
                        "-v", "ON_ERROR_STOP=1", "-q"], input=script, text=True,
                       check=True, capture_output=True, timeout=15)

    def test_unresolved_job_is_unique_and_identity_is_immutable(self):
        self.sql("""
        BEGIN;
        INSERT INTO public.document_index_jobs VALUES
          ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002',
           '00000000-0000-0000-0000-000000000003');
        INSERT INTO supervisor_intent_draft.intent (intent_id, job_id, tenant_id, version_id)
        VALUES ('00000000-0000-0000-0000-000000000004','00000000-0000-0000-0000-000000000001',
                '00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000003');
        DO $$ BEGIN
          BEGIN
            INSERT INTO supervisor_intent_draft.intent (intent_id, job_id, tenant_id, version_id)
            VALUES ('00000000-0000-0000-0000-000000000005','00000000-0000-0000-0000-000000000001',
                    '00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000003');
            RAISE EXCEPTION 'duplicate job allowed';
          EXCEPTION WHEN unique_violation THEN NULL; END;
          BEGIN
            UPDATE supervisor_intent_draft.intent SET tenant_id='00000000-0000-0000-0000-000000000006';
            RAISE EXCEPTION 'identity change allowed';
          EXCEPTION WHEN check_violation THEN NULL; END;
          BEGIN
            DELETE FROM supervisor_intent_draft.intent;
            RAISE EXCEPTION 'deletion allowed';
          EXCEPTION WHEN check_violation THEN NULL; END;
        END $$;
        ROLLBACK;
        """)

    def test_unknown_is_absorbing_and_wrong_tenant_rejected(self):
        self.sql("""
        BEGIN;
        INSERT INTO public.document_index_jobs VALUES
          ('10000000-0000-0000-0000-000000000001','10000000-0000-0000-0000-000000000002',
           '10000000-0000-0000-0000-000000000003');
        DO $$ BEGIN
          BEGIN
            INSERT INTO supervisor_intent_draft.intent (intent_id, job_id, tenant_id, version_id)
            VALUES ('10000000-0000-0000-0000-000000000004','10000000-0000-0000-0000-000000000001',
                    '10000000-0000-0000-0000-000000000005','10000000-0000-0000-0000-000000000003');
            RAISE EXCEPTION 'wrong tenant allowed';
          EXCEPTION WHEN foreign_key_violation THEN NULL; END;
        END $$;
        INSERT INTO supervisor_intent_draft.intent (intent_id, job_id, tenant_id, version_id)
        VALUES ('10000000-0000-0000-0000-000000000006','10000000-0000-0000-0000-000000000001',
                '10000000-0000-0000-0000-000000000002','10000000-0000-0000-0000-000000000003');
        UPDATE supervisor_intent_draft.intent SET state='unknown';
        DO $$ BEGIN
          BEGIN
            UPDATE supervisor_intent_draft.intent SET state='ready';
            RAISE EXCEPTION 'unknown reactivated';
          EXCEPTION WHEN check_violation THEN NULL; END;
          BEGIN
            UPDATE supervisor_intent_draft.intent SET state='closed';
            RAISE EXCEPTION 'unverified close allowed';
          EXCEPTION WHEN check_violation THEN NULL; END;
        END $$;
        ROLLBACK;
        """)

    def test_concurrent_intents_for_one_job_cannot_both_commit(self):
        job, tenant, version = (str(uuid4()) for _ in range(3))
        self.sql(f"INSERT INTO public.document_index_jobs VALUES ('{job}','{tenant}','{version}');")

        def contender():
            intent = uuid4()
            command = ("BEGIN; INSERT INTO supervisor_intent_draft.intent "
                       "(intent_id, job_id, tenant_id, version_id) "
                       f"VALUES ('{intent}','{job}','{tenant}','{version}'); "
                       "SELECT pg_sleep(0.2); COMMIT;")
            return subprocess.run(["docker", "exec", "-i", self.container, "psql", "-U", "postgres",
                                   "-v", "ON_ERROR_STOP=1", "-q"], input=command, text=True,
                                  capture_output=True, timeout=15).returncode

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: contender(), range(2)))
        self.assertEqual(sum(code == 0 for code in results), 1)


if __name__ == "__main__":
    unittest.main()
