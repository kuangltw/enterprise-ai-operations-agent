# 僅供合成 sleep 設定探針；不能作為正式 Parser 執行環境或隔離證據。
FROM python@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS runtime
FROM scratch
COPY --from=runtime / /
ENV PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 LC_ALL=C.UTF-8
USER 65534:65534
WORKDIR /tmp
ENTRYPOINT ["/usr/local/bin/python3", "-I", "-B", "-c"]
CMD ["import time; time.sleep(2)"]
HEALTHCHECK NONE
