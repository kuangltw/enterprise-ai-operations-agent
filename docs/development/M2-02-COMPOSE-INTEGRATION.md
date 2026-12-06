# M2-02 隔離部署整合計畫

狀態：Linux systemd 路徑已整合並完成本機隔離驗收。正式環境尚未部署。

## 2026-11-29 Parser 監督可行性決策

現行 Docker Desktop 的 Parser 路徑維持 P1 封鎖。CLI 回覆遺失、daemon 建立請求尚未終結、daemon 完全失聯是不同事件。既有測試只驗證 Broker 中斷後，存續的 supervisor 收到原 CLI 成功回覆並精確清除該次 inert 容器。新一層 CLI watchdog 無法確認尚未結束的 daemon 請求，也無法對失聯 daemon 中的 Parser 強制執行原硬截止。[Docker Engine 建立 API](https://docs.docker.com/reference/api/engine/version/v1.57/operations/ContainerCreate/)

優先方案由 Linux systemd system manager 直接管理實際 Parser 的程序群。systemd 承擔程序群、啟動與停止工作及資源上限。應用程式保留授權重驗、一次性 PDF 放行，以及跨 Worker 重啟的清理對帳。先前提案的通用 Supervisor、完整持久 intent 狀態機、額外 SQL 表與跨時鐘 IPC 可從此方案移除。仍須有可在重啟後阻擋未結案工作的機制。現有 `0015` 可能重領逾期工作，`0016` 的精確租約取消只管資料庫狀態，兩者均無法單獨證明舊程序已回收。[領用規則](../../apps/api/migrations/versions/0015_index_auth_consume.sql#L494)／[取消規則](../../apps/api/migrations/versions/0016_index_cancel_lease.sql#L339)

2026-11-29 使用者確認採用此部署範圍。Worker／Broker 與 system manager 共用 Linux 開機與單調時鐘域，PostgreSQL、MinIO、Redis 仍由 Compose 提供，服務端點只對指定 Linux Worker 可達。Broker、Writer、MinIO 權限仍依原契約配置，Parser 不持有其憑證。

### 正式整合的必要條件

1. 固定且不可由呼叫端任意配置的 Parser 單元，由 system manager 直接建立程序群。使用可驗證且唯讀的 Parser 執行產物、非特權身分、專用資料通道。驗證網路、檔案系統、程序、資源與日誌隔離確實生效，也驗證 Docker socket、管理 bus、其他工作及服務憑證不可達。[systemd 255 執行環境](https://www.freedesktop.org/software/systemd/man/255/systemd.exec.html)／[資源控制](https://www.freedesktop.org/software/systemd/man/255/systemd.resource-control.html)
2. 在建立請求前固定原硬截止及工作身分，啟動期間保持 PDF 閘門關閉。核對同一啟動實例及時鐘域。systemd 255 的 `RuntimeMaxSec` 從 active 的單調時間起算。放行前須證明該時間加有效執行上限與強制終止餘裕早於原截止，再重驗授權並放行一次。限制啟動與停止時間，關閉自動重啟及被解析程序延長期限的管道。[systemd 255 計時原始碼](https://github.com/systemd/systemd/blob/v255/src/core/service.c#L554-L565)／[終止設定](https://www.freedesktop.org/software/systemd/man/255/systemd.kill.html)
3. 核對啟動請求已終結且不會晚到建立、對應程序群已清空、通道及暫存資源已關閉，才算回收完成。Parser 在讀取 PDF 前，於同一程序裝上原絕對截止的核心 `SIGKILL` 計時器，再以 seccomp 封住計時器修改、exec 及程序分支。即使 manager 停擺，已放行的 Parser 仍有核心期限。若停擺發生於 READY 前，未放行與是否已回收各自查核。證據不足時保留 `cleanup_unknown` 並阻擋重領與寫回，取得原請求及資源回收證據才解除。[Linux seccomp](https://man7.org/linux/man-pages/man2/seccomp.2.html)／[systemd 255 D-Bus 工作狀態](https://www.freedesktop.org/software/systemd/man/255/org.freedesktop.systemd1.html)
4. 直接在選定部署的正式 Launcher 與 Worker 路徑做隔離驗收。覆蓋原截止及晚回覆、放行前撤權與零 PDF、Broker 死亡、在途重新驗證失敗、監督失聯、故障後重啟與精確回收。保留既有 MinIO 閘門與 PostgreSQL 授權／寫回測試，完成受影響回歸與雙角色實作複驗。

### Linux 部署邊界

- 首版使用 Linux x86-64、systemd system manager 與 cgroup v2。固定啟動程式安裝於 `/usr/local/libexec/eaia-index-parser-systemd`，從 `apps/api/pdf_parser.Dockerfile` 的 `systemd-rootfs` 目標取得驗證過的映像，以不可變 Image ID 匯出至 `/usr/local/lib/eaia-index-parser/rootfs`。兩者及所有父目錄由 root 管理，部署帳號以外不得改寫。更新根目錄前須確認 Parser 程序及啟動請求均已排空。
- 只為專用 Worker 身分授權呼叫上述固定程式，使用 `NOPASSWD` 與 `NOSETENV`，並針對該程式停用 `use_pty`、`log_input` 與 `log_output`。Worker 不取得 Docker socket、任意 `systemctl` 管理權或其他 sudo 授權。PDF 與 Parser 輸出只走私有管線。
- `/var/lib/eaia-index-worker` 為專用 Worker 所有、`0700` 的持久目錄。部署時預建 `0600` 的 `worker.lock`。首版只部署一台 Worker 主機，所有索引領用共用該檔案鎖及同一組受限資料庫角色。`parser.pending` 記錄原開機、unit 及工作身分。未知時啟動即拒絕領用。禁止以檔案不存在、租約已過期或單一空列舉作為手動解封依據。操作人員須先確認原開機已終止，或能證明特定請求與資源均已結案，再依主資料庫工作狀態對帳。
- 可信部署層以 `IndexWorkerDeployment` 組合現有 `create_index_engine` 建立的 Broker／Writer engine、該租戶的 `StorageConfig` 及租戶 ID，再呼叫 `run_job(job_id, deployment=deployment)`。工作訊息只帶 `job_id`。未注入部署設定時拒絕領用。隔離驗收使用 `python3 -B scripts/testing/run_index_e2e_isolated.py --systemd-parser`。

## 原始契約與方案範圍

[索引授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md) 要求許可綁定工作及授權世代、原硬截止、有界重驗、可信強制終止與回收、結果不明時對帳，以及 Parser 不持有資料庫、MinIO 或 Docker 憑證。ADR 允許已核發許可在撤權後於其硬截止前執行；不要求撤權回應時所有在途工作已排空。

持久 intent 資料表、專用狀態機及特定 IPC 交握是候選實作，並非原始契約指定的獨立驗收條件。採其他方案時仍須以實際故障測試證明同等結果，不能以方案名稱代替回收證據。

## 2026-11-28 成熟機制查核紀錄

systemd 的 [RuntimeMaxSec](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) 與 [KillMode=control-group](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html) 可限制其管理的服務與程序群。本機 WSL 實測 PID 1 為 systemd 255，但 Docker daemon 為 Docker Desktop。WSL 的 cgroup 不會因為停止 Docker CLI 就自動證明另一 daemon 的容器已終止。

2026-11-28 在 WSL 實際執行一次性 user service：`systemd-run --user --quiet --wait --collect --property=PrivateNetwork=yes --property=NoNewPrivileges=yes --property=RuntimeMaxSec=2s /usr/bin/true`，結束碼 0。此結果僅確認最小服務能啟動，未證明網路隔離、截止強殺或 Parser 等效隔離；不作為放行依據。`RuntimeMaxSec` 從服務進入 active 時起算，不能把建立前的剩餘秒數直接當成原許可截止，須先驗證 manager 計時與原截止的關係。

同日執行 `python3 -B scripts/testing/pdf_sandbox/systemd_runtime_probe.py`，3 秒上限的合成服務在 3.325 秒後結束，主程序及其子程序均不再存活、unit 已回收。此測試只涵蓋 WSL user manager 自身管理的合成程序，未證明 Parser 隔離、Docker 資源回收或與原許可截止的對齊。

Kubernetes [Job activeDeadlineSeconds](https://kubernetes.io/docs/concepts/workloads/controllers/job/#job-termination-and-cleanup) 可作為另一候選，但引入 Kubernetes 超出目前 Compose 部署；亦須另驗無法聯絡節點、既有許可硬截止、資料授權與回收，不能直接宣稱符合契約。

## 原隔離 Compose 整合計畫

以下保留 2026-11-28 的規劃背景。現行部署及驗收依上方 Linux systemd 決策。

1. 延用現有 PostgreSQL、MinIO、Redis 及 Migration；建立僅供隔離測試的 Worker 組態與合成租戶、獨立 Broker／Writer 登入、單租戶唯讀 MinIO 權限。不得使用正式憑證。
2. 將受控 Broker、下載啟動器及 Parser 實際映像連接至 Worker；Parser 無網路、無憑證、無 Docker socket，使用不可變映像及既有限制。
3. 對比可由服務管理器直接管理的隔離 Parser 與 Docker daemon 方案，驗證原始絕對截止、啟動結果不明、Broker／監督者死亡、daemon 失聯與精確回收。未知結果維持封閉，不盲目重試或寫回；新增儲存或狀態機只在等效方案確有需要時納入。
4. 以獨立 Compose project、合成文件與隔離資料庫執行完整工作入口、撤權／逾期、跨租戶、錯誤及回收測試；記錄映像、版本、指令與清理結果。不得刪除既有開發 Volume。
5. 完成適用的雙角色獨立審查與原定回歸後，才評估如何讓部署組態啟用入口；正式資料、發布版本與 Cleaner DELETE 仍依各自契約處理。
