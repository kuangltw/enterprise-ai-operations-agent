"""以一次性 PostgreSQL 16 執行 M2-05 的 Migration 0024、W5-0025 的 Migration 0025 與候選函式整合測試。

設計理由：
- 只需要 PostgreSQL（候選查詢、角色閉包與 Migration 都在資料庫內），因此不啟動 Qdrant，
  也不需要 BGE-M3；與 ``run_vector_e2e_isolated.py`` 的差別僅在此。
- 先 ``alembic upgrade head`` 再跑 pytest：Migration 0024 的維護視窗 Preflight 要求沒有其他
  client backend，所以升級必須在任何測試連線建立之前完成。
- 任何步驟失敗即非零退出（``check=True``），不抑制 pytest 或 alembic 的輸出；容器、映像與網路
  一律在 ``finally`` 清理，且清理失敗不得掩蓋測試失敗。

用法：``python scripts/testing/run_m2_05_postgres_isolated.py [額外的 pytest 參數...]``
"""

import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def _docker(cli_env: dict[str, str], *args: str, capture: bool = False, timeout: int = 900) -> str:
    res = subprocess.run(
        ["docker", "--context", "default", *args],
        env=cli_env,
        check=True,
        text=True,
        capture_output=capture,
        timeout=timeout,
    )
    return res.stdout.strip() if capture else ""


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    suffix = secrets.token_hex(4)
    net = f"m205-pg-net-{suffix}"
    pg_name = f"m205-pg-{suffix}"
    api_img = f"m205-pg-api-{suffix}:latest"
    pg_pass = secrets.token_hex(16)
    extra_args = " ".join(shlex.quote(a) for a in sys.argv[1:])
    # 壓力測試專用設定（平常不設）：
    # - M2_05_RUN_TIMEOUT_SECONDS：測試容器的逾時。預設 900 秒不夠建立 50 萬筆以上的資料。
    # - M2_05_PG_FAST=1：關閉 fsync 等持久性設定以加快建資料。只影響寫入，不影響查詢計畫與讀取耗時；
    #   回填耗時屬於寫入量測，量回填時不要設定。資料庫是拋棄式的，損毀沒有影響。
    # - W5_BACKFILL_ROWS：在 0024 階段建立這麼多筆未登錄的 completed 工作，用來量 0025 回填耗時。
    run_timeout = int(os.getenv("M2_05_RUN_TIMEOUT_SECONDS", "900"))
    pg_fast_args = (
        ["-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off"]
        if os.getenv("M2_05_PG_FAST") == "1" else []
    )
    backfill_seed = "tests/test_m2_05_scan_bench_postgres.py" if os.getenv("W5_BACKFILL_ROWS") else ""
    # 量測測試只在 RUN_M2_05_BENCH=1 時執行。只設回填筆數會讓量測被略過、結束碼仍為 0，還印出一筆
    # 沒有回填資料的 W5_MIGRATION_0025_MS，容易被誤當成回填數字，所以直接拒絕。
    if backfill_seed and os.getenv("RUN_M2_05_BENCH") != "1":
        raise SystemExit("W5_BACKFILL_ROWS 需要同時設定 RUN_M2_05_BENCH=1")
    # 0025 以 LOCK TABLE … NOWAIT 取鎖，大量建資料後可能撞到 autovacuum 而失敗（整個 Migration 是單一交易，
    # 失敗即完整回復）。只有回填量測才重試，每次重試都印出 W5_MIGRATION_0025_RETRY 留下紀錄，計時只算
    # 成功的那一次；平常的功能測試不重試，取鎖失敗要照實失敗。
    upgrade_once = "w5_t0=$(date +%s%N) && alembic upgrade 0025_vector_candidate_queue"
    upgrade_0025 = (
        # 以 { …; } 包成單一複合指令，才能留在外層的 && 串接裡（前面任一步失敗仍會中止）。
        f"{{ w5_n=0; until {upgrade_once}; do w5_n=$((w5_n + 1)); "
        'if [ "$w5_n" -ge 10 ]; then exit 1; fi; echo W5_MIGRATION_0025_RETRY $w5_n; sleep 30; done; }'
        if backfill_seed else upgrade_once
    )

    cli_env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}

    with TemporaryDirectory(prefix="m205-pg-") as tmp:
        tmp_path = Path(tmp)
        api_dir = tmp_path / "api"
        shutil.copytree(
            root / "apps" / "api",
            api_dir,
            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"),
        )
        shutil.copyfile(root / "scripts" / "testing" / "key-registry-requirements.txt", tmp_path / "reqs.txt")
        (tmp_path / "Dockerfile").write_text(
            "FROM python:3.12-slim\n"
            "WORKDIR /app\n"
            "COPY reqs.txt /tmp/reqs.txt\n"
            "RUN python -m pip install --no-cache-dir -r /tmp/reqs.txt PyJWT==2.15.1\n"
            "COPY api /app\n",
            encoding="utf-8",
        )

        containers: list[str] = []
        network_created = False
        image_built = False
        try:
            _docker(cli_env, "network", "create", net)
            network_created = True
            # 密碼與連線字串只放在 docker CLI 的環境變數，argv 只帶變數名（-e NAME）：
            # 避免失敗時 CalledProcessError 或主機行程清單帶出密碼（審查 M2051-S01）。
            secret_env = {**cli_env, "POSTGRES_PASSWORD": pg_pass,
                          "DATABASE_URL": f"postgresql+psycopg://postgres:{pg_pass}@db:5432/registry_head"}
            _docker(
                secret_env,
                "run", "-d", "--name", pg_name, "--network", net, "--network-alias", "db",
                "-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_DB=registry_head",
                # Docker 預設 /dev/shm 只有 64 MB，百萬筆資料的平行 VACUUM／平行查詢會因共享記憶體不足失敗
                # （2026-12-26 實際發生：could not resize shared memory segment）。
                "--shm-size=1g",
                "postgres:16-alpine",
                *pg_fast_args,
            )
            containers.append(pg_name)
            _docker(cli_env, "build", "-t", api_img, str(tmp_path))
            image_built = True

            for _ in range(60):
                try:
                    _docker(cli_env, "exec", pg_name, "pg_isready", "-U", "postgres", "-d", "registry_head")
                    break
                except subprocess.CalledProcessError:
                    time.sleep(0.5)
            else:
                raise RuntimeError("PostgreSQL did not become ready")
            # 官方映像初始化期間會短暫重啟一次伺服器；再確認一次穩定可連線，避免 alembic 撞到重啟。
            time.sleep(2)
            _docker(cli_env, "exec", pg_name, "pg_isready", "-U", "postgres", "-d", "registry_head")

            # 各階段在同一個容器內執行（/tmp 的種子檔案才能跨階段共用）：
            # 1) 升到 0023 並以舊版函式建立「存量」來源（驗證 P1：含既有資料升級 0024）；
            # 2) 升到 0024 並建立「已登錄／未登錄」兩種存量（驗證 W5-0025：0025 回填只納入未登錄者）；
            # 3) 先單獨升到 0025（計時，輸出 W5_MIGRATION_0025_MS），再升到 head；
            # 4) 跑主測試。glob 讓之後新增的 tests/test_m2_05_*_postgres.py 自動納入。
            seed = "tests/test_m2_05_candidates_postgres.py"
            seed_0024 = "tests/test_m2_05_queue_postgres.py"
            # 0) 先在 Linux 容器跑 Registrar 單元測試：POSIX manifest 分支（O_NOFOLLOW）只能在 Linux 實測
            #    （審查 M2051-D1）；不帶 DATABASE_URL 以外的服務，結果須 0 skipped。
            unit = "tests/test_m2_05_registrar_unit.py"
            cmd = (
                f"python -m pytest -p no:cacheprovider -q -rs --tb=short {unit} && "
                "alembic upgrade 0023_m2_04_hybrid_and_search && "
                f"M2_05_PHASE=seed python -m pytest -p no:cacheprovider -q -rs --tb=short {seed} -k seed_at_0023 && "
                "alembic upgrade 0024_vector_initial_candidates && "
                f"M2_05_PHASE=seed0024 python -m pytest -p no:cacheprovider -q -rs --tb=short {seed_0024} "
                f"{backfill_seed} -k seed_at_0024 && "
                # 0025 單獨升級並計時（含 alembic 啟動時間）：回填耗時的量測依據。
                f"{upgrade_0025} && "
                "echo W5_MIGRATION_0025_MS $(( ($(date +%s%N) - w5_t0) / 1000000 )) && "
                "alembic upgrade head && "
                "M2_05_PHASE=main python -m pytest -p no:cacheprovider -q -rs --tb=short "
                f"$(ls tests/test_m2_05_*_postgres.py) -k 'not seed_at_0023 and not seed_at_0024' {extra_args}"
            )
            _docker(
                secret_env,
                "run", "--rm", "--network", net,
                "-e", "DATABASE_URL",
                "-e", "RUN_M2_05_POSTGRES_TESTS=1",
                # W5 效能量測（選用）：只在主機有設定時才傳入；未設定時 docker 不傳，壓測維持 skip。
                # 用法：RUN_M2_05_BENCH=1 python scripts/testing/run_m2_05_postgres_isolated.py -k w5_empty -s
                "-e", "RUN_M2_05_BENCH", "-e", "W5_BENCH_CHECKPOINTS", "-e", "W5_BENCH_SEED_BATCH",
                "-e", "W5_BACKFILL_ROWS", "-e", "W5_BACKFILL_DRAIN", "-e", "W5_REVOKED_ROWS",
                "-e", "W5_BENCH_REGISTER_CHUNK", "-e", "W5_BENCH_BACKLOG_PROBE", "-e", "W5_BENCH_STATS",
                api_img,
                "sh", "-c", cmd,
                timeout=run_timeout,
            )
        finally:
            for c in containers:
                subprocess.run(["docker", "--context", "default", "rm", "-f", c], env=cli_env, check=False, capture_output=True)
            if image_built:
                subprocess.run(["docker", "--context", "default", "rmi", "-f", api_img], env=cli_env, check=False, capture_output=True)
            if network_created:
                subprocess.run(["docker", "--context", "default", "network", "rm", net], env=cli_env, check=False, capture_output=True)


if __name__ == "__main__":
    main()
