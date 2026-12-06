"""執行環境設定。禁止在程式碼中寫死真實密鑰。"""
from pydantic import field_validator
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
    # M2-04-C 本機 Ollama（僅部署設定可指定；未設定時 Ask 一律 fail-closed 回 503）。
    # 服務端須以 OLLAMA_NO_CLOUD=1 啟動，並以 OLLAMA_NUM_PARALLEL／OLLAMA_MAX_QUEUE 限制後端。
    ollama_base_url: str | None = None
    ollama_model: str | None = None
    ollama_model_digest: str | None = None
    ollama_expected_version: str | None = None
    ollama_request_timeout_seconds: float = 60.0
    ollama_max_concurrency: int = 1
    ollama_num_ctx: int = 16384
    ollama_max_output_tokens: int = 512
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("qdrant_token_broker_uid", mode="before")
    @classmethod
    def _blank_broker_uid_is_unset(cls, value: object) -> object:
        """把空白的 `QDRANT_TOKEN_BROKER_UID`（如 `.env.example` 的 `QDRANT_TOKEN_BROKER_UID=`）視為未設定。

        Why：Pydantic 不會把空字串轉成 None；若不處理，整個 API 會在設定載入時崩潰，
        而契約要求的是「未設定時僅知識查詢 fail-closed 回 503」。非空但非整數的值仍由
        型別驗證拒絕並使啟動失敗，避免錯誤組態被靜默忽略。
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

settings = Settings()
