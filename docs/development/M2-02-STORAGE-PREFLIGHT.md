# M2-02 控制端儲存環境唯讀查核

日期：2026-11-23。接續 `dc5f6e3` checkpoint 純資料切片；本紀錄不是 store 實作或耐久性驗收。

## 範圍與執行

本項只觀察現有環境，不修改安全架構、權限、檔案或復原邏輯，風險加分 0；為後續高風險復原設計，仍取得 Architect 與 Security Reviewer 的限定前置建議。主代理依建議一次執行 WSL Ubuntu 的隔離 Python 3.12.3，由 stdin 提供程式：

```text
/usr/bin/timeout 30 /usr/bin/python3 -I -B -
```

只查四個固定路徑的 lstat／realpath，以及 `findmnt --kernel --json --target <path> --output TARGET,FSTYPE,OPTIONS`（各 5 秒上限）；沒有列目錄或讀取企業資料。findmnt 原始輸出留在記憶體，只輸出檔案系統、覆蓋路徑布林、DrvFS 識別與白名單掛載旗標，不印 SOURCE 或完整 OPTIONS。整次 exit 0，工具回報 0.260 秒。

沒有建立目錄、開鎖、寫檔、rename、chmod、fsync、Docker 或 daemon 操作。未新增執行工具或依賴套件，因此不新增單元測試，也未重跑未受影響的 88 項 cleanup 套件。

## 實際結果

有效及真實 UID 均 1000；POSIX、fcntl.flock、O_NOFOLLOW／O_DIRECTORY／O_CLOEXEC API 可用。這只確認 API 存在，尚未測功能或排他效果。

| 固定路徑 | filesystem | UID:GID | mode | 本輪判讀 |
|---|---|---|---|---|
| `/mnt/c/Users/kuang/Documents/enterprise-ai-operations-agent` | 9p，DrvFS 識別存在 | 1000:1000 | 0777 | metadata 掛載旗標未出現；不作本切片 POSIX store 證據 |
| `/tmp` | ext4 | 0:0 | 1777 | sticky bit 存在；只作未來私有臨時能力實驗候選 |
| `/home/kuang` | ext4 | 1000:1000 | 0750 | owner 與執行者相同；只作未來私有子目錄候選 |
| `/` | ext4 | 0:0 | 0755 | 僅提供檔案系統背景，不作寫入目標 |

四處都是 directory、非 symlink，realpath 等於固定輸入；掛載均 rw，ro／nosuid／nodev／noexec 白名單旗標未出現。其他掛載選項存在但未輸出值。祖先路徑身分、ACL 與實際存取權限未完整核對，因此不能把候選目錄寫成已核准 store。

monotonic=true、adjustable=false、resolution=1e-9 秒；連續兩次取值有限且不倒退，不輸出絕對時間。boot ID 與 time namespace 兩次觀察摘要各自相同：

- boot SHA-256 前 16 碼：`d9cba18d6a8cc989`。
- time namespace SHA-256 前 16 碼：`a2fa13ff5c46055e`。

原始 boot ID 與 namespace 識別未輸出；讀取分別限制 128 bytes。摘要僅供本次觀察對帳，不能作為授權、跨重啟時鐘身分或防重播證據。

## 結論與下一個退出條件

本輪分類完成：專案 DrvFS 不提供所需權限證據；原生 ext4 候選存在，但仍未驗實際可寫、鎖、原子替換、檔案／目錄 fsync、單寫入者存續、防回滾、跨重啟或斷電耐久性。checkpoint 恢復觀察的所有操作授權仍為 False，Parser／Worker 入口仍封閉。

Architect 與 Security Reviewer 已分別完成本文件限定複驗，均 PASS、無必要修正；兩者未重跑環境查核。只核對實際觀察的分類、輸出範圍與未驗界線，沒有放行 store。

下一項應先審查有界的私有臨時目錄能力實驗：核對固定父路徑與 ACL 前提，以目前非 root UID 建立獨占 0700 目錄，固定 dirfd／檔案身分，驗證兩程序鎖衝突及 write → file fsync → atomic rename → directory fsync；每一步失敗皆保留固定 unknown，清理只能針對本次自有精確產物。即使系統呼叫成功，也只構成功能能力證據，不能宣稱斷電耐久或 durable intent 已實作。

## 來源

- [Microsoft WSL 檔案權限](https://learn.microsoft.com/en-us/windows/wsl/file-permissions)：Windows 檔案權限可能由 Windows 權限轉換，或由 WSL metadata 取得，不能只看 mode 就假定語意等同原生 Linux。
- [Linux fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html)：同步檔案不必然同步目錄項目，目錄需要另行同步。
- [Linux time_namespaces(7)](https://man7.org/linux/man-pages/man7/time_namespaces.7.html)：monotonic／boottime 具有 namespace 相關偏移；本次摘要一致不能取代跨重啟設計。
