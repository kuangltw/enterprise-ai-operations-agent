# M2-02 私有臨時目錄儲存能力探針

日期：2026-11-23。狀態：**已完成雙角色 `pro` 唯讀替代審查複驗 PASS，且於真實 WSL Ubuntu 環境單次 `--execute` 實測通過（`passed` / `complete`，無 `/tmp` 殘留）**。接續 `4c4588b` 的[唯讀查核](M2-02-STORAGE-PREFLIGHT.md)。此為合成能力實驗，不是 checkpoint store。

## 審查修正、複驗與真實 `--execute` 實測結果

在 Antigravity CLI（Gemini 4 Hydrogen (Medium)）環境下，依使用者授權以強制唯讀自訂子代理 `agy-architect` 與 `agy-security-reviewer`（`Model: pro`）替代 `gpt-6.1-sol / high` 進行獨立審查：

1. **首次審查（REQUEST CHANGES）**：指出失敗清理狀態機未涵蓋已確認回收的失敗路徑、缺固定原因碼、`main(["--execute"])` 未攔截 `ProbeError`、`_child_lock_test()` 快速退出競態與 `reap(5)` 短路、`rmdir` 前先關 `directory_fd`、匯入期觸及 DrvFS，以及 `_verify_ext4`／`run_probe` 缺乏模擬測試。
2. **修正與複驗（雙角色 PASS）**：完成修正並僅為 `DirectChildSupervisor` 新增唯讀 `@property returncode`；移除測試對 `_verify_ext4` 的全 mock，補齊 `0xEF53` + `mountinfo`、`_read_proc_mountinfo`、`run_probe()` 全步驟與失敗／競態／不重試測試。單檔 **10 tests OK（0.141s）**、全 cleanup **98 tests OK（0.082s）**，雙角色獨立複驗均為 **PASS**（已於 `dc0b084` 提交本機）。
3. **單次真實 `--execute` 實測通過**：
   - 先前於終端沙箱內執行時回傳 `preflight_rejected`（exit 1，顯示沙箱環境主動 fail-closed）。
   - 經使用者授權於非沙箱真實 WSL Ubuntu 環境執行一次 `python3 -B scripts/testing/pdf_sandbox/storage_capability_probe.py --execute`，exit code `0`，輸出：`{'probe_outcome': 'passed', 'probe_reason': None, 'cleanup_outcome': 'complete', 'cleanup_reason': None, 'artifact': None}`。
   - 依契約本實驗已一次完成驗證；**仍不構成 durable intent、防回滾、真正 CAS、全域單寫入者或正式 Parser 隔離證據**。

| 本機檔案（已納本輪提交） | SHA-256 |
|---|---|
| `scripts/testing/pdf_sandbox/storage_capability_probe.py` | `08bd31aef6a0156db6db05a6f6a8ce7c67dd0260b3fded0de0d521cf19ac7781` |
| `scripts/testing/pdf_sandbox/test_cleanup_storage_probe.py` | `5cd47d69ca6634dbb4b574844094024e660489588ad2fc9b9ce5f0fcb109f1a0` |

## 範圍與風險

命中並行／復原／清理及隔離安全強制條件，加分 0；Architect 與 Security Reviewer 已分別提出前置設計，實作後、執行與提交前需完成兩角色差異複驗。沿用具名 Sol High 角色，implementer 只寫新 `storage_capability_probe.py`、tester 只寫 `test_cleanup_storage_probe.py`。

只使用 WSL Ubuntu 原生 ext4 的 `/tmp`，不得接受呼叫端路徑或使用 DrvFS。沒有 Docker、Parser 接線或持久化授權。預設 CLI 不執行，必須明示 `--execute`；import 無副作用。正式呼叫前置檢查 non-root、有效／真實 UID 相同，`/` 與 `/tmp` 的 fd 為 root 擁有、非 symlink 目錄且預期 mode（0755／1777），根／tmp 的 POSIX ACL／default ACL 若存在或無法核對即拒絕。確認 ext4，不能只據目錄 mode 通過。

## 固定實驗

1. 以根 dirfd 相對開啟 tmp，O_DIRECTORY／O_NOFOLLOW／O_CLOEXEC 固定身分；隨機 32 位小寫 hex 專用名稱，以 mkdir 原子建立 0700 私有目錄。新目錄不可由其他 UID 存取；開啟 dirfd 後核對 owner／mode／device／inode／ACL，拒絕名稱替換。
2. 只有 `writer.lock`、`record.tmp`、`record.json` 三個相對名稱；新檔一律 O_CREAT／O_EXCL／O_NOFOLLOW／O_CLOEXEC、0600，核對 regular file／UID／單一 hard link／device／inode。鎖檔整輪不得替換；先測重複獨占建立被拒絕且原始身分不變。
3. 父以 nonblocking exclusive flock 持鎖。固定可信 Python 子程序僅繼承私有 dirfd，不繼承父 lock fd；獨立 open 同一鎖檔，核對相同 device／inode，LOCK_EX|LOCK_NB 須得到預期衝突。父解鎖後用第二個同型子程序確認可取得，皆須確認退出並回收。子程序只輸出固定 exit code，使用白名單環境。
4. 重用已審 DirectChildSupervisor 的直接子程序身分／pidfd 與有界 reap；不使用 subprocess.run(timeout) 的自動數字 PID 終止。子程序未確認回收即 unknown，不清理它可能仍使用的產物。不得新增 PID 掃描或發信號路徑。
5. 先建立短小合成 A 於 record.json 並保留讀 FD；另將 B 完整寫入 record.tmp（內容均不超過 4096 bytes），file fsync → 同目錄 atomic replace → directory fsync。依名稱有界讀回 B，舊 FD 仍讀 A。只驗本次操作，不驗崩潰或斷電。
6. 分開回報 probe_outcome 與 cleanup_outcome。成功後或已確認沒有活躍子程序的失敗路徑，只有在相關檔案 fd 關閉成功、目錄／檔案身分吻合時，逐一 unlink 自有固定名稱，再用 tmp dirfd 移除自有空目錄；私有／父目錄 fd 保留至相對清理完成，再各關閉一次。不能遞迴、glob、掃描或重試 close／rename／fsync／清理。任何身分／關閉／子程序疑義均保留精確自有路徑並回 unknown，不宣告清理成功。

失敗只回固定原因碼，不含底層例外 payload／鏈或原始資料。報告可含本次自有隨機目錄與必要身分，不能列其他私人內容。即使所有操作成功，也不構成 durable intent、防回滾、真正 CAS、全域單寫入者或正式 Parser 隔離證據。

## 驗證

先以測試確認無 module 的 RED，再驗 import 無 I/O、CLI 預設不執行、root／身分不符／前置條件不明拒絕且不 mkdir；通過兩角色靜態複驗後只做一次真實 `--execute`。若不滿足條件，不改權限、不換路徑或重試。只有結果明確才能記成功；機密掃描與 Hook 通過後中文提交，不 Push。

來源：[flock(2)](https://man7.org/linux/man-pages/man2/flock.2.html)記載鎖綁定 open file description，因此需要獨立 open；[fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html)區分檔案與目錄同步。本契約另加實驗歸屬、有限輸入及精確清理條件。

[statfs(2)](https://man7.org/linux/man-pages/man2/statfs.2.html)的 0xef53 是 ext2／ext3／ext4 共用值，不能單靠 magic 判定 ext4；若實作採此檢查，仍須以有界的本程序 mountinfo 對照固定路徑及 device，不輸出原始掛載內容。
