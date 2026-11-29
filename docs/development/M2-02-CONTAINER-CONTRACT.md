# M2-02 固定容器觀察契約

日期：2026-11-23。狀態：純資料切片已實作、測試，Architect 與 Security Reviewer 獨立複驗通過。**沒有 Docker adapter、啟動授權或真實清理放行。**

## 目的與範圍

沿用 [容器邊界提案](M2-02-STAGE-PROTOCOL.md)，先建立固定的合成 sleep canary profile（探針規格）與不可變觀察資料核對。首版不接受任意命令、宿主路徑、掛載或額外 Docker 選項；[純記憶體 ledger](M2-02-LEDGER-CONTRACT.md)已另成切片，外部監督與持久化仍未實作。

假設呼叫端已獨立取得可信預期 Engine／Image ID。純資料相符不證明來源真實，也不能證明核心資源限制已生效、外部監督已接管或程序群組已清空。即使比對成功，`start_authorized` 仍固定 False。

風險初評：隔離安全與復原強制升級；沒有 Migration／資料約束、跨三模組／重要 API 或不明規格加分，共 0 分。Architect 與 Security Reviewer 已完成前置審查；本輪先採 Architect 的最小固定規格，後續差異仍須兩角色複驗。

## 技術與檔案

- Python 3.12、標準函式庫，沿用 frozen dataclass 與固定錯誤訊息風格；不新增套件。
- 實作：`scripts/testing/pdf_sandbox/cleanup_container_spec.py`。
- 測試：`scripts/testing/pdf_sandbox/test_cleanup_container_spec.py`；只用合成資料，不匯入或呼叫 Docker／程序／信號。
- 相關入口 `run_stage`、Launcher、Bootstrap、Worker、正式 Migration 均不變。

```bash
python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p test_cleanup_container_spec.py -v
python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p 'test_cleanup*.py' -v
```

## 固定介面與資料

`ExperimentSpec(experiment_id, engine_id, image_id, context='desktop-linux', endpoint='npipe:////./pipe/dockerDesktopLinuxEngine')`：experiment_id 僅接受 32 位小寫十六進位，Engine ID 為非空、至多 128 字元且無空白／控制字元的不透明字串；Image ID 為 `sha256:` 加 64 位小寫十六進位。context／endpoint 只接受上述本機 Windows profile，不能以規格與觀察一起改成遠端繞過。

`CreatedContainerObservation(experiment_id, context, endpoint, engine_id, image_id, container_id, status, profile)`：全部為 immutable（不可變）純資料；Container ID 必須是完整 64 位小寫十六進位，status 必須是 created。缺欄位／未知建構參數拒絕；profile 使用下列 `CanaryProfile`，不接受可變 list／dict／巢狀可變資料或任意物件。

`sleep_canary_profile() -> CanaryProfile` 產生唯一固定 profile；`check_created_experiment(spec, observation) -> SpecCheck` 逐項核對 metadata 與 profile。類型不得隱式轉換，bool 不得冒充整數，所有 tuple 元素及順序均精確相符。比對錯誤只拋固定 `ExperimentSpecError`，不保存／輸出原始觀察、環境或路徑。

`SpecCheck(container_id)` 回傳 result 固定 created_spec_match，start_authorized 固定 False（兩者 init=False），不能由呼叫端透過建構參數改寫。它只表示這組合成資料符合固定規格，不是 Docker 操作憑證。

## CanaryProfile 固定值

| 欄位 | 固定值 |
|---|---|
| user | `65534:65534` |
| entrypoint | `('/usr/local/bin/python3', '-I', '-B', '-c')` |
| cmd | `('import time; time.sleep(2)',)` |
| working_dir | `/tmp` |
| env | `(('PATH','/usr/local/bin:/usr/bin:/bin'), ('LANG','C.UTF-8'), ('LC_ALL','C.UTF-8'))` |
| healthcheck | `('NONE',)` |
| mounts、binds、volumes_from、image_volumes | 空 tuple |
| tmpfs | `(( '/tmp', 'rw,nosuid,nodev,noexec,size=16777216,mode=1777'),)` |
| port_bindings、extra_networks | 空 tuple |
| devices、device_requests、group_add、sysctls | 空 tuple |
| privileged、auto_remove | False |
| read_only_rootfs、init | True |
| network_mode | `none` |
| pid_mode、ipc_mode、uts_mode、userns_mode、cgroupns_mode | `private`（本 DTO 的正規化政策值，非原生 Docker 欄位／預設值） |
| cap_add | 空 tuple |
| cap_drop | `('ALL',)` |
| security_opts | `('no-new-privileges',)` |
| memory、memory_swap | 268435456，兩者相等表示規劃禁用 swap |
| nano_cpus | 500000000 |
| pids_limit | 32 |
| shm_size | 8388608 |
| restart_policy | `no` |
| log_driver、log_options | `none`、空 tuple |

這些固定值是保守的合成測試政策，沒有驗證目前 daemon、映像、user namespace 或 bwrap 是否支援；不相容時不得自動放寬。不可變建構拒絕可變巢狀資料，避免建構後被外部引用改寫。每欄驗證至多涵蓋兩層 tuple（欄位 tuple → pair tuple → 純量），每個 tuple 最多 8 個元素；超出須立即回固定錯誤，不得先遍歷任意深度或寬度。此為驗證成本上限，核對仍要求表列固定值，並不開放額外環境或掛載。

## 測試與退出條件

先新增測試取得 RED，再實作使其通過。須覆蓋完整正向 profile、每個 metadata／政策欄位單獨污染、缺／未知欄位、ID 格式／互換、規格與觀察一起污染、非 created 狀態、環境重複／未知鍵、bool／整數混淆、映像 healthcheck／volume 植入、巢狀可變物件、結果無啟動授權及錯誤無原文。重複核對相同資料應一致，無程序或檔案副作用。

退出條件為全部受影響測試實際通過、兩角色獨立差異複驗完成、完整 Staged Diff／Gitleaks／Hook 通過後中文提交，不 Push。後續 ledger 不能把此成功結果當作監督 ACK。

## 本輪實測與修正證據

- 新測試先因模組不存在而 RED；初次實作後新單檔 8 tests OK、全部 cleanup 64 tests OK。
- 兩角色獨立探針都重現 P2：2,000 層純 tuple 導致驗證遞迴外拋 RecursionError。新增直接在 profile 建構時拒絕的回歸先重現 1 error，再限制兩層／每 tuple 8 項；深層、3 層、內／外層超寬案例均回固定 ExperimentSpecError。
- 最終主代理 WSL 執行完整 cleanup discovery：**65 tests OK（0.021s）**；其中新增容器契約 9 個方法，多個 subtest 逐項污染全部政策及 metadata。
- Architect 與 Security Reviewer 各自獨立執行新單檔：**9 tests OK（各 0.004s）**，並重驗深度／寬度探針及完整差異；P2 均解除、無必要修正項目。
- 實作回合 `01a20735-9ce6-7ab3-9c26-cde0e9e7d079` 實際為 `gpt-6.1-terra`／`medium`；兩審查回合沿用 `01a20632-5836-7822-8250-67819bb6f10a`、`01a20632-3bd3-74c0-b699-82a4e4cf6165`，主代理核對本輪執行紀錄均為 `gpt-6.1-sol`／`high`。
- 沒有操作 Docker、程序或信號；所有驗證仍是合成資料／mock，沒有宣稱原生 inspect、監督接管或核心政策已驗證。

## 未完成邊界與來源

本 DTO **不是原生 Docker inspect JSON parser**。未來 raw adapter 須獨立核對未識別的安全欄位、映像預設值與實際 daemon 身分；不得刪掉危險欄位後投影成安全 DTO。private namespace 的正規化也須有目標平台的實證，不能把空字串或 daemon 預設直接當成符合。

- [Docker create 官方文件](https://docs.docker.com/reference/cli/docker/container/create/)說明 create 不啟動容器；本切片連 create 也不執行。
- [Docker 資源限制](https://docs.docker.com/engine/containers/resource_constraints/)說明 memory／swap 語意；設定值相符不代表已驗證生效。
- [Docker Engine API](https://docs.docker.com/reference/api/engine/version/v1.51/)是未來 wire adapter 的查核來源，本切片沒有宣稱支援此 API 版本或完整原生 JSON。
