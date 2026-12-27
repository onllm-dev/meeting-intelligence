# Contributing

Thanks for your interest. Meeting Intelligence is maintained in spare time.
Pull requests are reviewed on a best-effort basis, and there is no promise of
support, a response time, or a merge.

## Dev setup

You need an Apple Silicon Mac, OrbStack or Docker, Python 3.12 and Node.js.

```sh
./setup.sh      # builds .venv, bot/.venv, frontend/node_modules and the bot image
./run.sh        # backend on 7461, frontend on 7462
```

You do not need API keys or the speech model to work on most of the code: the
default test suites use fakes and a small synthetic recording.

## Tests

Backend, from the repo root (no model is loaded):

```sh
.venv/bin/python -m pytest -q
```

Tests marked `realdata` read real recordings from `/Volumes/Data/meetings` and
skip when they are absent.

Bot, from `bot/`:

```sh
./.venv/bin/python -m pytest tests -q
```

Frontend build and type check, from `frontend/`:

```sh
npm run build
```

Frontend end-to-end tests, from `frontend/`:

```sh
npx playwright install chromium     # first time only
npx playwright test --workers=1
```

Playwright starts its own isolated stack: a backend on 127.0.0.1:7471 with a
temp database and temp `.env`, and Vite on 127.0.0.1:7472. It never touches a
running app on 7461 or 7462 or your real `.env`. Run it with one worker; the
specs share that one backend. The seed script
(`frontend/tests/e2e/seed_e2e.py`) imports recordings that already have
processed output from `/Volumes/Data/meetings`, so the suite needs at least one
such recording on your machine.

## Style

- Never use an em dash or an en dash, in code, comments, UI text, docs or
  commit messages. Use a plain hyphen, a comma, or a new sentence.
- The product is always called "Meeting Intelligence" in anything a user sees.
- Keep changes small and focused, and add or update tests for behavior you
  change.
- Never commit `.env`, recordings, databases, bot profiles or model weights.

## License

By contributing, you agree that your contributions are licensed under
AGPL-3.0-only, the license of this project.
