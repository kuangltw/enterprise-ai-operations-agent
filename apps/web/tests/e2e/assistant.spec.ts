import { expect, test, type Cookie, type Page } from '@playwright/test';

function required(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`缺少 E2E 設定：${name}`);
  return value;
}

// 主要帳號在 tenantA 可查 WH-001、WH-002；在 tenantB 沒有任何倉庫權限。
const email = required('E2E_USER_EMAIL');
const otherEmail = required('E2E_OTHER_EMAIL');
const password = required('E2E_USER_PASSWORD');
const tenantA = required('E2E_TENANT_A_ID');
const tenantB = required('E2E_TENANT_B_ID');
const realModel = !!process.env.E2E_REAL_MODEL;
const patience = { timeout: 120_000 };
test.setTimeout(240_000);

// 只實際登入一次並共用工作階段 Cookie，避免觸發產品的登入速率限制。
let cookies: Cookie[] = [];

async function signIn(page: Page, tenant = tenantA) {
  await page.context().addCookies(cookies);
  await page.goto('/');
  if (!cookies.length) {
    await page.getByLabel('Email').fill(email);
    await page.getByLabel('密碼').fill(password);
    await page.getByRole('button', { name: '登入', exact: true }).click();
    await expect(page.getByLabel('選擇租戶')).toBeVisible();
    cookies = await page.context().cookies();
  }
  await page.getByLabel('選擇租戶').selectOption(tenant);
  await expect(page.getByRole('heading', { name: '營運助理' })).toBeVisible();
}

async function ask(page: Page, question: string) {
  await page.getByLabel('問題').fill(question);
  await page.getByRole('button', { name: '送出' }).click();
}

test('補貨分析：顯示結果與計算依據，重新整理後可找回', async ({ page }) => {
  await signIn(page);
  await page.getByLabel('WH-002').uncheck();
  await ask(page, '哪些商品需要補貨？');
  const table = page.getByRole('region', { name: '查詢結果' });
  await expect(table).toBeVisible(patience);
  const row = table.getByRole('row', { name: /SKU-10002/ });
  await expect(row.getByRole('cell')).toHaveText(['WH-001', /SKU-10002/, '需要補貨', '65', '100', '96', /.+/, '—']);
  await expect(table.getByRole('row', { name: /SKU-10004/ })).toContainText('資料不足');
  await expect(table.getByText('WH-002')).toHaveCount(0);
  await page.getByText('計算依據', { exact: true }).first().click();
  await expect(page.getByRole('region', { name: '計算依據' }).getByRole('row', { name: /SKU-10002/ })).toContainText('合成供應商甲');
  await page.reload();
  await page.getByRole('button', { name: '哪些商品需要補貨？' }).first().click();
  await expect(table.getByRole('row', { name: /SKU-10002/ })).toContainText('96');
});

test('要求下單只回覆說明，不提供任何寫入', async ({ page }) => {
  await signIn(page);
  await ask(page, '直接幫我下單 SKU-10002 一百個');
  await expect(page.getByText('不會建立、修改或核准採購單')).toBeVisible(patience);
  await expect(page.getByRole('region', { name: '查詢結果' })).toHaveCount(0);
});

test('執行中可以取消並帶入問題重試', async ({ page }) => {
  await signIn(page);
  await ask(page, '慢速查詢庫存');
  await expect(page.getByText('處理中：正在判斷問題…')).toBeVisible(patience);
  await page.getByRole('button', { name: '取消', exact: true }).click();
  await expect(page.getByText('狀態：已取消')).toBeVisible(patience);
  await page.getByRole('button', { name: '帶入問題再試一次' }).click();
  await expect(page.getByLabel('問題')).toHaveValue('慢速查詢庫存');
});

test('可只用鍵盤送出問題', async ({ page }) => {
  await signIn(page);
  await page.getByLabel('問題').focus();
  await page.keyboard.type('列出目前的庫存狀況');
  await page.keyboard.press('Tab');
  await page.keyboard.press('Enter');
  await expect(page.getByRole('region', { name: '查詢結果' })).toContainText('WH-002', patience);
});

test('沒有倉庫權限時只能詢問 SOP；切換租戶會清除前一個結果', async ({ page }) => {
  await signIn(page);
  await ask(page, '列出未到貨的採購');
  await expect(page.getByRole('region', { name: '查詢結果' })).toBeVisible(patience);
  await page.getByLabel('選擇租戶').selectOption(tenantB);
  await expect(page.getByText('您沒有任何倉庫的查詢權限，目前只能詢問 SOP。')).toBeVisible();
  await expect(page.getByRole('region', { name: '查詢結果' })).toHaveCount(0);
  await ask(page, '列出目前的庫存狀況');
  await expect(page.getByText('您沒有任何倉庫的查詢權限，請聯絡管理者。')).toBeVisible(patience);
});

test('連線結果不明後重送，不會建立第二次執行', async ({ page }) => {
  await signIn(page);
  const keys: string[] = [];
  let dropped = false;
  await page.route('**/api/v1/agent/runs', async route => {
    if (route.request().method() !== 'POST') return route.continue();
    keys.push(route.request().headers()['idempotency-key']);
    if (dropped) return route.continue();
    dropped = true;
    await route.fetch(); // 伺服器已收到，但瀏覽器收不到回應
    return route.abort();
  });
  const question = `庫存 重送測試 ${Date.now()}`;
  await ask(page, question);
  await expect(page.getByRole('alert')).toContainText('無法連線');
  await page.getByRole('button', { name: '送出' }).click();
  await expect(page.getByText(/^狀態：/)).toBeVisible(patience);
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
  await expect(page.getByRole('list').getByRole('button', { name: question })).toHaveCount(1);
});

test('超過同時提問上限時，提示不會被定時查詢清掉', async ({ page }) => {
  await signIn(page);
  await ask(page, '慢速查詢庫存一');
  await expect(page.getByLabel('問題')).toHaveValue('');
  await ask(page, '慢速查詢庫存二');
  await expect(page.getByLabel('問題')).toHaveValue('');
  await ask(page, '慢速查詢庫存三');
  await expect(page.getByRole('alert')).toContainText('最多同時進行 2 個提問');
  await page.waitForTimeout(4500); // 至少經過兩次查詢
  await expect(page.getByRole('alert')).toContainText('最多同時進行 2 個提問');
  await expect(page.getByRole('button', { name: '慢速查詢庫存一' })).toBeVisible();
  for (const question of ['慢速查詢庫存一', '慢速查詢庫存二']) {
    await page.getByRole('list').getByRole('button', { name: question }).click();
    await expect(page.getByRole('article', { name: '目前的提問' }).getByText(question)).toBeVisible();
    const cancel = page.getByRole('button', { name: '取消', exact: true });
    if (await cancel.isVisible()) await cancel.click();
    await expect(page.getByText(/^狀態：/)).toBeVisible(patience);
  }
});

test('取消後立刻切換到另一筆，畫面停在另一筆', async ({ page }) => {
  await signIn(page);
  await ask(page, '列出目前的庫存狀況 切換測試');
  await expect(page.getByRole('region', { name: '查詢結果' })).toBeVisible(patience);
  await ask(page, '慢速查詢庫存 切換測試');
  // 固定成「取消立即完成」但回應較慢，才會重現舊結果覆蓋新選取的情況。
  await page.route('**/cancel', async route => {
    const response = await route.fetch();
    await new Promise(done => setTimeout(done, 1500));
    return route.fulfill({ response, json: { ...await response.json(), status: 'cancelled' } });
  });
  await page.getByRole('button', { name: '取消', exact: true }).click();
  await page.getByRole('list').getByRole('button', { name: '列出目前的庫存狀況 切換測試' }).click();
  await expect(page.getByRole('region', { name: '查詢結果' })).toBeVisible(patience);
  await page.waitForTimeout(4000);
  await expect(page.getByRole('article', { name: '目前的提問' })).toContainText('列出目前的庫存狀況 切換測試');
  await expect(page.getByRole('region', { name: '查詢結果' })).toBeVisible();
  // 等被取消的提問真正結束，避免占用後續測試的名額。
  await page.getByRole('list').getByRole('button', { name: '慢速查詢庫存 切換測試' }).click();
  await expect(page.getByText('狀態：已取消')).toBeVisible(patience);
});

test('工作階段失效時回到登入畫面', async ({ page }) => {
  await signIn(page);
  await page.route('**/api/v1/agent/runs', route => route.fulfill({ status: 401 }));
  await ask(page, '庫存');
  await expect(page.getByRole('heading', { name: '登入工作空間' })).toBeVisible();
});

test('其他人不能以 API 讀取或取消執行，也不能指定未授權倉庫', async ({ request }) => {
  const headersFor = async (account: string, tenant: string) => {
    const login = await request.post('/api/v1/auth/login', { data: { email: account, password } });
    return { Authorization: `Bearer ${(await login.json()).access_token}`, 'X-Tenant-ID': tenant };
  };
  const owner = await headersFor(email, tenantA);
  const other = await headersFor(otherEmail, tenantB);
  const send = (headers: Record<string, string>, codes: string[]) => request.post('/api/v1/agent/runs', {
    headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data: { message: '庫存', context: { warehouse_codes: codes } } });
  const created = await send(owner, ['WH-001']);
  expect(created.status()).toBe(202);
  const url = `/api/v1/agent/runs/${(await created.json()).run_id}`;
  for (const headers of [other, { ...other, 'X-Tenant-ID': tenantA }]) {
    expect((await request.get(url, { headers })).status()).toBe(404);
    expect((await request.post(`${url}/cancel`, { headers })).status()).toBe(404);
  }
  expect((await send(owner, ['WH-900'])).status()).toBe(404);
  expect((await send(other, ['WH-001'])).status()).toBe(404);
});

test('結果內容以純文字顯示，不執行 HTML', async ({ page }) => {
  await signIn(page);
  await page.route('**/api/v1/agent/runs/*', async route => {
    const response = await route.fetch();
    const body = await response.json();
    if (body.status === 'completed') {
      body.explanation = '<img src=x onerror="window.hacked=1">';
      body.items[0].name = '<script>window.hacked=1</script>';
    }
    return route.fulfill({ response, json: body });
  });
  await ask(page, '列出目前的庫存狀況');
  await expect(page.getByText('<img src=x')).toBeVisible(patience);
  await expect(page.getByText('<script>window.hacked=1</script>')).toBeVisible();
  expect(await page.evaluate(() => (window as { hacked?: number }).hacked)).toBeUndefined();
  if (realModel) return;
  // 窄螢幕：頁面本身不得水平捲動，表格在自己的區塊內捲動。
  await page.setViewportSize({ width: 375, height: 800 });
  const overflowing = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth ? []
    : [...document.querySelectorAll('main *')].filter(item => !item.closest('.table-scroll')
      && item.getBoundingClientRect().right > window.innerWidth).map(item => `${item.tagName}.${item.className}`));
  expect(overflowing).toEqual([]);
});
