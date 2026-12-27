import { test, expect } from '@playwright/test';

// playwright.config.ts starts the isolated backend on 7471 with a temp
// OLLIE_ENV_FILE and temp database, so completing setup never touches the real
// .env or the live database.
const API_BASE = process.env.VITE_API_BASE || 'http://127.0.0.1:7471';

test.describe('First-run onboarding', () => {
  test('completes setup, keeps Escape disabled, and does not show again', async ({ page }) => {
    await page.request.post(`${API_BASE}/api/settings`, { data: { onboarded: 0 } });
    await page.goto('/');

    const wizard = page.getByTestId('onboarding-wizard');
    await expect(wizard).toBeVisible();

    // Escape must not dismiss the first run.
    await page.keyboard.press('Escape');
    await expect(wizard).toBeVisible();

    // Welcome.
    await page.getByTestId('onboarding-next').click();

    // You.
    await page.getByTestId('onboarding-user-name').fill('Onboarding Tester');
    await page.getByTestId('onboarding-agent-name').fill('Test Notetaker');
    await page.getByTestId('onboarding-next').click();

    // Storage folder and its free space.
    await expect(page.getByTestId('onboarding-storage')).toBeVisible();
    await page.getByTestId('onboarding-next').click();

    // Providers. Use local models so the test needs no key and makes no call.
    await expect(page.getByTestId('onboarding-minimax')).toBeVisible();
    await expect(page.getByTestId('onboarding-deepseek')).toBeVisible();
    await expect(page.getByText(/reads the shared screen/i).first()).toBeVisible();
    await expect(page.getByText(/never leaves this Mac/i)).toBeVisible();
    await page.getByTestId('onboarding-local-models').check();
    await page.getByTestId('onboarding-next').click();

    // System check.
    await expect(page.getByTestId('onboarding-checks')).toBeVisible();
    await expect(page.locator('[data-check-id="container_engine"]')).toBeVisible();
    if (await page.getByTestId('onboarding-blocked').isVisible().catch(() => false)) {
      test.skip(true, 'The container engine or bot image is not ready on this machine');
    }
    await page.getByTestId('onboarding-finish').click();

    // Done.
    await expect(page.getByText('You are ready.')).toBeVisible();
    await page.getByTestId('onboarding-done').click();
    await expect(wizard).not.toBeVisible();

    // It does not come back on a reload.
    await page.reload();
    await expect(page.getByTestId('join-input')).toBeVisible();
    await expect(page.getByTestId('onboarding-wizard')).not.toBeVisible();
  });
});
