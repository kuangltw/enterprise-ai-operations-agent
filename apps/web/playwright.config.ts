import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './tests/e2e',
  timeout: 30_000,
  // 單一 worker 序列執行，避免共用測試帳號的工作階段與資料庫狀態互相干擾。
  workers: 1,
  reporter: 'list',
  use: {
    // 目標網址由隔離 E2E 執行器透過環境變數注入。
    baseURL: process.env.E2E_BASE_URL,
    browserName: 'chromium',
    headless: true,
    // 關閉測試錄製產物，避免在磁碟留下含測試憑證或狀態的紀錄。
    trace: 'off',
    screenshot: 'off',
    video: 'off',
  },
});
