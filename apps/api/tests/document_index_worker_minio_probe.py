"""一次性隔離 MinIO 的合成資料 GET 測試；不刪除物件。"""

import hashlib
from dataclasses import replace
from io import BytesIO
import os
import secrets
import time
from urllib.error import URLError
from urllib.request import urlopen
from uuid import uuid4

from minio import Minio
from minio.credentials import StaticProvider
from minio.minioadmin import MinioAdmin
from urllib3 import PoolManager

from src.document_index_worker import Lease, StorageConfig, download_pdf


class NoDelete(PoolManager):
    def urlopen(self, method, url, *args, **kwargs):
        if method.upper() == "DELETE":
            raise AssertionError("不允許 MinIO DELETE")
        return super().urlopen(method, url, *args, **kwargs)


def main():
    endpoint = os.environ["MINIO_ENDPOINT"]
    if endpoint != "minio:9000" or os.environ.get("INDEX_WORKER_ISOLATED_TEST") != "1":
        raise RuntimeError("僅限本測試的隔離服務")
    for _ in range(40):
        try:
            with urlopen(f"http://{endpoint}/minio/health/ready", timeout=1):
                break
        except (URLError, TimeoutError):
            time.sleep(0.25)
    else:
        raise RuntimeError("隔離 MinIO 未就緒")
    root, password = os.environ["MINIO_ROOT_USER"], os.environ["MINIO_ROOT_PASSWORD"]
    http = NoDelete(retries=False)
    bootstrap = Minio(endpoint, access_key=root, secret_key=password, secure=False,
                      region="us-east-1", http_client=http)
    admin = MinioAdmin(endpoint=endpoint, credentials=StaticProvider(root, password),
                       secure=False, http_client=http)
    bucket = "index-test-" + uuid4().hex
    bootstrap.make_bucket(bucket)
    tenant, document, version, generation = (uuid4() for _ in range(4))
    other = uuid4()
    key = f"{tenant}/{document}/{version}/{generation}.pdf"
    foreign_key = f"{other}/{document}/{version}/{generation}.pdf"
    payload = b"%PDF-1.4\nsynthetic only\n%%EOF"
    for name in (key, foreign_key):
        bootstrap.put_object(bucket, name, BytesIO(payload), len(payload))
    access, secret = "index-" + uuid4().hex, secrets.token_hex(24)
    admin.user_add(access, secret)
    admin.policy_add(bucket, policy={"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Action": ["s3:GetObject"],
        "Resource": [f"arn:aws:s3:::{bucket}/{tenant}/*"],
    }]})
    admin.policy_set(bucket, user=access)
    config = StorageConfig(endpoint, bucket, access, secret, secure=False)
    lease = Lease(uuid4(), tenant, document, version, generation, key,
                  hashlib.sha256(payload).hexdigest(), len(payload), uuid4())
    assert download_pdf(config, lease, tenant, timeout=15) == payload
    for invalid in (replace(lease, digest="0" * 64), replace(lease, expected_size=len(payload) + 1)):
        try:
            download_pdf(config, invalid, tenant, timeout=15)
        except ValueError:
            pass
        else:
            raise AssertionError("物件摘要或大小不符未被拒絕")
    large_generation = uuid4()
    large_key = f"{tenant}/{document}/{version}/{large_generation}.pdf"
    large = b"%PDF-" + b"x" * (10 * 1024 * 1024 - 4)
    bootstrap.put_object(bucket, large_key, BytesIO(large), len(large), part_size=16 * 1024 * 1024)
    large_lease = replace(lease, generation=large_generation, storage_key=large_key,
                          digest=hashlib.sha256(large).hexdigest(), expected_size=None)
    try:
        download_pdf(config, large_lease, tenant, timeout=15)
    except ValueError:
        pass
    else:
        raise AssertionError("超過大小上限的物件未被拒絕")
    foreign = Lease(uuid4(), other, document, version, generation, foreign_key,
                    hashlib.sha256(payload).hexdigest(), len(payload), uuid4())
    try:
        download_pdf(config, foreign, other, timeout=15)
    except ValueError:
        pass
    else:
        raise AssertionError("跨租戶物件 GET 未被拒絕")
    print("isolated MinIO GET: valid object, cross-tenant, digest, size and limit checks passed")


if __name__ == "__main__":
    main()
