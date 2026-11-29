# 當前交接摘要

更新：2026-11-29。開發分支為 `dev/m2-02-wip`。恢復時先核對 HEAD、工作樹及 [PROGRESS.md](PROGRESS.md)。

## 狀態及阻礙

- 2026-11-29：主人核准 Linux systemd 直接監督 Parser 的驗收部署，Worker／Broker 同處 Linux，沿用原硬截止與可確認回收契約。Docker Desktop 不再是正式 Parser 路徑。systemd、核心計時器及跨 Worker 重啟的持久封鎖已整合，部署與故障處置見 [整合決策](M2-02-COMPOSE-INTEGRATION.md)。
- 正式 systemd 路徑已有實際 PostgreSQL／MinIO 隔離寫回、READY 後撤權零 PDF、剩餘期不足拒絕、Broker 死亡及管理查核遺失的證據。Linux 另驗證核心強殺與實際 namespace、唯讀目錄及 cgroup 設定。各證據的精確範圍見 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)。
- 2026-11-28：MinIO 閘門與父程序死亡防護已提交 `0dd4120`；Worker 隔離組態及逾時 Session 所有權修復已提交 `6fd7e74`。

- M1 有條件驗收通過。M2-02 的 Parser 啟動及回收 P1 在選定的 Linux systemd 路徑完成本機隔離驗收。實際部署環境仍須核對專用帳號、私網端點、不可變執行根目錄與持久封鎖。
- 歷史 Docker supervisor 證據限於 inert 容器。未終結的 Docker 建立請求及失聯 daemon 仍無法確認回收，Docker 路徑限於隔離回歸。
- `run_job()` 只接受可信部署層注入的 `IndexWorkerDeployment`，並固定使用 systemd。工作訊息只提供工作 ID，無部署設定時拒絕領用。未部署正式環境，Cleaner DELETE 與版本發布仍受各自契約限制。
- 原始授權 ADR 的硬截止、強制終止及可確認回收要求維持；不可把清理未知當成功。
- MinIO Launcher 維持無憑證子程序、READY 後重驗及一次性交付。既有撤權案例證明零下載連線，且清理後取消租約。父子程序均以資料放行前的原硬截止為上限，仍定期向資料庫重驗。

## 本機結案與後續整合

- 功能驗收基準為 `01c4c79`。`docs/code-maintainability` 的 `bd7b6bd` 已是其祖先，適用的註解已整合。結案提交校正少量 Docker 與 Worker 註解，驗證方法見 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)。
- 等待授權後推送 `dev/m2-02-wip` 並建立指向 `main` 的 PR。合併前須完成：1) Codex 額度恢復後之 `gpt-6.1-sol / high` 最終覆核（涵蓋 `0016`、Broker 租約取消接線及本次 P2 修正）；2) 於目標／臨時 Linux systemd 環境補跑新增的 3 項正式 systemd 故障 E2E（[TEST_EVIDENCE.md](TEST_EVIDENCE.md)）；3) 確認候選提交的 PR 檢查與 Gitleaks。詳見 [驗收與整合條件](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29)。
- 技術債登錄（不阻擋本機結案）：`document_index_worker.py` 保留供舊單元測試之 4 參數 `SqlIndexDatabase` 與 `_supervise_download`；`index_systemd_parser.py` `20.5s` 檢查與 `RuntimeMaxSec=20s + TimeoutStopSec=2s` 理論停止窗差異。
- 正式部署前依 [Linux 部署邊界](M2-02-COMPOSE-INTEGRATION.md#linux-部署邊界) 補核目標環境。管理查核失聯或原請求未結案時維持領用封鎖。
- M2-03 暫緩。確認 M2-02 已合併至 `main` 後，才從最新 `main` 建立 `dev/m2-03`，開始 Embedding 與 Qdrant 向量索引。

參閱 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)、[PROGRESS.md](PROGRESS.md) 與 [授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)。任何新證據、風險或相依變更均須更新摘要，不得沿用失效的結果。
