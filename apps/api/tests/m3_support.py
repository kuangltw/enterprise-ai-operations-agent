"""M3 PostgreSQL 測試共用：拋棄式資料庫的登入、租戶與執行紀錄播種。"""

from dataclasses import dataclass
import os
import secrets
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

requires_postgres = pytest.mark.skipif(
    os.getenv("RUN_M3_POSTGRES_TESTS") != "1",
    reason="需要一次性 PostgreSQL；請用 scripts/testing/run_m3_isolated.py 執行")

HASH = "a" * 64


@dataclass
class Member:
    tenant: uuid.UUID
    user: uuid.UUID
    session: uuid.UUID
    warehouses: list[str]

    @property
    def ids(self):
        return {"t": self.tenant, "u": self.user, "s": self.session}


class Database:
    """admin 為管理者；api 與 worker 為只具正式角色的受限登入。"""

    def __init__(self):
        self.url = make_url(os.environ["DATABASE_URL"])
        # 產品若把鎖持有到交易外，測試應明確失敗，而不是永久互等。
        self.admin = create_engine(self.url, connect_args={"options": "-c lock_timeout=10000"})
        self.api_url = self.login("agent_runtime")
        self.worker_url = self.login("agent_run_worker")
        self.api, self.worker = create_engine(self.api_url), create_engine(self.worker_url)

    def login(self, *roles, attributes=""):
        name, password = f"m3_{secrets.token_hex(5)}", secrets.token_hex(16)
        with self.admin.begin() as db:
            db.exec_driver_sql(f"CREATE ROLE {name} LOGIN {attributes} PASSWORD '{password}'")
            for role in roles:
                db.exec_driver_sql(f"GRANT {role} TO {name} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
        return self.url.set(username=name, password=password)

    def execute(self, sql, **values):
        with self.admin.begin() as db:
            result = db.execute(text(sql), values)
            return result.mappings().all() if result.returns_rows else None

    def member(self, warehouses=1, role="staff", tenant=None):
        ctx = Member(tenant or uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                     sorted(f"WH-{secrets.token_hex(4)}" for _ in range(warehouses)))
        if tenant is None:
            self.execute("INSERT INTO tenants(id,name) VALUES (:t,'合成租戶')", t=ctx.tenant)
        self.execute("INSERT INTO users(id,email,password_hash) VALUES (:u,:e,'synthetic')",
                     u=ctx.user, e=f"{ctx.user}@example.invalid")
        self.execute("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:t,:u,:r)", t=ctx.tenant, u=ctx.user, r=role)
        self.execute("INSERT INTO sessions(id,user_id,expires_at) VALUES (:s,:u,clock_timestamp()+interval '1 hour')",
                     s=ctx.session, u=ctx.user)
        for code in ctx.warehouses:
            self.execute("INSERT INTO tenant_warehouses VALUES (:t,:c)", t=ctx.tenant, c=code)
            self.execute("INSERT INTO membership_warehouse_scopes VALUES (:t,:u,:c)", t=ctx.tenant, u=ctx.user, c=code)
        return ctx

    def call(self, engine, function, **values):
        """呼叫受控函式並回傳所有列。"""
        arguments = ", ".join(f"CAST(:{k} AS jsonb)" if k in ("output", "refs", "detail") else f":{k}" for k in values)
        with engine.begin() as db:
            return db.execute(text(f"SELECT * FROM agent_ops.{function}({arguments})"), values).mappings().all()

    def create(self, ctx, request=None, digest=HASH, message="庫存狀況", warehouses=None, period=30):
        return self.call(self.api, "create_run", **ctx.ids, request=request or uuid.uuid4(), hash=digest,
                         msg=message, warehouses=warehouses, period=period)[0]

    def claim(self):
        rows = self.call(self.worker, "claim_run")
        return rows[0] if rows else None

    def get(self, ctx, run):
        rows = self.call(self.api, "get_run", **ctx.ids, run=run)
        return rows[0] if rows else None

    def finish(self, job, intent="stock_status", output="{}", refs="[]"):
        return self.call(self.worker, "finish_run", run=job["run_id"], lease=job["lease"], run_intent=intent,
                         output=output, refs=refs)[0]["finish_run"]

    def expire(self, run):
        self.execute("UPDATE agent_ops.agent_runs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:r", r=run)

    def clear(self):
        """讓每個測試從空佇列開始；只收尾本拋棄式資料庫內的未完成工作。"""
        self.execute("""UPDATE agent_ops.agent_runs SET status='cancelled', lease_token=NULL, lease_expires_at=NULL,
            finished_at=clock_timestamp() WHERE status IN ('queued','running')""")


def sqlstate(call):
    with pytest.raises(DBAPIError) as caught:
        call()
    return caught.value.orig.sqlstate


@pytest.fixture(scope="session")
def database():
    return Database()


@pytest.fixture
def db(database):
    database.clear()
    return database
