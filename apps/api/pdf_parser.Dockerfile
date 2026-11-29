# PDF Parser 建置入口。systemd-rootfs 供 Linux 部署，預設 docker-parser 供隔離回歸。
FROM python@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS parser
RUN printf '%s\n' 'pypdf==7.1.0 --hash=sha256:47cca6b24bdcf4c4d65b5f7b8b972535c61710a061261e737688777cfd9a7bfb' > /tmp/requirements.txt \
    && pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY src/pdf_parser_sandbox.py /opt/pdf_parser_sandbox.py
# Docker 回歸以非 root 身分啟動。部署時的身分、網路、資源及回收限制由 systemd 負責。
USER 65534:65534
ENTRYPOINT ["python", "-I", "/opt/pdf_parser_sandbox.py"]

FROM parser AS guard-build
USER root
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libseccomp-dev \
    && rm -rf /var/lib/apt/lists/*
COPY src/index_parser_guard.c /tmp/index_parser_guard.c
RUN cc -std=c11 -Wall -Wextra -Werror -O2 -fPIC -shared \
    /tmp/index_parser_guard.c -o /opt/libindex_parser_guard.so -lseccomp

# 正式 Linux systemd 以不可變映像識別匯出這個唯讀執行根目錄。
FROM parser AS systemd-rootfs
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libseccomp2 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=guard-build /opt/libindex_parser_guard.so /opt/libindex_parser_guard.so
USER 65534:65534

FROM parser AS docker-parser
