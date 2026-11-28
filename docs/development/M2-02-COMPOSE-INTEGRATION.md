# M2-02 隔離部署整合計畫

狀態：規劃中，尚未部署或驗收。正式 Worker 入口仍停用。

## 原始契約與方案範圍

[索引授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md) 要求許可綁定工作及授權世代、原硬截止、有界重驗、可信強制終止與回收、結果不明時對帳，以及 Parser 不持有資料庫、MinIO 或 Docker 憑證。ADR 允許已核發許可在撤權後於其硬截止前執行；不要求撤權回應時所有在途工作已排空。

持久 intent 資料表、專用狀態機及特定 IPC 交握是候選實作，並非原始契約指定的獨立驗收條件。採其他方案時仍須以實際故障測試證明同等結果，不能以方案名稱代替回收證據。

## 成熟機制的適用範圍

systemd 的 [RuntimeMaxSec](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) 與 [KillMode=control-group](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html) 可限制其管理的服務與程序群；[systemd-run](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html) 可建立暫時服務。本機 WSL 實測 PID 1 為 systemd 255，但 Docker daemon 為 Docker Desktop。WSL 的 cgroup 不會因為停止 Docker CLI 就自動證明另一 daemon 的容器已終止。因此 systemd 必須管理實際執行 Parser 的程序群，或另有證據證明 Docker 端生命週期與未知結果可安全對帳；目前尚未驗證任何一種整合。

2026-11-28 在 WSL 實際執行一次性 user service：`systemd-run --user --quiet --wait --collect --property=PrivateNetwork=yes --property=NoNewPrivileges=yes --property=RuntimeMaxSec=2s /usr/bin/true`，結束碼 0。此結果僅確認最小服務能啟動，未證明網路隔離、截止強殺或 Parser 等效隔離；不作為放行依據。`RuntimeMaxSec` 從服務進入 active 時起算，不能把建立前的剩餘秒數直接當成原許可截止，須先驗證 manager 計時與原截止的關係。

同日執行 `python3 -B scripts/testing/pdf_sandbox/systemd_runtime_probe.py`，3 秒上限的合成服務在 3.325 秒後結束，主程序及其子程序均不再存活、unit 已回收。此測試只涵蓋 WSL user manager 自身管理的合成程序，未證明 Parser 隔離、Docker 資源回收或與原許可截止的對齊。

Kubernetes [Job activeDeadlineSeconds](https://kubernetes.io/docs/concepts/workloads/controllers/job/#job-termination-and-cleanup) 可作為另一候選，但引入 Kubernetes 超出目前 Compose 部署；亦須另驗無法聯絡節點、既有許可硬截止、資料授權與回收，不能直接宣稱符合契約。

## 隔離 Compose 整合順序

1. 延用現有 PostgreSQL、MinIO、Redis 及 Migration；建立僅供隔離測試的 Worker 組態與合成租戶、獨立 Broker／Writer 登入、單租戶唯讀 MinIO 權限。不得使用正式憑證。
2. 將受控 Broker、下載啟動器及 Parser 實際映像連接至 Worker；Parser 無網路、無憑證、無 Docker socket，使用不可變映像及既有限制。正式 `run_job()` 不因測試組態而開放。
3. 對比可由服務管理器直接管理的隔離 Parser 與 Docker daemon 方案，驗證原始絕對截止、啟動結果不明、Broker／監督者死亡、daemon 失聯與精確回收。未知結果維持封閉，不盲目重試或寫回；新增儲存或狀態機只在等效方案確有需要時納入。
4. 以獨立 Compose project、合成文件與隔離資料庫執行完整工作入口、撤權／逾期、跨租戶、錯誤及回收測試；記錄映像、版本、指令與清理結果。不得刪除既有開發 Volume。
5. 完成適用的雙角色獨立審查與原定回歸後，才評估如何讓部署組態啟用入口；正式資料、發布版本與 Cleaner DELETE 仍依各自契約處理。
