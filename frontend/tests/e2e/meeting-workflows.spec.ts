import { test, expect, type Page } from '@playwright/test';

const API_BASE = process.env.VITE_API_BASE || 'http://127.0.0.1:7471';

async function meetingWithFrameCitation(page: Page): Promise<string> {
  const hasFrame = (item: {
    kind?: string;
    citations?: { ids?: string[]; sources?: { kind?: string }[] };
  }) => (item.citations?.sources || []).some((source) => source.kind === 'frame')
    || (item.citations?.ids || []).some((id) => String(id).startsWith('f_'));

  const response = await page.request.get(`${API_BASE}/api/meetings`);
  expect(response.ok()).toBeTruthy();
  const body = await response.json();
  let fallback = '';
  for (const meeting of body.meetings as { id: string }[]) {
    const notesResponse = await page.request.get(
      `${API_BASE}/api/meetings/${meeting.id}/notes`,
    );
    if (!notesResponse.ok()) continue;
    const notes = await notesResponse.json();
    const items = (notes.items || []) as {
      kind?: string;
      citations?: { ids?: string[]; sources?: { kind?: string }[] };
    }[];
    // A frame cited by a summary, decision, action item or topic is always
    // rendered in the Brief. Screen insights can sit in a collapsed group, so
    // they are only a fallback.
    const visible = items.some((item) => item.kind !== 'screen_insight' && hasFrame(item));
    if (visible) return meeting.id;
    if (!fallback && items.some(hasFrame)) fallback = meeting.id;
  }
  return fallback;
}

async function openFirstMeeting(page: Page): Promise<string> {
  await page.goto('/');
  await expect(page.getByTestId('join-input')).toBeVisible();
  const card = page.locator('[data-testid="meeting-card"][data-shared="false"]').first();
  await expect(card).toBeVisible({ timeout: 30_000 });
  const meetingId = await card.getAttribute('data-meeting-id');
  await card.click();
  await expect(page.getByTestId('meeting-detail')).toBeVisible();
  await expect(page.getByTestId('meeting-header')).toBeVisible({ timeout: 30_000 });
  return meetingId || '';
}

test.describe('Meeting Intelligence workflows', () => {
  // These tests exercise the app after setup. Mark the database as onboarded
  // so the first-run wizard does not cover the seeded meeting views. The
  // onboarding flow has its own spec file.
  test.beforeEach(async ({ page }) => {
    await page.request.post(`${API_BASE}/api/settings`, { data: { onboarded: 1 } });
  });

  test('home shows the Meet link box and opens a processed meeting in the Brief', async ({ page }) => {
    await page.goto('/');
    await expect(page.getByTestId('join-input')).toBeVisible();
    await expect(page.getByTestId('meeting-list')).toBeVisible();

    const card = page.locator('[data-testid="meeting-card"][data-shared="false"]').first();
    await expect(card).toBeVisible({ timeout: 30_000 });
    await card.click();

    await expect(page.getByTestId('meeting-header')).toBeVisible();
    await expect(page.getByTestId('meeting-status')).toContainText(/ready|processing|recording|left/i);
    await expect(page.getByTestId('provider-indicator')).toBeVisible();
    await expect(page.getByTestId('brief-view')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId('notes-summary')).toBeVisible();
    await expect(page.getByTestId('notes-actions')).toBeVisible();
    await expect(page.getByTestId('share-button')).toBeEnabled();
  });

  test('join box validates Google Meet links', async ({ page }) => {
    await page.goto('/');
    await page.getByTestId('join-input').fill('https://zoom.us/j/123');
    await page.getByTestId('join-input').blur();
    await expect(
      page.getByTestId('join-error').filter({ hasText: 'Use a meet.google.com link' }),
    ).toBeVisible();
    await expect(page.getByTestId('join-button')).toBeDisabled();
  });

  test('citation markers show a preview on keyboard focus', async ({ page }) => {
    await openFirstMeeting(page);
    const marker = page.locator('[data-testid="citation-marker"]').first();
    await expect(marker).toBeVisible({ timeout: 30_000 });
    await marker.focus();
    await expect(page.getByTestId('citation-preview')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByTestId('citation-preview')).not.toBeVisible();
  });

  test('a citation opens split view, highlights the line, and survives reload', async ({ page }) => {
    await openFirstMeeting(page);
    const marker = page.locator('[data-testid="citation-marker"][data-kind="segment"]').first();
    await expect(marker).toBeVisible({ timeout: 30_000 });
    const segmentId = await marker.getAttribute('data-id');
    await marker.click();

    await expect(page.getByTestId('split-view')).toBeVisible();
    await expect(page.getByTestId('split-transcript')).toBeVisible();
    const line = page.locator(`[data-segment-id="${segmentId}"]`).first();
    await expect(line).toBeVisible();
    await expect(line).toHaveAttribute('data-highlight', 'true');
    await expect(page.getByTestId('back-to-brief')).toBeVisible();

    expect(page.url()).toContain('view=split');
    expect(page.url()).toContain(`cite=${segmentId}`);
    await page.reload();
    await expect(page.getByTestId('split-view')).toBeVisible({ timeout: 30_000 });
    const reloaded = page.locator(`[data-segment-id="${segmentId}"]`).first();
    await expect(reloaded).toHaveAttribute('data-highlight', 'true');

    await page.getByTestId('back-to-brief').click();
    await expect(page.getByTestId('brief-view')).toBeVisible();
    expect(page.url()).not.toContain('view=split');
  });

  test('a frame citation shows the frame inline in the split transcript', async ({ page }) => {
    const meetingId = await meetingWithFrameCitation(page);
    expect(meetingId).not.toBe('');
    await page.goto(`/?meeting=${meetingId}`);
    await expect(page.getByTestId('meeting-detail')).toBeVisible();
    await expect(page.getByTestId('meeting-header')).toBeVisible({ timeout: 30_000 });
    const marker = page.locator('[data-testid="citation-marker"][data-kind="frame"]').first();
    await expect(marker).toBeVisible({ timeout: 30_000 });
    const frameId = await marker.getAttribute('data-id');
    await marker.click();

    await expect(page.getByTestId('split-view')).toBeVisible();
    const inline = page.locator(`[data-testid="inline-frame"][data-frame-id="${frameId}"]`).first();
    await expect(inline).toBeVisible();
    await expect(inline).toHaveAttribute('data-highlight', 'true');
    await inline.locator('button').first().click();
    await expect(page.getByTestId('frame-lightbox')).toBeVisible();
    await page.getByTestId('frame-close').click();
    await expect(page.getByTestId('frame-lightbox')).not.toBeVisible();
  });

  test('transcript toggles transliteration, plays a line, and serves HTTP ranges', async ({ page }) => {
    const meetingId = await openFirstMeeting(page);
    await page.getByTestId('tab-transcript').click();
    const row = page.getByTestId('segment-row').first();
    await expect(row).toBeVisible({ timeout: 30_000 });

    await page.getByTestId('script-roman').click();
    await expect(page.getByTestId('script-roman')).toHaveClass(/accent-purple/);

    const segmentId = await row.getAttribute('data-segment-id');
    const audioRequest = page.waitForRequest(
      (request) => request.url().includes('/audio') && request.method() === 'GET',
      { timeout: 15_000 },
    );
    await row.getByRole('button').first().click();
    await audioRequest;
    await expect(row.getByText('Playing')).toBeVisible({ timeout: 10_000 });

    const ranged = await page.request.get(
      `${API_BASE}/api/meetings/${meetingId}/segments/${segmentId}/audio`,
      { headers: { Range: 'bytes=0-99' } },
    );
    expect(ranged.status()).toBe(206);
    expect(ranged.headers()['content-range']).toMatch(/^bytes 0-99\/\d+$/);
    expect(ranged.headers()['accept-ranges']).toBe('bytes');
  });

  test('frames gallery opens the lightbox', async ({ page }) => {
    await openFirstMeeting(page);
    await page.getByTestId('tab-frames').click();
    const card = page.getByTestId('frame-card').first();
    await expect(card).toBeVisible({ timeout: 30_000 });
    await card.getByRole('img').click();
    await expect(page.getByTestId('frame-lightbox')).toBeVisible();
    await page.getByTestId('frame-close').click();
    await expect(page.getByTestId('frame-lightbox')).not.toBeVisible();
  });

  test('search matches Latin and Devanagari across meetings and jumps to a line', async ({ page }) => {
    await openFirstMeeting(page);
    await page.getByTestId('tab-search').click();

    await page.getByTestId('search-scope-all').click();
    await page.getByTestId('search-input').fill('the');
    await page.getByTestId('search-submit').click();
    const result = page.getByTestId('search-result').first();
    await expect(result).toBeVisible({ timeout: 15_000 });
    await result.click();
    await expect(page.getByTestId('transcript-pane')).toBeVisible();
    await expect(page.locator('[data-testid="segment-row"]').first()).toBeVisible();

    await page.getByTestId('tab-search').click();
    await page.getByTestId('search-input').fill('है');
    await page.getByTestId('search-submit').click();
    await expect(page.getByTestId('search-result').first()).toBeVisible({ timeout: 15_000 });
  });

  test('action item checkbox state persists through the notes API', async ({ page }) => {
    await openFirstMeeting(page);
    const box = page.getByTestId('action-checkbox').first();
    await expect(box).toBeVisible({ timeout: 30_000 });
    // The database may carry state from an earlier run; start from off.
    if ((await box.getAttribute('aria-checked')) === 'true') {
      await box.click();
      await expect(box).toHaveAttribute('aria-checked', 'false');
    }
    await box.click();
    await expect(box).toHaveAttribute('aria-checked', 'true');

    await page.reload();
    await expect(page.getByTestId('brief-view')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId('action-checkbox').first()).toHaveAttribute('aria-checked', 'true');
  });

  test('timeline is collapsed by default, expands, and focuses notes', async ({ page }) => {
    await openFirstMeeting(page);
    const strip = page.getByTestId('timeline-strip');
    await expect(strip).toHaveAttribute('data-expanded', 'false');
    await page.getByTestId('timeline-toggle').click();
    await expect(page.getByTestId('timeline-expanded')).toBeVisible();
    await expect(page.getByTestId('timeline-lane').first()).toBeVisible();
    await expect(page.getByTestId('timeline-frame').first()).toBeVisible();

    await page.getByTestId('timeline-frame').first().click();
    await expect(page.getByTestId('split-view')).toBeVisible();
    await expect(page.getByTestId('split-transcript')).toBeVisible();

    await page.reload();
    await expect(page.getByTestId('timeline-strip')).toHaveAttribute('data-expanded', 'true');
  });

  test('clicking the timeline plays audio from that point', async ({ page }) => {
    await openFirstMeeting(page);
    await page.getByTestId('timeline-toggle').click();
    const lane = page.getByTestId('timeline-lane').first().getByRole('button');
    await expect(lane).toBeVisible();
    const audioRequest = page.waitForRequest(
      (request) => request.url().includes('/audio') && request.method() === 'GET',
      { timeout: 15_000 },
    );
    await lane.click();
    await audioRequest;
    await expect(page.getByTestId('timeline-playhead')).toBeVisible();
  });

  test('settings modal exposes the bot name, storage, detail presets and the privacy notice', async ({ page }) => {
    await page.goto('/');
    await page.getByTestId('open-settings').click();
    await expect(page.getByTestId('settings-modal')).toBeVisible();

    await expect(page.getByRole('heading', { name: 'You and the bot' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Vocabulary' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Models and keys' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Storage' })).toBeVisible();
    await expect(page.getByText(/Credentials are read from environment variables/i)).toHaveCount(0);
    await expect(page.getByText(/Pipeline 0\.7/)).toHaveCount(0);

    await expect(page.getByTestId('settings-user-name')).toBeVisible();
    await expect(page.getByTestId('settings-vocabulary')).toBeVisible();
    await expect(page.getByTestId('settings-storage')).toBeVisible();
    const agentName = page.getByTestId('settings-agent-name');
    await expect(agentName).toBeVisible();
    const name = (await agentName.inputValue()).trim();
    expect(name.length).toBeGreaterThan(0);
    expect(name.length).toBeLessThanOrEqual(40);

    const settings = await (await page.request.get(`${API_BASE}/api/settings`)).json();
    const card = page.getByTestId('settings-models');
    await expect(card).toBeVisible();
    await expect(page.getByTestId('settings-model-transcription'))
      .toContainText(settings.models.transcription.display);
    await expect(page.getByTestId('settings-model-vision'))
      .toContainText(settings.models.vision.display);
    await expect(page.getByTestId('settings-model-notes'))
      .toContainText(settings.models.notes.display);
    await expect(page.getByTestId('settings-model-transcription')).toContainText('on this Mac');
    await expect(card).not.toContainText('unset');
    await expect(page.getByText(/Only localhost can reach this app/i)).toBeVisible();
    await expect(page.getByText(/Audio never leaves this Mac/i)).toBeVisible();

    await page.getByTestId('settings-detail-detailed').click();
    await expect(page.getByTestId('settings-detail-detailed')).toHaveAttribute('aria-pressed', 'true');
    await page.getByTestId('settings-detail-normal').click();
    await expect(page.getByTestId('settings-detail-normal')).toHaveAttribute('aria-pressed', 'true');

    const retention = page.getByTestId('settings-retention');
    await expect(retention).toBeVisible();
    await retention.selectOption('14');
    await expect(retention).toHaveValue('14');

    await expect(page.getByTestId('settings-health')).toContainText(/Running · v0\.7/);

    await page.getByTestId('settings-save').click();
    await expect(page.getByRole('button', { name: 'Cancel' })).toBeVisible();
    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(page.getByTestId('joinbar')).toContainText(`Ask ${name} to join`);
  });

  test('settings footer explains when the app cannot be reached', async ({ page }) => {
    await page.route(`${API_BASE}/health`, (route) => route.abort());
    await page.goto('/');
    await page.getByTestId('open-settings').click();
    await expect(page.getByTestId('settings-modal')).toBeVisible();
    await expect(page.getByTestId('settings-health'))
      .toContainText("Can't reach the app. Is ./run.sh running?");
  });

  test('the sidebar shows the product name, not the agent name', async ({ page }) => {
    await page.goto('/');
    await expect(page.locator('aside h1')).toHaveText('Meeting Intelligence');
  });

  test('shares a meeting as a .mtg file, imports it read-only, and plays a line', async ({ page }) => {
    const meetingId = await openFirstMeeting(page);
    const shareButton = page.getByTestId('share-button');
    await expect(shareButton).toBeEnabled({ timeout: 30_000 });
    await shareButton.click();
    await expect(page.getByTestId('share-modal')).toBeVisible();

    const userField = page.getByTestId('share-user-name');
    if (!(await userField.inputValue()).trim()) {
      await userField.fill('Playwright Tester');
    }
    const password = 'shared-secret-42';
    await page.getByTestId('share-password').fill(password);
    await page.getByTestId('share-confirm').fill(password);

    const downloadPromise = page.waitForEvent('download', { timeout: 120_000 });
    await page.getByTestId('share-export').click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toMatch(/\.mtg$/);
    const downloadPath = await download.path();
    expect(downloadPath).toBeTruthy();
    await expect(page.getByTestId('share-modal')).not.toBeVisible({ timeout: 30_000 });

    await page.getByTestId('import-toggle').click();
    await page.getByTestId('mtg-file-input').setInputFiles(downloadPath!);
    await page.getByTestId('mtg-password').fill(password);
    const importPromise = page.waitForResponse(
      (response) => response.url().includes('/api/import/mtg') && response.request().method() === 'POST',
      { timeout: 120_000 },
    );
    await page.getByTestId('mtg-import-button').click();
    const importedResponse = await importPromise;
    expect(importedResponse.status()).toBe(201);
    const imported = await importedResponse.json();

    await expect(page.getByTestId('shared-badge')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId('shared-badge')).toContainText(/Shared by/);
    await expect(page.getByTestId('share-button')).toHaveCount(0);
    await expect(page.getByTestId('reprocess-button')).toHaveCount(0);

    await page.getByTestId('tab-transcript').click();
    const row = page.getByTestId('segment-row').first();
    await expect(row).toBeVisible({ timeout: 30_000 });
    const audioRequest = page.waitForRequest(
      (request) => request.url().includes('/audio') && request.method() === 'GET',
      { timeout: 30_000 },
    );
    await row.getByRole('button').first().click();
    await audioRequest;
    await expect(row.getByText('Playing')).toBeVisible({ timeout: 20_000 });

    await page.request.delete(`${API_BASE}/api/meetings/${imported.meeting_id}`);
    expect(meetingId).toBeTruthy();
  });

  test('a failed bot join shows its reason instead of looking like a call', async ({ page }) => {
    const response = await page.request.get(`${API_BASE}/api/meetings`);
    const meetings: { id: string; status: string; error?: string | null }[] =
      (await response.json()).meetings;
    const failed = meetings.find((meeting) => meeting.status === 'failed' && meeting.error);
    test.skip(!failed, 'seed database has no failed meeting');

    await page.goto(`/?meeting=${failed!.id}`);
    await expect(page.getByTestId('meeting-header')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId('meeting-status')).toContainText(
      /Blocked by Google|Join denied|Lobby timed out|Meeting not started|Bot crashed|Bot stopped|Meet UI changed|Failed/i,
    );
    await expect(page.getByTestId('meeting-error')).toBeVisible();
    await expect(page.getByTestId('meeting-error')).toContainText(
      /blocked|denied|lobby|not started|crashed|stopped|changed|failed/i,
    );
    // A failure with no usable recording must not offer processing.
    await expect(page.getByTestId('process-recording')).toHaveCount(0);
  });
});
