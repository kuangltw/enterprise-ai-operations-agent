# PDF sandbox 隔離原型與合成測試

此目錄只供單次合成資料實驗，**不是正式 Parser 服務，也不得接入 Worker**。目前以 WSL Ubuntu 的 `/usr`、`/lib`、`/lib64` 唯讀掛載形成實驗環境；這些宿主目錄並非固定、經驗證且不可變的 root filesystem。正式部署的檔案、權限與程序隔離仍未驗證。

## 合成 HTTP 啟用閘門（2026-11-27）

`synthetic_http_gate_child.py` 與 `test_synthetic_http_gate.py` 僅在 Linux／WSL 以合成身分、私有 `SOCK_SEQPACKET` 與受控 loopback HTTP 服務測試一次性閘門。child 的固定 READY 只證明到達測試窗口，**不是**身分認證或正式啟動授權。測試分別查核連線、接收位元組、固定 GET、直接子程序回收和測試服務停止；不接 MinIO SDK、Docker 或正式 Worker。

在專案根目錄執行：

```bash
python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p test_synthetic_http_gate.py -q
```

主代理與測試角色於 WSL 各執行 **10 tests OK**；架構及安全角色限定複驗通過。合法 activation 已排入後 sender EOF 不代表撤銷；尚未驗證真正父程序死亡、`Popen()` 有界性、獨立 supervisor、晚到 Docker create、MinIO SDK 或正式資料隔離。不可依此解除啟動窗口 P1。

## 執行方式

在 WSL Linux 環境，使用 Bubblewrap、libseccomp、x86-64 Python 3，先取得官方 `pypdf-7.1.0-py3-none-any.whl` 至臨時目錄並核對：

```text
SHA-256: 47cca6b24bdcf4c4d65b5f7b8b972535c61710a061261e737688777cfd9a7bfb
```

Launcher 會再次核對該摘要；請不要將 wheel、真實文件或憑證放入 Repository。於專案根目錄執行：

```bash
python3 -B scripts/testing/pdf_sandbox/experiment.py /絕對路徑/pypdf.whl -v
python3 -B scripts/testing/pdf_sandbox/security_experiment.py /絕對路徑/pypdf.whl -v
```

兩項實驗只使用程式產生的合成 PDF 或合成 syscall 探針。Security 實驗的反事實對照會在**單次隔離測試**中暫時移除本層 seccomp filter，並以無副作用的錯誤參數執行系統呼叫；不得用此對照處理文件。Fork／vfork 對照會建立並等待單一合成子程序；vfork 子程序直接以原生碼退出。

## 2026-11-16 本機證據與限制

- 在 WSL Ubuntu、Bubblewrap 0.9.0，以固定摘要 pypdf 7.1.0 wheel 執行真實解析：`experiment.py` **3 passed**，涵蓋單頁、多頁 Flate、CJK ToUnicode、壓縮 xref stream、損毀及無文字 PDF。
- `security_experiment.py` **7 passed**：本層預設 KILL filter 對 `execve`、`execveat`、`io_uring`、`ptrace`、`process_vm`、`clone`、`clone3`、`fork`、`vfork`、`socket`、`socketpair`、`unshare`、`setns`、`mount` 及 x32／i386 ABI 探針的測試結果為程序終止。每項在目標呼叫前輸出固定 marker；無本層 filter 的對照能返回，或能建立並回收合成子程序，套用 filter 的相同準備程序亦以允許的原生 `getpid` 通過。這並非所有可能 syscall 的窮盡證明。
- Ready 後的合成探針觀察 `NoNewPrivs=1`、`Seccomp=2`、單一執行緒，僅 stdin／stdout pipe 與 stderr `/dev/null`。這是單次環境觀察，不等同部署政策或其他工作階段的持續證據。
- 實驗 filter 現以 syscall 參數限制，禁止套用後透過 `mmap`／`mprotect` 新增 `PROT_EXEC`；合成正反對照皆通過，真實 Parser 合成文件測試亦通過。套用 filter **之前**既有的可執行映射仍可執行，且 `openat`、`ioctl`、`prlimit64` 等安全界線仍須獨立審查，不得據此宣稱完整防逃逸。
- 尚待不可變 rootfs、可信執行環境與憑證隔離、完整時間／資源耗盡、輸入輸出上限與中斷清理、Launcher 啟動各時點 SIGKILL、實際部署角色及獨立安全複驗。失敗或證據不足時 Worker 入口須維持封閉。
