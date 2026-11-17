import { test, expect } from '@playwright/test';

// 功能：真实live后端只读验证2024范围与上市起点；输入：已有本地服务；输出：界面与API契约断言。
test.describe('真实历史覆盖只读验收', () => {
  test.skip(process.env.ETF_HISTORY_LIVE_UI !== '1', '需显式开启；不在普通组件测试中访问运行库');
  test('历史日期为2024，实际上市与最早日期来自真实进度API', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto('/#/history');
    await expect(page.getByLabel('开始日期')).toHaveValue('2024-01-01');
    const response = await page.request.get('/api/shares/history/status');
    expect(response.status()).toBe(200);
    const payload = await response.json();
    const item = payload.items.find((record: { code: string }) => record.code === '159338');
    expect(item.listed_on).toBe('2024-10-15');
    expect(item.target_start).toBe('2024-10-15');
    await expect(page.getByRole('navigation', { name: '历史明细分页' })).toBeVisible();
    const detail = page.getByRole('region', { name: '份额历史明细' });
    expect(await detail.getByRole('row').count()).toBeLessThanOrEqual(51);
    expect(errors).toEqual([]);
    await page.screenshot({ path: 'artifacts/history-2024-live.png', fullPage: true });
  });
});
