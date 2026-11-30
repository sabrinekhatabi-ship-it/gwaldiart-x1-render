# GwaldiArt X1 Render Engine

A separate, **private**, real FFmpeg rendering worker. Railway project: `ce1e33a1-74de-42d3-81fc-9878e7c456b4`. It does not initiate generation or charge a wallet.

## API

- `GET /healthz` — FFmpeg availability; no secrets.
- `POST /v1/validate` — schema check only, `X-Worker-Key` header. Does NOT fetch media or perform video processing.
- `POST /v1/render` — disabled by default; validates, queues **one concurrent job in worker memory** and processes FFmpeg, uploads to existing private Supabase `gwa-customer-media` bucket. Poll `GET /v1/jobs/{job_id}`. A successful upload is not equivalent to registering a final asset in project database. **Do not enable production traffic until durable queue/recovery and verified billing integration are implemented.**

## Required Railway secrets

- `WORKER_API_KEY` — random >= 32-character secret; never expose to browser.
- `INPUT_HOST_ALLOWLIST` — comma-separated exact trusted media hostnames (for example the Supabase project hostname); intentionally rejects other sources.
- `SUPABASE_URL` — Supabase project HTTPS origin.
- `SUPABASE_SERVICE_ROLE_KEY` — needed ONLY when enabling rendering; private storage uploads; never in WordPress JavaScript.
- `RENDER_EXECUTION_ENABLED=false` by default. Leave false until durable job persistence, signed access, security review, validated media tests and financial controls are complete.

## Operational limitations and gates

- Worker holds job status in RAM: a restart loses state and may interrupt render; no durable queue. Current prototype is **not production-ready**.
- Source URLs are signed and limited in validity. Host allowlist + DNS public-address check is defense in depth, but HTTPS resolver is not pinned; only authorize infrastructure-controlled hostnames.
- Source probing verifies duration, but not full codec and stream presence pre-processing.
- The worker cannot directly debit/refund GWC. No financial operation occurs.
- Upload is private; asset rows and delivery signed links need integration with `gwa-montage-api` after verification.

## Local tests

`pip install -r requirements.txt pytest && pytest -q`

Build: `docker build -t gwaldiart-x1-render .`; run with `docker run -p 8080:8080 -e WORKER_API_KEY=... -e INPUT_HOST_ALLOWLIST=... gwaldiart-x1-render`.

## Version 4 deployment notes (2026-11-30)
- Private MP4 uploads now stream from disk with bounded output size, H.264 video check, explicit Content-Length, no redirects, and fail-closed Supabase host matching.
- Seven local automated tests pass, including an actual FFmpeg audio/video render and a mocked Supabase Storage upload. This does not establish a Railway deployment or live-storage success.
- **Do not enable RENDER_EXECUTION_ENABLED** until the worker has a durable queue, a secure Supabase job ownership/asset-registration callback, and a recovery strategy for crashes and uncertain uploads. Current process-local JOBS status is not durable; restarts lose status.
- `WORKER_API_KEY` and `SUPABASE_SERVICE_ROLE_KEY` are intentionally not set on Railway; never use client-side or browser calls carrying these keys. The current deployment target should be private to server-to-server calls.
- Upload retries when the object exists need reconciliation; the worker intentionally uses `x-upsert: false` to prevent overwrites.
