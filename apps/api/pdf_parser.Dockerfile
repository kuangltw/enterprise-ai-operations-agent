# 實驗用解析器映像；正式部署仍須獨立驗證隔離政策。
FROM python@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
RUN printf '%s\n' 'pypdf==7.1.0 --hash=sha256:47cca6b24bdcf4c4d65b5f7b8b972535c61710a061261e737688777cfd9a7bfb' > /tmp/requirements.txt \
    && pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY src/pdf_parser_sandbox.py /opt/pdf_parser_sandbox.py
# 映像以非 root 身分啟動；執行期網路、資源及回收限制仍由外部負責。
USER 65534:65534
ENTRYPOINT ["python", "-I", "/opt/pdf_parser_sandbox.py"]
