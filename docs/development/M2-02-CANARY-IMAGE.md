# M2-02 Canary 映像配置實驗與未完成清理

日期：2026-11-23。狀態：**限定 build 成功、映像配置核對相符；整體 probe 為 UNCONFIRMED，清理未執行。** 不放行 container create／start／run、private user namespace、真實四窗口或正式 Parser。

## 範圍與前置證據

接續 `e5a6093` 的記憶體 ledger，本輪沒有把該模型連接到 Docker。先以唯讀命令核對目標：Windows `desktop-linux`、預期本機 named pipe、兩次 Engine ID 一致；Docker Server 29.9.3／API 1.56、Linux amd64、cgroup v2／cgroupfs。SecurityOptions 僅回報 builtin seccomp 與 cgroupns；**未取得 private user namespace 的證據**，不能推定該政策已生效。

既有固定 Python digest 已快取、完整 ID／RepoDigest 符合、沒有匿名 volume／healthcheck／OnBuild。來源 Env 包含 GPG_KEY、PYTHON_SHA256、PYTHON_VERSION 等額外鍵，不能直接當作固定三項環境的 canary 映像。

Buildx 唯讀查核最初因本機 inspect 不支援 `--format` 而未確認；查閱 `--help` 後改用原生文字輸出，確認既存 `desktop-linux` builder 為 docker driver、running、唯一 endpoint 為 desktop-linux，未建立或 bootstrap builder。實際 build 所需旗標均已由本機 help 核對。

命中隔離安全與建置／清理復原強制條件，各加分項 0；Architect 與 Security Reviewer 均完成前置設計及最終 Dockerfile 靜態複驗，只授權本次 image-only 流程。

## 已保存的 Dockerfile

`scripts/testing/pdf_sandbox/canary.Dockerfile` 使用固定 Python digest 的來源 stage，再以 scratch 最終 stage 複製其 rootfs，重新指定 Env 三項、UID:GID 65534:65534、/tmp、固定 Python sleep 2 argv 與 Healthcheck NONE。沒有 RUN、ADD、ARG、外部 syntax frontend、宿主 COPY、VOLUME 或額外執行指令。

此作法只處理映像設定繼承，並非正式最小映像；沒有證明複製後 rootfs 中繼資料／執行語意完全相同，也沒有測試 Python／bwrap 可執行。

## 本次操作與結果

主代理使用只含該 Dockerfile 的新 context、固定 local builder、linux/amd64、`--network none --pull=false --provenance=false --sbom=false`、唯一臨時 tag、CLI provenance label 及本次新 iidfile。沒有 build args、secret／SSH、額外 context 或遠端 cache／Push。`--network none` 只限制 RUN，**不代表 registry metadata 查詢絕不連線**。

建置程序確認成功退出；iidfile 為完整 Image ID，與來源 ID 不同。隨後 inspect 的完整 ID 與 iidfile 相同、RepoTags 恰為自有 tag、唯一 label 符合本次 nonce、平台相符。

但 RepoDigests **不是預期的空集合，而有 1 筆**。流程在該 ownership／cleanup 前置條件拒絕，記錄：

```text
result = UNCONFIRMED
state = build_or_inspect_unknown
previous_state = build_confirmed
automatic_retry = False
container_created = False
```

之後僅做一次唯讀診斷，確認 Env 精確為 PATH／LANG／LC_ALL 三項，User／WorkingDir／Entrypoint／Cmd／Healthcheck 均符合，Volumes／ExposedPorts／OnBuild／Shell／StopSignal 無額外設定。這些是有限的配置證據，**不把失敗流程改寫為整體 PASS**。

本機忽略追蹤的證據目錄為 `test-results/canary-image-e954f34b1ff5ab713a72acf4b60661ec/`，含 intent.json、iidfile 與最小 context；沒有提交原始 Docker 輸出、實際環境值或機密。**映像仍保留，未嘗試清理、未重建，也未建立實驗容器。** 未執行 image／builder prune、force remove 或 volume 清除。

## 清理限制與後續

本次原授權只允許在 build 明確成功、iidfile／tag／完整 ID 一致、ID 非來源、唯一 provenance、RepoTags 僅自有 tag、RepoDigests 空且同 Engine 等條件都成立後，執行一次非 force `image rm --no-prune <full ID>`。目前其中一項不成立，故不能直接刪除、改用 tag 重試或放寬條件。

下一步須先獨立釐清 Docker 29.9.3／API 1.56 的本機建置 RepoDigest 語意與完整產物歸屬，再由對應 Sol High 重新審查受控清理方案。保留既有證據；不能假定 RepoDigest 表示 Push，也不能假定它一定只屬於本次產物。不要為了得到綠燈而移除該檢查。

private user namespace、raw API 1.56 adapter、持久化建立意圖、外部監督及程序群組清理仍未實作／驗證，不能因映像配置相符而啟用 Parser。

## 官方來源

- [Docker multi-stage build](https://docs.docker.com/build/building/multi-stage/)與[Dockerfile reference](https://docs.docker.com/reference/dockerfile/)：新 stage 與跨階段檔案複製、ENV／ONBUILD 等語意。
- [Docker builder](https://docs.docker.com/build/builders/)：builder 與執行 driver 需另核對，不能只固定 Docker context。
- [Docker image rm](https://docs.docker.com/reference/cli/docker/image/rm/)：非 force、no-prune 的有限清理；本次因前置條件不符並未執行。
