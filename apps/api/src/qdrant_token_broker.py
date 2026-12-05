"""獨立可信 Qdrant 唯讀權杖簽發邊界（Unix Domain Socket）。

安全設計與邊界隔離理由：
1. Qdrant 1.13.6 的 `JWT_RBAC=true` 使用 HS256 主密鑰同時作為管理 API Key。
   為避免多租戶 API 程序持有管理密鑰或自行簽發跨租戶／寫刪權杖，本模組必須
   以獨立 OS 行程／服務帳號運行，API 僅能透過權限受控的 Unix Domain Socket
   請求單一 collection 之短效（30s）唯讀（`access: "r"`）JWT。
2. `QdrantTokenBrokerSettings` 明確設定 `env_file=None`，避免讀取與 API 共用的
   `.env` 檔案；並於啟動時驗證簽章密鑰非空、非佔位值且 UTF-8 長度 >= 32 位元組。
3. 僅接受 `POST /v1/tokens/read` 與嚴格精確鍵值 `{"tenant_id", "model_spec_hash"}`；
   `model_spec_hash` 必須命中非空 `allowed_model_spec_hashes` 白名單（僅限核准的
   `hybrid_v1` 模型），拒絕任何自訂 TTL、權限或 collection 欄位。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import fcntl
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import stat
import struct
import sys
import time
from typing import Any
from uuid import UUID

import jwt
from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")
_CANONICAL_LOWER_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_MAX_UDS_PATH_BYTES = 107
_MAX_REQUEST_BYTES = 4096
_DEFAULT_TTL_SECONDS = 30
_DEFAULT_IO_TIMEOUT_SECONDS = 2.0
_NOBODY_UID = 65534


class QdrantBrokerConfigurationError(ValueError):
    """Qdrant Token Broker 組態或密鑰邊界不符安全契約。"""


class QdrantBrokerRequestError(ValueError):
    """Qdrant Token Broker 收到不合法或未授權的憑證請求。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class QdrantTokenBrokerSettings(BaseSettings):
    """獨立 Broker 行程設定；嚴禁讀取共享 `.env`，僅接受獨立行程環境變數。"""

    model_config = SettingsConfigDict(env_file=None, extra="ignore", env_prefix="QDRANT_BROKER_")

    jwt_secret: str = Field(repr=False)
    allowed_model_spec_hashes: str
    socket_path: str
    allowed_peer_uids: str = ""
    allowed_peer_gids: str = ""
    socket_mode: int = 0o660

    def validated_socket_mode(self) -> int:
        if self.socket_mode & 0o117 != 0:
            raise QdrantBrokerConfigurationError("UDS socket_mode 不可包含執行或 world 權限位元")
        return self.socket_mode

    def validated_secret(self) -> str:
        secret = self.jwt_secret
        if not secret or secret.startswith("change-") or len(secret.encode("utf-8")) < 32:
            raise QdrantBrokerConfigurationError(
                "QDRANT_BROKER_JWT_SECRET 缺失、為預設佔位值或長度不足 32 位元組"
            )
        return secret

    def validated_allowed_hashes(self) -> frozenset[str]:
        items = [part.strip() for part in self.allowed_model_spec_hashes.split(",") if part.strip()]
        if not items:
            raise QdrantBrokerConfigurationError("QDRANT_BROKER_ALLOWED_MODEL_SPEC_HASHES 不可為空")
        for item in items:
            if not _HEX_64_RE.fullmatch(item):
                raise QdrantBrokerConfigurationError("模型雜湊白名單必須為 64 字元小寫十六進位")
        return frozenset(items)

    def validated_socket_path(self) -> Path:
        return validate_uds_path(self.socket_path, must_exist=False)

    def validated_peer_ids(self) -> tuple[frozenset[int], frozenset[int]]:
        current_uid = os.getuid()
        if current_uid == _NOBODY_UID or os.getgid() == _NOBODY_UID:
            raise QdrantBrokerConfigurationError("禁止以 nobody/nogroup 身分執行 Qdrant Token Broker")
        uids = _parse_int_set(self.allowed_peer_uids, "QDRANT_BROKER_ALLOWED_PEER_UIDS")
        gids = _parse_int_set(self.allowed_peer_gids, "QDRANT_BROKER_ALLOWED_PEER_GIDS")
        if _NOBODY_UID in uids or _NOBODY_UID in gids:
            raise QdrantBrokerConfigurationError("禁止授權 nobody/nogroup (65534) 連線至 Qdrant Token Broker")
        if not uids and not gids:
            # 未顯式指定跨帳號清單時，僅允許啟動 Broker 的同一非 nobody UID（本機／測試隔離）
            uids = frozenset({current_uid})
        return uids, gids


def _parse_int_set(raw: str, name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            num = int(cleaned, 10)
        except ValueError as exc:
            raise QdrantBrokerConfigurationError(f"{name} 必須為整數清單") from exc
        if num < 0:
            raise QdrantBrokerConfigurationError(f"{name} 不可為負數")
        values.add(num)
    return frozenset(values)


def validate_uds_path(raw_path: str, *, must_exist: bool) -> Path:
    """驗證 Unix Domain Socket 路徑符合絕對路徑、107-byte 上限與無 Symlink 契約。"""
    if not raw_path or "\x00" in raw_path:
        raise QdrantBrokerConfigurationError("UDS 路徑不可為空或含 NUL")
    encoded = os.fsencode(raw_path)
    if len(encoded) > _MAX_UDS_PATH_BYTES:
        raise QdrantBrokerConfigurationError("UDS 路徑長度超過 Linux AF_UNIX 107 位元組上限")
    path = Path(raw_path)
    if not path.is_absolute():
        raise QdrantBrokerConfigurationError("UDS 路徑必須為絕對路徑")

    # 逐層檢查既有目錄／目標不得為 symlink，防止路徑替換攻擊
    for parent in reversed(path.parents):
        if str(parent) == "/":
            continue
        if parent.exists() or parent.is_symlink():
            st = os.lstat(parent)
            if stat.S_ISLNK(st.st_mode):
                raise QdrantBrokerConfigurationError("UDS 父目錄不可包含符號連結")

    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        if must_exist:
            raise QdrantBrokerConfigurationError("UDS Socket 檔案不存在") from exc
        return path

    if stat.S_ISLNK(st.st_mode):
        raise QdrantBrokerConfigurationError("UDS Socket 路徑不可為符號連結")
    if not stat.S_ISSOCK(st.st_mode):
        raise QdrantBrokerConfigurationError("UDS 路徑已存在非 Socket 檔案")
    return path


def _require_controlled_socket_dir(directory: Path, *, owner_uid: int) -> None:
    """要求 socket 所在目錄由指定帳號擁有，且群組／其他人皆無寫入權。

    Why：能在目錄內建立或改名項目的帳號即可替換 UDS 端點並冒充 Broker，
    因此目錄必須只有 Broker 帳號可寫（API 帳號至多具唯讀＋進入權限）。
    """
    st = os.lstat(directory)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise QdrantBrokerConfigurationError("UDS 父路徑必須為實體目錄")
    if st.st_uid != owner_uid:
        raise QdrantBrokerConfigurationError("UDS 目錄擁有者不是可信 Broker 帳號")
    if st.st_mode & 0o022:
        raise QdrantBrokerConfigurationError("UDS 目錄不可由群組或其他人寫入")


def _require_trusted_ancestors(directory: Path, *, owner_uid: int) -> None:
    """逐層檢查上層目錄：僅 root 或 Broker 帳號擁有；可寫者限 root 擁有且含 sticky（如 /tmp）。"""
    for parent in directory.parents:
        st = os.lstat(parent)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise QdrantBrokerConfigurationError("UDS 上層路徑必須為實體目錄")
        if st.st_uid not in (0, owner_uid):
            raise QdrantBrokerConfigurationError("UDS 上層目錄擁有者不可信")
        if st.st_mode & 0o022 and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX):
            raise QdrantBrokerConfigurationError("UDS 上層目錄可被非可信帳號寫入")


def validate_trusted_broker_endpoint(
    raw_path: str, trusted_uid: int, *, api_euid: int | None = None
) -> Path:
    """API 端連線前驗證 Broker 端點：擁有者、目錄權限與帳號分離。

    不變條件：(1) API 與 Broker 必須是不同 OS 帳號，否則主密鑰隔離不成立；
    (2) API 必須是非 root、沒有提權能力的獨立服務帳號：root 可讀取 Broker 行程記憶體與
    環境（主密鑰），故 API euid 為 0 一律拒絕；
    (3) socket 與其目錄皆由可信 Broker UID 擁有，API 帳號無法替換端點；
    (4) 任何不符一律 fail-closed（拋 QdrantBrokerConfigurationError，由呼叫端轉 503）。
    OSError（如權限不足、競態消失）由呼叫端統一去識別處理。
    """
    euid = os.geteuid() if api_euid is None else api_euid
    if euid == 0:
        raise QdrantBrokerConfigurationError("API 帳號不可為 root，無法隔離主密鑰")
    if trusted_uid in (0, _NOBODY_UID) or trusted_uid == euid:
        raise QdrantBrokerConfigurationError("可信 Broker UID 無效或與 API 帳號相同，無法隔離主密鑰")
    path = validate_uds_path(raw_path, must_exist=True)
    st = os.lstat(path)
    if st.st_uid != trusted_uid:
        raise QdrantBrokerConfigurationError("UDS socket 擁有者不是可信 Broker 帳號")
    if st.st_mode & 0o007:
        raise QdrantBrokerConfigurationError("UDS socket 不可開放其他人權限")
    _require_controlled_socket_dir(path.parent, owner_uid=trusted_uid)
    _require_trusted_ancestors(path.parent, owner_uid=trusted_uid)
    return path


def _acquire_instance_lock(socket_path: Path) -> int:
    """對 `<socket>.lock` 取得獨占非阻塞 flock，防止多個 Broker 實例重疊並互刪 socket。

    回傳需由呼叫端持有的 fd；關閉 fd 或程序結束時核心自動釋放（崩潰也不留死鎖）。
    """
    lock_path = socket_path.with_name(socket_path.name + ".lock")
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        # symlink（ELOOP）、權限或競態皆封閉失敗；訊息不含路徑與 errno 細節
        raise QdrantBrokerConfigurationError("無法安全開啟 Broker 鎖檔") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise QdrantBrokerConfigurationError("Broker 鎖檔類型或擁有者不符")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise QdrantBrokerConfigurationError("已有另一個 Qdrant Token Broker 實例持有該 socket") from exc
    except BaseException:
        os.close(fd)
        raise
    return fd


class TokenReadRequest(BaseModel):
    """嚴格限制之唯讀權杖請求結構（僅保留型別文件用途）。"""

    model_config = ConfigDict(extra="forbid")
    tenant_id: str
    model_spec_hash: str


@dataclass(frozen=True)
class QdrantTokenIssuer:
    """Qdrant 單一 collection 短效唯讀 JWT 簽發器（主密鑰僅存於此可信邊界）。"""

    jwt_secret: str = field(repr=False)
    allowed_model_spec_hashes: frozenset[str]
    ttl_seconds: int = _DEFAULT_TTL_SECONDS

    def __post_init__(self) -> None:
        if not self.jwt_secret or self.jwt_secret.startswith("change-") or len(self.jwt_secret.encode("utf-8")) < 32:
            raise QdrantBrokerConfigurationError("Qdrant 簽章密鑰不符合最小強度（>= 32 位元組）")
        if not self.allowed_model_spec_hashes:
            raise QdrantBrokerConfigurationError("allowed_model_spec_hashes 不可為空")
        for item in self.allowed_model_spec_hashes:
            if not _HEX_64_RE.fullmatch(item):
                raise QdrantBrokerConfigurationError("allowed_model_spec_hashes 含非法雜湊")
        if not (1 <= self.ttl_seconds <= 60):
            raise QdrantBrokerConfigurationError("唯讀權杖 TTL 必須介於 1..60 秒")

    def issue_readonly_token(self, raw_payload: bytes) -> dict[str, Any]:
        """解析並嚴格驗證請求後，回傳綁定單一 collection 之唯讀短效 JWT。"""
        if len(raw_payload) > _MAX_REQUEST_BYTES:
            raise QdrantBrokerRequestError(413, "PAYLOAD_TOO_LARGE", "請求內容過大")
        try:
            text_body = raw_payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise QdrantBrokerRequestError(400, "INVALID_ENCODING", "請求必須為 UTF-8 編碼") from exc

        def _reject_nonfinite(constant: str) -> Any:
            raise ValueError(f"forbidden json constant: {constant}")

        try:
            data = json.loads(text_body, parse_constant=_reject_nonfinite)
        except ValueError as exc:
            raise QdrantBrokerRequestError(400, "INVALID_JSON", "請求 JSON 格式不符規定") from exc

        if not isinstance(data, dict) or set(data.keys()) != {"tenant_id", "model_spec_hash"}:
            raise QdrantBrokerRequestError(400, "INVALID_FIELDS", "僅允許 tenant_id 與 model_spec_hash 欄位")

        tenant_raw = data["tenant_id"]
        hash_raw = data["model_spec_hash"]
        if type(tenant_raw) is not str or type(hash_raw) is not str:
            raise QdrantBrokerRequestError(400, "INVALID_TYPES", "欄位型別必須為字串")

        if not _CANONICAL_LOWER_UUID_RE.fullmatch(tenant_raw):
            raise QdrantBrokerRequestError(400, "INVALID_TENANT_ID", "tenant_id 必須為標準小寫 UUID")
        try:
            tenant_uuid = UUID(tenant_raw)
        except ValueError as exc:
            raise QdrantBrokerRequestError(400, "INVALID_TENANT_ID", "tenant_id 格式無效") from exc
        if str(tenant_uuid) != tenant_raw:
            raise QdrantBrokerRequestError(400, "INVALID_TENANT_ID", "tenant_id 格式不規範")

        if not _HEX_64_RE.fullmatch(hash_raw):
            raise QdrantBrokerRequestError(400, "INVALID_MODEL_SPEC_HASH", "model_spec_hash 格式無效")
        if hash_raw not in self.allowed_model_spec_hashes:
            raise QdrantBrokerRequestError(403, "MODEL_SPEC_FORBIDDEN", "未授權的模型規格雜湊")

        collection_name = f"vec_{tenant_uuid.hex}_{hash_raw[:12]}"
        now = int(time.time())
        exp = now + self.ttl_seconds
        jwt_payload = {
            "exp": exp,
            "access": [{"collection": collection_name, "access": "r"}],
        }
        token = jwt.encode(jwt_payload, self.jwt_secret, algorithm="HS256")
        return {
            "token": token,
            "collection": collection_name,
            "expires_at": exp,
        }


def _check_peer_credentials(
    conn: socket.socket,
    allowed_uids: frozenset[int],
    allowed_gids: frozenset[int],
) -> bool:
    """在 Linux 上透過 SO_PEERCRED 驗證對端 UID/GID，防止非 API 本機程序連線越權。"""
    # 無法驗證對端身分時一律 fail-closed，不可於缺少 SO_PEERCRED 的平台靜默放行。
    if not hasattr(socket, "SO_PEERCRED"):
        return False
    try:
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        _pid, uid, gid = struct.unpack("iII", creds)
    except OSError:
        return False
    if uid == _NOBODY_UID or gid == _NOBODY_UID:
        return False
    if uid in allowed_uids or gid in allowed_gids:
        return True
    return False


class _BrokerUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(
        self,
        socket_path: Path,
        issuer: QdrantTokenIssuer,
        *,
        allowed_uids: frozenset[int],
        allowed_gids: frozenset[int],
        socket_mode: int = 0o660,
        io_timeout_seconds: float = _DEFAULT_IO_TIMEOUT_SECONDS,
    ) -> None:
        self.issuer = issuer
        self.allowed_uids = allowed_uids
        self.allowed_gids = allowed_gids
        self.socket_mode = socket_mode
        self.io_timeout_seconds = io_timeout_seconds
        self._socket_path = socket_path
        super().__init__(str(socket_path), _BrokerRequestHandler, bind_and_activate=False)
        self.bound_identity: tuple[int, int] | None = None
        try:
            # 綁定期間以 0o077 umask 建立，避免 bind 與 chmod 之間出現過寬權限視窗。
            old_umask = os.umask(0o077)
            try:
                self.server_bind()
            finally:
                os.umask(old_umask)
            os.chmod(socket_path, self.socket_mode)
            bound = os.lstat(socket_path)
            # 記錄自身綁定的 inode，關閉時只能移除這個 socket，不可誤刪後繼實例或他人檔案。
            self.bound_identity = (bound.st_dev, bound.st_ino)
            self.server_activate()
        except Exception:
            self.server_close()
            raise

    def verify_request(self, request: socket.socket, client_address: Any) -> bool:
        request.settimeout(self.io_timeout_seconds)
        return _check_peer_credentials(request, self.allowed_uids, self.allowed_gids)


class _BrokerRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def address_string(self) -> str:
        # AF_UNIX 下 client_address 常為空字串，避免預設實作觸發 IndexError。
        return "uds"

    def log_message(self, format: str, *args: Any) -> None:
        # 嚴禁將任何請求路徑、標頭或 Token 寫入日誌。
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/v1/tokens/read":
            self._send_json(404, {"error": "NOT_FOUND"})
            return
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(411, {"error": "LENGTH_REQUIRED"})
            return
        try:
            content_len = int(raw_len)
        except ValueError:
            self._send_json(400, {"error": "INVALID_CONTENT_LENGTH"})
            return
        if content_len < 0 or content_len > _MAX_REQUEST_BYTES:
            self._send_json(413, {"error": "PAYLOAD_TOO_LARGE"})
            return

        raw_body = self.rfile.read(content_len)
        server: _BrokerUnixServer = self.server  # type: ignore[assignment]
        try:
            result = server.issuer.issue_readonly_token(raw_body)
        except QdrantBrokerRequestError as exc:
            self._send_json(exc.status_code, {"error": exc.code})
            return
        except Exception:
            self._send_json(500, {"error": "BROKER_ERROR"})
            return
        self._send_json(200, result)

    def do_GET(self) -> None:
        self._send_json(405, {"error": "METHOD_NOT_ALLOWED"})

    def do_PUT(self) -> None:
        self._send_json(405, {"error": "METHOD_NOT_ALLOWED"})

    def do_DELETE(self) -> None:
        self._send_json(405, {"error": "METHOD_NOT_ALLOWED"})


class QdrantTokenBrokerServer:
    """可嵌入測試或獨立行程啟動的 Qdrant 唯讀權杖 Broker 伺服器。"""

    def __init__(
        self,
        *,
        socket_path: str | Path,
        jwt_secret: str,
        allowed_model_spec_hashes: frozenset[str],
        allowed_peer_uids: frozenset[int] | None = None,
        allowed_peer_gids: frozenset[int] | None = None,
        socket_mode: int = 0o660,
        ttl_seconds: int = _DEFAULT_TTL_SECONDS,
        io_timeout_seconds: float = _DEFAULT_IO_TIMEOUT_SECONDS,
    ) -> None:
        # 第一階段：只做純組態驗證，不觸碰檔案系統上的既有 socket／鎖，避免錯誤組態破壞運行中的實例。
        if not hasattr(socket, "SO_PEERCRED"):
            raise QdrantBrokerConfigurationError("目前平台不支援 SO_PEERCRED，無法安全驗證 UDS 對端身分")
        if socket_mode & 0o117 != 0:
            raise QdrantBrokerConfigurationError("UDS socket_mode 不可包含執行或 world 權限位元")
        if os.getuid() == _NOBODY_UID or os.getgid() == _NOBODY_UID:
            raise QdrantBrokerConfigurationError("禁止以 nobody/nogroup 身分啟動 Broker")
        if allowed_peer_uids is None and allowed_peer_gids is None:
            uids = frozenset({os.getuid()})
            gids: frozenset[int] = frozenset()
        else:
            uids = allowed_peer_uids or frozenset()
            gids = allowed_peer_gids or frozenset()
            if _NOBODY_UID in uids or _NOBODY_UID in gids:
                raise QdrantBrokerConfigurationError("禁止授權 nobody/nogroup 連線")
        issuer = QdrantTokenIssuer(
            jwt_secret=jwt_secret,
            allowed_model_spec_hashes=allowed_model_spec_hashes,
            ttl_seconds=ttl_seconds,
        )
        validated_path = validate_uds_path(str(socket_path), must_exist=False)
        _require_controlled_socket_dir(validated_path.parent, owner_uid=os.geteuid())

        # 第二階段：以獨占非阻塞 flock 防止重疊實例；取得鎖後才可清除舊 socket。
        self._lock_fd = _acquire_instance_lock(validated_path)
        self._bound_identity: tuple[int, int] | None = None
        try:
            if os.path.lexists(validated_path):
                # validate_uds_path 已確保非 symlink 且為 socket；持鎖者即唯一合法實例，視為殘留檔。
                validated_path.unlink()
            self.socket_path = validated_path
            self.issuer = issuer
            self._server = _BrokerUnixServer(
                validated_path,
                self.issuer,
                allowed_uids=uids,
                allowed_gids=gids,
                socket_mode=socket_mode,
                io_timeout_seconds=io_timeout_seconds,
            )
            self._bound_identity = self._server.bound_identity
        except BaseException:
            self._release_lock()
            raise

    def _release_lock(self) -> None:
        fd, self._lock_fd = self._lock_fd, -1
        if fd >= 0:
            os.close(fd)  # 關閉 fd 即釋放 flock

    def serve_forever(self) -> None:
        self._server.serve_forever(poll_interval=0.2)

    def shutdown(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        try:
            st = os.lstat(self.socket_path)
            # 僅移除自身綁定的 socket（dev／inode 相符），其餘一律保留。
            if stat.S_ISSOCK(st.st_mode) and self._bound_identity == (st.st_dev, st.st_ino):
                self.socket_path.unlink()
        except FileNotFoundError:
            pass
        finally:
            self._release_lock()


def main() -> int:
    """獨立行程入口：僅從 `QDRANT_BROKER_*` 環境變數載入組態，絕不讀取共享 `.env`。"""
    broker_settings = QdrantTokenBrokerSettings()  # type: ignore[call-arg]
    secret = broker_settings.validated_secret()
    allowed_hashes = broker_settings.validated_allowed_hashes()
    socket_path = broker_settings.validated_socket_path()
    uids, gids = broker_settings.validated_peer_ids()

    server = QdrantTokenBrokerServer(
        socket_path=socket_path,
        jwt_secret=secret,
        allowed_model_spec_hashes=allowed_hashes,
        allowed_peer_uids=uids,
        allowed_peer_gids=gids,
        socket_mode=broker_settings.validated_socket_mode(),
    )

    def _stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
