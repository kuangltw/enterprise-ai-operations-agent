"""索引工作來源驗證及 Linux systemd 受控執行入口。

Lease 必須由受限資料庫登入的 claim 交易取得並確認提交；本模組的
執行入口須由可信部署層提供設定。資料庫須使用此模組建立的專用 engine，並在
伺服器端停用 SQL bind／錯誤 DETAIL 中的文件文字記錄。部署應檢查
`log_parameter_max_length=0`、`log_parameter_max_length_on_error=0`、
`log_error_verbosity=terse`，並檢查 SQL statement、代理及其他擴充套件
的日誌不記錄文件原文；這些設定不保證第三方日誌安全。應用程式及錯誤
監控也不得收集含區塊的 frame locals。上述條件均須由部署驗證。
https://www.postgresql.org/docs/16/runtime-config-logging.html
"""

from dataclasses import dataclass, field
from hashlib import sha256
import json
import logging
import multiprocessing
import re
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

MAX_PDF_BYTES = 10 * 1024 * 1024


class UnsafeWorkerConfiguration(RuntimeError):
    """部署設定或執行前置條件不符，拒絕處理索引工作。"""


class WorkerDatabaseError(RuntimeError):
    """資料庫交易失敗或提交結果不明；不得使用原始內容推論結果。"""


def _check_database_logging() -> None:
    """拒絕 SQLAlchemy 結果列 DEBUG 日誌；部署仍須控制其他日誌出口。"""
    if logging.getLogger("sqlalchemy.engine.Engine").isEnabledFor(logging.DEBUG):
        raise UnsafeWorkerConfiguration("SQLAlchemy result logging must not be enabled")


@dataclass(frozen=True)
class Lease:
    """經交易取得的來源與租約；tenant_id 來自登入身分的可信設定。"""

    job_id: UUID
    tenant_id: UUID
    document_id: UUID
    version_id: UUID
    generation: UUID
    storage_key: str
    digest: str
    expected_size: int | None
    token: UUID


@dataclass(frozen=True)
class StorageConfig:
    """由部署層配置的單租戶唯讀帳號；不得記錄憑證。"""

    endpoint: str
    bucket: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    region: str = "us-east-1"
    secure: bool = True


def create_index_engine(url):
    """建立專用 engine，避免 SQLAlchemy 記錄文件 bind parameters。"""
    _check_database_logging()
    try:
        from sqlalchemy import create_engine
        engine = create_engine(url, hide_parameters=True, echo=False)
        engine._index_worker_dedicated = True
    except Exception:
        engine = None
    if engine is None:
        raise WorkerDatabaseError("index database unavailable") from None
    return engine


class SqlIndexDatabase:
    """使用呼叫端提供的專用租戶登入，執行 0013 的受限函式。"""

    def __init__(self, session):
        self.session = session
        self._check_engine()

    def _check_engine(self):
        """每次操作重新檢查實際 bind，避免設定或連線在建立後變更。"""
        _check_database_logging()
        bind = self.session.get_bind()
        engine = getattr(bind, "engine", bind)
        engine_logger = getattr(engine, "logger", None)
        if (not getattr(engine, "_index_worker_dedicated", False)
                or not getattr(engine, "hide_parameters", False)
                or getattr(engine, "echo", None)
                or engine_logger is None
                or engine_logger.isEnabledFor(logging.DEBUG)):
            raise UnsafeWorkerConfiguration("dedicated redacting index engine required")

    def claim(self, job_id):
        """領用工作並取得資料列；交易提交由上層負責。"""
        self._check_engine()
        from sqlalchemy import text
        return self.session.execute(text("SELECT * FROM index_worker.claim(:job)"),
                                    {"job": job_id}).mappings().one_or_none()

    def finish(self, job_id, token, generation, payload):
        """送出指定租約世代的區塊資料；不在此方法確認提交。"""
        self._check_engine()
        from sqlalchemy import text
        self.session.execute(text("SELECT index_worker.finish(:job, :token, :generation, CAST(:payload AS jsonb))"),
                             {"job": job_id, "token": token, "generation": generation,
                              "payload": json.dumps(payload, ensure_ascii=False)})

    def commit(self):
        self.session.commit()

    def rollback(self):
        self.session.rollback()


def _transaction(db, operation):
    """執行操作及提交；失敗時嘗試回滾，避免暴露原始資料庫例外。"""
    failed = False
    try:
        result = operation()
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        failed = True
    except BaseException:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    if failed:
        # 離開 except 區塊後產生新例外，避免 exception context 包含資料庫原始內容。
        raise WorkerDatabaseError("index database transaction not confirmed") from None
    return result


def claim_job(db, tenant_id: UUID, job_id: UUID) -> Lease | None:
    """只有提交結果確定後才回傳租約；提交不明不允許後續 I/O。"""
    row = _transaction(db, lambda: db.claim(job_id))
    if row is None:
        return None
    lease = Lease(tenant_id=tenant_id, **{key: row[key] for key in (
        "job_id", "document_id", "version_id", "generation", "storage_key",
        "digest", "expected_size", "token")})
    if lease.job_id != job_id:
        raise ValueError("invalid claimed job")
    validate_source(lease, tenant_id)
    return lease


def finish_job(db, lease: Lease, payload: list[dict]) -> None:
    """提交所有區塊與完成狀態；結果不明不自動重試或標記失敗。"""
    _transaction(db, lambda: db.finish(lease.job_id, lease.token, lease.generation, payload))


def _supervise_download(target, args: tuple, *, timeout: float) -> bytes:
    """以可終止子程序限制下載總時間；共享緩衝區有固定大小。"""
    if not 0 < timeout <= 60:
        raise ValueError("invalid download timeout")
    ctx = multiprocessing.get_context("spawn")
    buffer = ctx.RawArray("B", MAX_PDF_BYTES + 1)
    count, status = ctx.Value("i", 0), ctx.Value("i", 0)
    process = ctx.Process(target=target, args=(*args, buffer, count, status))
    process.start()
    try:
        process.join(timeout)
        if process.is_alive():
            process.kill()
            process.join(5)
            if process.is_alive():
                raise RuntimeError("download process did not terminate")
            raise TimeoutError("download deadline exceeded")
        if process.exitcode != 0 or status.value != 1 or not 0 <= count.value <= MAX_PDF_BYTES:
            raise ValueError("download failed or exceeded limit")
        return bytes(buffer[:count.value])
    finally:
        # 可捕捉的中斷也必須收回程序；父程序遭 SIGKILL 時無法執行此清理。
        if process.is_alive():
            process.kill()
            process.join(5)
            if process.is_alive():
                raise RuntimeError("download process did not terminate")
        process.close()


def _download_child(config: StorageConfig, key: str, buffer, count, status) -> None:
    """子程序僅 GET 單一物件，不執行重試或任何寫入。"""
    response = None
    try:
        import urllib3
        from minio import Minio
        http = urllib3.PoolManager(timeout=urllib3.Timeout(connect=5, read=5), retries=False)
        client = Minio(config.endpoint, access_key=config.access_key, secret_key=config.secret_key,
                       secure=config.secure, region=config.region, http_client=http)
        response = client.get_object(config.bucket, key)
        offset = 0
        while True:
            block = response.read(min(65536, MAX_PDF_BYTES + 1 - offset))
            if not block:
                break
            if len(block) > MAX_PDF_BYTES - offset:
                status.value = 2
                return
            buffer[offset:offset + len(block)] = block
            offset += len(block)
        count.value = offset
        status.value = 1
    except Exception:
        status.value = 2
    finally:
        if response is not None:
            response.close()
            response.release_conn()


def download_pdf(config: StorageConfig, lease: Lease, tenant_id: UUID, *, timeout: float = 30) -> bytes:
    """對可信租戶的完整鍵進行有限時 GET，並核對來源、大小與摘要。"""
    validate_source(lease, tenant_id)
    return validate_pdf(lease, _supervise_download(_download_child, (config, lease.storage_key), timeout=timeout))


def validate_source(lease: Lease, tenant_id: UUID) -> None:
    """拒絕跨租戶或與文件版本、世代不完全相符的物件鍵。"""
    ids = (lease.job_id, lease.tenant_id, lease.document_id, lease.version_id,
           lease.generation, lease.token, tenant_id)
    if any(not isinstance(value, UUID) for value in ids) or lease.tenant_id != tenant_id:
        raise ValueError("invalid source identity")
    expected_key = f"{tenant_id}/{lease.document_id}/{lease.version_id}/{lease.generation}.pdf"
    if lease.storage_key != expected_key or not isinstance(lease.digest, str):
        raise ValueError("invalid source identity")
    if re.fullmatch(r"[0-9a-f]{64}", lease.digest) is None:
        raise ValueError("invalid digest")
    if lease.expected_size is not None and (
        type(lease.expected_size) is not int or not 5 <= lease.expected_size <= MAX_PDF_BYTES
    ):
        raise ValueError("invalid expected size")


def validate_pdf(lease: Lease, data: bytes) -> bytes:
    """完整讀回後核對大小、檔頭與 SHA-256；不保證 PDF 格式有效。"""
    if (not isinstance(data, bytes) or not 5 <= len(data) <= MAX_PDF_BYTES
            or not data.startswith(b"%PDF-")
            or (lease.expected_size is not None and len(data) != lease.expected_size)
            or sha256(data).hexdigest() != lease.digest):
        raise ValueError("stored PDF verification failed")
    return data


@dataclass(frozen=True)
class IndexWorkerDeployment:
    """可信部署層提供的單租戶工作設定，佇列只提供工作 ID。"""

    broker_engine: "Engine" = field(repr=False)
    writer_engine: "Engine" = field(repr=False)
    storage_config: StorageConfig = field(repr=False)
    tenant_id: UUID


def run_job(job_id: UUID, *, deployment: IndexWorkerDeployment | None = None) -> str | None:
    """依可信部署設定領用指定工作、隔離解析並寫回文字區塊。

    領用成功且完成時回傳寫回雜湊，查無可領用工作時回傳 None。
    缺少可信部署設定時，在領用前拋出 UnsafeWorkerConfiguration。
    """
    if not isinstance(deployment, IndexWorkerDeployment):
        raise UnsafeWorkerConfiguration("trusted index worker deployment required")
    return execute_configured_index_job(
        broker_engine=deployment.broker_engine, writer_engine=deployment.writer_engine,
        storage_config=deployment.storage_config, tenant_id=deployment.tenant_id, job_id=job_id,
    )


def execute_configured_index_job(
    *, broker_engine, writer_engine, storage_config: StorageConfig, tenant_id: UUID,
    job_id: UUID, parser_image: str | None = None, docker_context: str | None = None,
) -> str | None:
    """組裝受控 Broker。Linux 正式路徑在領用前查核 systemd 的持久回收封鎖。

    隔離回歸可明確指定既有 Docker 映像。部署層使用固定 systemd 路徑的 run_job。
    呼叫端負責提供分權的資料庫登入、單租戶儲存設定及符合契約的部署環境。
    """
    if not isinstance(tenant_id, UUID) or not isinstance(job_id, UUID):
        raise ValueError("valid tenant and job UUIDs required")
    if not isinstance(storage_config, StorageConfig):
        raise ValueError("valid storage configuration required")
    from contextlib import nullcontext
    from sqlalchemy.orm import Session
    from src.document_index_broker import (
        SqlBrokerDatabase, SqlWriterDatabase, _BrokerSessionOwner, execute_supervised_index_job,
    )
    from src.document_index_launchers import create_docker_parser_launcher, create_minio_fetch_launcher
    from src.index_systemd_parser import systemd_parser_launcher

    fetch_launcher = create_minio_fetch_launcher(storage_config, tenant_id)
    if parser_image is None:
        if docker_context is not None:
            raise ValueError("Docker context requires an isolated parser image")
        parser = systemd_parser_launcher(job_id)
    else:
        parser = nullcontext(create_docker_parser_launcher(parser_image, docker_context=docker_context))

    def reconcile_factory():
        """建立獨立寫回 Session 供結果對帳，避免沿用結果不明的連線。"""
        session = Session(writer_engine)
        try:
            return SqlWriterDatabase(session)
        except BaseException:
            session.close()
            raise

    with parser as parse_launcher:
        broker_session = Session(broker_engine)
        owner = _BrokerSessionOwner(broker_session)
        try:
            with Session(writer_engine) as writer_session:
                def broker_factory():
                    broker_db = SqlBrokerDatabase(broker_session)
                    broker_db._session_owner = owner
                    return broker_db

                return execute_supervised_index_job(
                    broker_db_factory=broker_factory,
                    writer_db_factory=lambda: SqlWriterDatabase(writer_session),
                    reconcile_db_factory=reconcile_factory,
                    expected_tenant_id=tenant_id,
                    job_id=job_id,
                    fetch_launcher=fetch_launcher,
                    parse_launcher=parse_launcher,
                )
        finally:
            # 續租可能仍佔用 Session；不可在硬截止路徑等待或並行 close。
            owner.request_close()
