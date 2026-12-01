# 隔離 Embedding 沙箱容器映像（供匯出不可變 rootfs 與 libindex_parser_guard.so 至 /usr/local/lib/eaia-vector-embedding/rootfs）
# 1. 編譯 libindex_parser_guard.so（CLOCK_MONOTONIC SIGKILL + TSYNC seccomp）
# 2. 安裝釘選版本的 onnxruntime / tokenizers / numpy，並寫入 .pth 使 `python3 -IB -m src.vector_embedding_sandbox` 無需 PYTHONPATH 即可匯入
FROM python:3.12-slim AS guard-build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libseccomp-dev \
    && rm -rf /var/lib/apt/lists/*
COPY src/index_parser_guard.c /tmp/index_parser_guard.c
RUN gcc -shared -fPIC -O2 -Wall -Wextra -Werror /tmp/index_parser_guard.c -lseccomp -o /tmp/libindex_parser_guard.so

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    TOKENIZERS_PARALLELISM=false \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1
COPY embedding-requirements.txt /tmp/embedding-requirements.txt
RUN pip install --no-cache-dir -r /tmp/embedding-requirements.txt \
    && rm -f /tmp/embedding-requirements.txt \
    && echo "/opt/app" > /usr/local/lib/python3.12/site-packages/eaia_app.pth
COPY --from=guard-build /tmp/libindex_parser_guard.so /opt/libindex_parser_guard.so
COPY src/__init__.py /opt/app/src/__init__.py
COPY src/embedding_provider.py /opt/app/src/embedding_provider.py
COPY src/vector_manifest.py /opt/app/src/vector_manifest.py
COPY src/vector_embedding_runner.py /opt/app/src/vector_embedding_runner.py
COPY src/vector_embedding_sandbox.py /opt/app/src/vector_embedding_sandbox.py
RUN chmod 0755 /opt/libindex_parser_guard.so /opt/app/src/vector_embedding_sandbox.py
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/python3", "-IB", "-m", "src.vector_embedding_sandbox", "--systemd"]
