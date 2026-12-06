# M2-02 四窗口模擬編排與真實清理邊界

日期：2026-11-23。狀態：模擬切片已實作、測試，Architect 與 Security Reviewer 獨立差異複驗均通過；**真實四窗口及正式 Parser 未放行**。

## 範圍與前置判斷

使用者要求兩項回收缺陷完成後自主接續，至官方適用額度剩餘 ≤15% 停止新工作。`61ba73d` 已保存兩項回收修正及 36 項全模擬測試。本輪發現工作目錄被切回 `main`／`1a2175f`，先核對既有三個未追蹤檔與 WIP 無衝突，再切回 `dev/m2-02-wip`；未覆蓋檔案或修改歷史。

本輪環境：WSL Ubuntu、Python 3.12.3、Linux `6.6.87.2-microsoft-standard-WSL2`、Bubblewrap 0.9.0、Docker Server 29.9.3；pidfd API 可用，`/sys/fs/cgroup` 對目前使用者不可寫。

Architect 與 Security Reviewer 前置審查均要求先做模擬編排。現有 Launcher 的 finally 仍有 `Popen.poll/kill/wait`；測試刺激又包含 60 秒暫停及忙迴圈，身分固定失敗後不能假設一定能安全終止。後代快照也無法證明涵蓋所有稍後出生或已重新掛接的程序。**本輪不修改 Launcher、Bootstrap 或 `run_stage`，不增加真實 adapter、CLI 或呼叫入口。**

風險初評及差異重評：命中復原與安全邊界強制條件；無 Migration／約束、跨三模組／重要 API 或不明規格加分，共 0 分，仍取得 Architect 與 Security Reviewer 前置審查及差異複驗。角色回合沿用 `01a20632-5836-7822-8250-67819bb6f10a`、`01a20632-3bd3-74c0-b699-82a4e4cf6165`；主代理核對本輪 `turn_context` 為 `gpt-6.1-sol`／`high`。

## 已實作的模擬契約

`scripts/testing/pdf_sandbox/cleanup_stage_protocol.py` 只包含 `StageEvidence` 與 `_coordinate_stage`，不匯入程序、信號或 Launcher 模組。僅由模擬測試傳入 supervisor 與 callback：

1. 驗證四個固定 stage、有限的 0～30 秒 reap timeout 及 kwargs 型別；無效輸入在任何副作用前拒絕。
2. supervisor.start 嚴格回傳 `True` 後才觀察指定 stage；非空 handle tuple 才算有觀察集合。
3. 僅當 start 已成功且 supervisor 仍為 running，才呼叫一次 request_stop；信號權限不來自 marker 或觀察 handle。
4. reap、觀察已取得集合是否退出、關閉 observer ledger 各一次。一般例外只保存固定錯誤碼，不保存或輸出原文；nested finally 確保 KeyboardInterrupt／SystemExit 仍進行後續清理並繼續傳出。
5. 空集合的退出事實為 `None`。停止、回收、集合退出或資源關閉任一不明，outcome 均為 `unconfirmed`；全部有限觀察成功也只回報 `observed_only`。

`whole_group_cleanup` 固定 `unproven`，不可由建構參數改為已證明。直接子程序已回收、觀察集合已退出及整組程序清理是不同證據；模擬結果不能取代真實隔離邊界驗證。

測試先因新模組不存在而 RED。主代理在 WSL 執行：

```text
python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p "test_cleanup*.py" -v
Ran 45 tests in 0.024s — OK
```

其中前輪 36 項加新編排 9 個測試方法；參數化 subtest 涵蓋四 stage、無效參數、各步 False／例外／非 bool truthy、同時多錯誤、敏感例外原文與 BaseException。全程使用替身，不建立真實子程序或發信號。

Architect 與 Security Reviewer 各自獨立執行新檔，皆為 **9 tests OK**。Architect 另以全 mock 遍歷 start、await、stop、reap、observe、close 六個中斷點的 KeyboardInterrupt／SystemExit，共 **12 情境通過**；這是額外手動探針，沒有將其計入已保存測試方法數。兩角色均未發現必要修正項目，允許將此模擬切片提交至停用 WIP，不放行真實執行。

## 真實四窗口的後續條件

- 每次實驗需獨立且不可逃出的 container／cgroup 邊界及外部生命週期監督者；先證明失敗與 supervisor 中止時仍有界回收，不能對掃描到的 PID 補發信號。
- 控制 pipe 只由 supervisor 持讀端、直接 Launcher 持寫端；不得把控制 fd 傳給 bwrap／Parser。固定白名單環境、絕對 argv、私有臨時來源及固定 wheel 摘要。
- marker 須有限長度、ASCII、嚴格順序、期限與 EOF 規則；只作測試時點提示，不證明程序身分、可信 READY 或隔離成功。後續純資料 parser 已另行實作，尚未接入真實 fd 或此編排 callback，見下節。
- 真實 adapter 不得引入數字 PID kill、killpg、另外的 poll／wait／communicate 或背景 reaper；任何 owner／fd 清理不確定均不得自動重試或假報成功。
- 真實 adapter 完成後仍需獨立 Sol High 複驗才可考慮接線；Worker、正式 Migration、MinIO DELETE 與正式 Parser 不在本輪授權範圍。

## 後續純資料 marker 契約

模擬編排已保存於 `c498220`。後續新增 `cleanup_control_protocol.py` 與 `test_cleanup_control_protocol.py`；沒有 OS／fd／程序或時鐘 adapter，不改舊 `_read_control` 及 `run_stage`。

`ControlMarkers(stage, deadline)` 只接受四個固定 stage；呼叫端以同一可信單調時鐘提供 `feed(data: bytes, now=...)` 及 `finish(now=...)`。協定必須精確為 `spawn:<PID>\nstage:<expected>\n` 兩行，PID 為 1～2147483647 的正整數、不得有前導零。PID 始終只是觀察提示，不證明身分或授與信號權限。

每行最多 128、總計最多 256 bytes；先檢查剩餘長度才複製，不做隱式轉型或容錯解碼。只接受實際 bytes，拒絕錯序、重複、錯 stage、空白、CRLF、NUL、非 ASCII、額外資料及不完整 EOF。feed 不回傳 PID，只有成功 finish 回傳不可變 `ControlObservation`。

deadline／now 須為有限且非負的 int／float，deadline 必須大於零；bool、非數字、NaN、無限大及轉換溢位皆拒絕。now 可相等但不可倒退，等於 deadline 即逾時；空 feed 也受限制。任何錯誤永久封閉該實例，完成後也不得重播；錯誤僅有固定 `ControlProtocolError` 訊息，不攜帶控制資料原文。

測試先因模組尚不存在而 RED；實作後主代理在 WSL 執行同一 cleanup discovery，**56 tests OK（0.027s）**，其中新增 11 個 marker 測試方法與每個切點、逐 byte、多種負向輸入及時間邊界 subtest。這只證明資料格式契約，真實控制通道、來源可信度、期限執行與程序清理仍待驗。

Sol High Security Reviewer 最後差異複驗 **PASS，無必要修正**；獨立執行新單檔 **11 tests OK（0.002s）**，另以 256 種尾隨 byte、1 MiB 輸入與超大 PID 共 **258 個負向探針通過**。這些額外探針未計入已保存測試方法數；確認新模組只有 dataclasses／math 匯入、只有測試引用，真實入口未改。

## 下輪提案：容器內實驗、容器外監督

此節最初於額度警戒時保存為 Architect 提案。**後續已取得安全前置審查，完成[固定容器觀察契約](M2-02-CONTAINER-CONTRACT.md)的純資料切片與兩角色複驗；仍未執行 Docker 實驗、建立 ledger／外部監督或放行真實四窗口。** 下列完整容器生命週期條件仍是未實作提案，不能由 DTO 比對結果推定已完成。

主代理唯讀 Docker info：SecurityOptions 為 `seccomp,profile=builtin` 與 `cgroupns`、cgroup v2、driver cgroupfs。這不是正式部署隔離證據；未測 bwrap 在下列政策下的相容性。

- 固定平台對應的本機 Docker context／endpoint、Engine ID 及完整映像 ID，禁止依可變 tag 自動取新映像。後續操作只使用本次 create 取得且核實的完整 Container ID，不回退名稱、短 ID 或掃描 PID。
- 外部監督者先存受保護的建立意圖、實驗識別、固定目標與期限；create 後保存完整 ID，重新 inspect 核對政策，監督接管成功才允許 start。不得使用自動移除來抹除證據；create／start 回覆不明先對帳，不盲目重送。
- 規劃非 root、無網路、唯讀 rootfs、cap-drop ALL、no-new-privileges、固定 CPU／記憶體／swap／PID 與 tmpfs 上限、環境白名單及無自動重啟。只掛最小合成輸入與固定程式的唯讀路徑，不掛 Docker socket、憑證、宿主根目錄或控制設定；不使用 privileged、add-capabilities、host PID／network。
- 容器內信號仍只經既有 supervisor 對自己的直接 Launcher；外部監督只持完整容器 ID，不採用 marker 中的 PID。測試主程序被中止後，外部監督仍須獨立到期處理；主程序 finally 不能取代它。
- daemon 失聯、監督中止、建立或啟動結果不明時，保留 ledger、完整 ID（若已知）、期限及最後確認狀態，標記 create_unknown／cleanup_unknown。正常移除也只能針對核實且已停止的本次容器，不 prune、不強制移除、不清除 volume。
- 分開記錄直接子回收、觀察集合退出、容器停止、容器移除與 runtime 群組為空。最後一項沒有可信 runtime／cgroup 證據時仍未知，不能以容器退出碼或移除成功推定全部程序已回收。

待驗矩陣：create 前失敗、create 已完成但 ID／回覆遺失、監督未接管、start 回覆遺失、marker 缺失／偽造／超量／逾時、四個處理窗口、測試主程序中止、監督者中止、daemon 失聯及停止／移除結果不明。每項須證明沒有猜測目標、盲目重試或未知誤報成功。

未驗假設包含：上述最小權限是否允許 bwrap、固定映像是否有必要依賴，以及監督者獨立存續／重啟對帳。現有 Parser 映像不能直接當作具備 bwrap 的證據；不相容時拒絕，不能以提權或放寬政策補救。

**下一個最小切片**：先完成本提案的安全審查，再以純資料與 mock 建立容器規格、inspect 核對及 ledger 狀態轉換，覆蓋完整 ID 與 create／start 結果不明。無 Docker adapter、不啟動容器；通過後才另行設計合成 sleep 的外部監督驗證，最後才考慮真實 bwrap 四窗口。

## 官方來源

- [Linux pidfd_open(2)](https://man7.org/linux/man-pages/man2/pidfd_open.2.html)：未回收的直接子程序在特定 SIGCHLD／wait 前提下可固定身分；pidfd 可讀代表退出，不等同完成 wait 回收。
- [Bubblewrap 0.9.0 選項文件](https://github.com/containers/bubblewrap/blob/v0.9.0/bwrap.xml)：`--die-with-parent` 的程序終止語意不構成本專案完整生命週期與回收證據。
- [Linux cgroup v2](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html)：程序群組及 `cgroup.kill` 有各自的核心介面與競態契約；本機未取得可寫委派，故未實作或執行此操作。
