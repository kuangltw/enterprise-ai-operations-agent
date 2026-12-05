"""執行環境設定。禁止在程式碼中寫死真實密鑰。"""
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    """由環境載入服務設定；缺少 M2 儲存憑證時上傳功能保持關閉。"""
    database_url: str
    erp_base_url: str = "http://demo-erp:8080"
    jwt_signing_key: str | None = None
    redis_url: str = "redis://redis:6379/0"
    minio_endpoint: str | None = None
    minio_access_key: str | None = None
    minio_secret_key: str | None = None
    minio_bucket: str | None = None
    minio_secure: bool = True
    qdrant_url: str | None = None
    qdrant_token_broker_socket: str | None = None
    # 可信 Qdrant Token Broker 的 OS UID；必須與 API 行程帳號不同。
    # 未設定時 Search API 一律 fail-closed（503），不退回只檢查路徑。
    qdrant_token_broker_uid: int | None = None
    knowledge_embedding_model_dir: str | None = None
    knowledge_embedding_manifest_path: str | None = None
    knowledge_search_timeout_seconds: float = 10.0
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
