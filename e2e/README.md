# Browser checks

Use Node 26 and uv. Run these commands at the repository root in a shell without
an API key. Setup downloads dependencies, Chromium and any fonts needed by Next.
The browser test itself runs offline.

```sh
uv sync --directory python-backend --locked
npm ci --prefix ui --ignore-scripts
npm ci --prefix e2e --ignore-scripts
npm run --prefix ui check:e2e
e2e/node_modules/.bin/playwright install --only-shell chromium
DEMO_BACKEND_PORT=8104 npm run --prefix ui build
npm test --prefix e2e
```

The browser tests share the UI's Biome and TypeScript tools. Run
`npm run --prefix ui format -- ../e2e` to format both projects.

Playwright starts the production UI on 127.0.0.1:3104 and FastAPI on
127.0.0.1:8104. Keep both ports free. Next saves the proxy destination at build
time. Rebuild without the port override before starting the UI normally.

The offline tests substitute the hosted ChatKit widget and script the model
responses with the Agents SDK. They compare the streamed and completed flight
reply, check handoffs, tools and guardrails, and select a seat on the original
thread. They also exercise startup failures, retry, thread changes and rollback
after Stop. To stress independent conversations within the demo rate limit,
run `npm test --prefix e2e -- --repeat-each=5 --workers=3`.

## Live smoke

These two tests use the hosted widget and spend OpenAI API tokens. Use a
dedicated test project with a limited budget. For GitHub Actions, configure
the `live-browser` environment to allow only `main`, require a reviewer and put
`OPENAI_API_KEY` in that environment only. Run **Live ChatKit smoke** on
`main` and check the token spending box. The job fails if the key is missing.

To run locally, use the same UI build. In a separate terminal with
`OPENAI_API_KEY` set, start the backend from the root.

```sh
DEMO_UI_PORT=3104 OPENAI_AGENTS_DISABLE_TRACING=1 uv run --directory python-backend --locked uvicorn main:app --host 127.0.0.1 --port 8104
```

Run `npm run --prefix e2e test:live` from the original shell without the key.
Stop the backend when finished.

## Download a tested demo

After CI passes on a push to `main`, the run's **Artifacts** section contains a
source ZIP named for the commit. Compare its SHA-256 checksum with the run
summary. Unzip it and follow the included README. The bundle includes both
lockfiles and requires local installation. The live workflow runs separately.
