import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { defineConfig, devices } from '@playwright/test';

// The suite always runs on its own stack: backend 7471 against a temp database
// and temp .env, Vite 7472 pointed at it. The live app on 7461/7462 is never
// contacted, so the onboarding spec cannot rewrite the real .env.
const BACKEND_URL = 'http://127.0.0.1:7471';
const FRONTEND_URL = 'http://127.0.0.1:7472';
const E2E_DIR = mkdtempSync(join(tmpdir(), 'mi-e2e-'));

// Specs read the API base from the test runner's environment.
process.env.VITE_API_BASE = BACKEND_URL;

export default defineConfig({
  testDir: './tests/e2e',
  timeout: 180_000,
  expect: { timeout: 45_000 },
  fullyParallel: false,
  retries: 0,
  workers: 1,
  reporter: 'list',
  use: {
    baseURL: FRONTEND_URL,
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
    launchOptions: {
      args: ['--use-mock-keychain', '--password-store=basic'],
    },
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
  webServer: [
    {
      // Seeds the temp database from existing recordings, then serves it.
      command: 'bash tests/e2e/start_e2e_backend.sh',
      url: `${BACKEND_URL}/health`,
      env: {
        MI_E2E_DIR: E2E_DIR,
        MI_E2E_BACKEND_PORT: '7471',
      },
      reuseExistingServer: false,
      timeout: 180_000,
      stdout: 'pipe',
      stderr: 'pipe',
    },
    {
      command: 'npm run dev -- --host 127.0.0.1 --port 7472 --strictPort',
      url: FRONTEND_URL,
      env: { VITE_API_BASE: BACKEND_URL },
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});
