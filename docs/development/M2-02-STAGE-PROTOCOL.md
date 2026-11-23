# M2-02 四窗口模擬編排與真實清理邊界

日期：2026-11-23。狀態：模擬切片已實作、測試，Architect 與 Security Reviewer 獨立差異複驗均通過；**真實四窗口及正式 Parser 未放行**。

## 範圍與前置判斷

主人要求兩項回收缺陷完成後自主接續，至官方適用額度剩餘 ≤15% 停止新工作。`61ba73d` 已保存兩項回收修正及 36 項全模擬測試。本輪發現工作目錄被切回 `main`／`1a2175f`，先核對既有三個未追蹤檔與 WIP 無衝突，再切回 `dev/m2-02-wip`；未覆蓋檔案或修改歷史。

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
- marker 須有限長度、ASCII、嚴格順序、期限與 EOF 規則；只作測試時點提示，不證明程序身分、可信 READY 或隔離成功。嚴格 parser 尚未實作。
- 真實 adapter 不得引入數字 PID kill、killpg、另外的 poll／wait／communicate 或背景 reaper；任何 owner／fd 清理不確定均不得自動重試或假報成功。
- 真實 adapter 完成後仍需獨立 Sol High 複驗才可考慮接線；Worker、正式 Migration、MinIO DELETE 與正式 Parser 不在本輪授權範圍。

## 官方來源

- [Linux pidfd_open(2)](https://man7.org/linux/man-pages/man2/pidfd_open.2.html)：未回收的直接子程序在特定 SIGCHLD／wait 前提下可固定身分；pidfd 可讀代表退出，不等同完成 wait 回收。
- [Bubblewrap 0.9.0 選項文件](https://github.com/containers/bubblewrap/blob/v0.9.0/bwrap.xml)：`--die-with-parent` 的程序終止語意不構成本專案完整生命週期與回收證據。
- [Linux cgroup v2](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html)：程序群組及 `cgroup.kill` 有各自的核心介面與競態契約；本機未取得可寫委派，故未實作或執行此操作。
