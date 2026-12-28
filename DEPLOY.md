# Deployment Guide

> **Status:** this runbook is for the branch `feat/resume-truth-coding`. That branch is **not deployed**. Production (`main`) is the previous release: Vercel frontend + Render FastAPI + PostgreSQL (`DATABASE_URL`) + Clerk + Resend + Google Calendar + Cloudinary. Nothing here runs on AWS. The custom domain `recordedbyrishik.com` did not resolve as of the 2026-12-11 check, so use the Vercel URL for verification.
>
> There is no payment processor: deposit/balance are workflow fields only.

All steps below are **manual**. Nothing in the repo deploys, migrates or seeds automatically (the only automatic DB work is `create_all()` + trigger install at backend startup, which does **not** add columns to existing tables).

---

## 1. Rollout order (production)

Do these in order. Do not deploy the new backend before the migration.

1. **Back up the production database** (provider snapshot or `pg_dump`). Confirm you can restore it.
2. **Run the migration against the production DB**, from a trusted machine, with `DATABASE_URL` pointing at production:
   ```bash
   cd backend
   pip install -r requirements.txt
   DATABASE_URL=<production url> alembic upgrade head   # applies 002_resume_truth_coding
   ```
   Why first: startup `create_all()` creates missing *tables* but never adds columns to existing ones, so a new backend against an un-migrated database fails on the new columns.
3. **Seed the catalog**:
   ```bash
   DATABASE_URL=<production url> python -m app.seed
   ```
   Idempotent upsert by slug: creates the 4 shoot types / 12 packages / 3 add-ons / weekend modifier, refreshes names/descriptions/meta, **never overwrites an existing rule's `base_price`** (admin edits win), and deactivates the old generic rules ("30 Minutes", "1 Hour", "Print Package", ...). It also clears the pricing cache key if a cache is reachable from where you run it; otherwise the 300s TTL (or the next admin pricing write) clears it.
4. **Configure backend environment** (section 2). Redis and S3 are optional; unset means in-process cache and S3 endpoints returning 503.
5. **Deploy the backend** (Render). Verify (section 4a): `/health`, `/api/v1/pricing`, `/api/v1/availability`, a quote and a test booking.
6. **Deploy the frontend** (Vercel). Verify (section 4b): booking, admin and client flows.

### Why migration-first is expected to be tolerated

Migration `002` only adds nullable columns (`pricing_rules.slug`, `quotes.service_date`, `bookings.idempotency_key` / `request_fingerprint`, `deliverables.s3_key` / `original_filename` / `content_type` / `size_bytes`), unique/regular indexes, makes `deliverables.gallery_url` nullable, and installs the `booking_events` append-only trigger. The previous backend does not reference the new columns, so it is expected to keep running between steps 2 and 5. Each migration step is skipped when already present, so it is safe to re-run. **Do not treat this as a zero-downtime guarantee:** index creation and the trigger/function DDL take brief locks, the old backend and the new database have not been exercised together in a staging environment, and the Postgres-specific parts (advisory lock, trigger, migration) are covered by SQLite-based tests only. Smoke-test on a staging copy of the database first if you can, and pick a quiet window.

Seeding in step 3 runs before the new backend is live. The old backend books from its own hard-coded price tables, so the seed does not change old booking totals, but it does change what the old `GET /pricing` and the admin pricing editor list (the legacy generic rules disappear).

---

## 2. Backend environment (Render)

Names only; set values in the Render dashboard. Never commit values. `backend/.env.example` and `backend/render.yaml` list the same names.

| Variable | Required | Purpose |
|---|---|---|
| `DATABASE_URL` | yes | PostgreSQL URL (SQLAlchemy format, `postgresql+psycopg2://...`, TLS if hosted) |
| `CLERK_SECRET_KEY` | yes | Clerk backend key |
| `CLERK_JWKS_URL` | yes | Clerk JWKS endpoint for JWT verification |
| `RESEND_API_KEY` | for email | Transactional email; emails are skipped/fail soft without it |
| `GOOGLE_CLIENT_ID` | for calendar | Google OAuth client |
| `GOOGLE_CLIENT_SECRET` | for calendar | Google OAuth client secret |
| `ALLOWED_ORIGINS` | yes | CORS origins, JSON list form, e.g. the Vercel URL. Also used to find the frontend URL for the OAuth redirect |
| `API_BASE_URL` | yes | This API's public URL (Google OAuth callback is built from it) |
| `ENVIRONMENT` | yes | `production` hides `/docs`, `/redoc` and the sentry-test route |
| `SENTRY_DSN` | optional | Error tracking |
| `REDIS_URL` | optional | Redis cache. Empty = in-process fallback. ElastiCache is VPC-only and unreachable from Render (see `backend/AWS.md`); use a hosted Redis with a public endpoint, or leave unset |
| `S3_BUCKET` | optional | Enables S3 deliverables. Empty = presign/complete/download return 503 |
| `AWS_ACCESS_KEY_ID` | with S3 | IAM credentials (least privilege, see `backend/AWS.md`) |
| `AWS_SECRET_ACCESS_KEY` | with S3 | IAM credentials |
| `AWS_DEFAULT_REGION` | with S3 | Bucket region |

Google Calendar note: the refresh token obtained through the admin OAuth flow is stored in the `settings` table of the database.

### Optional services — manual setup

**S3 (deliverables):** see `backend/AWS.md` for the full checklist. Summary: private bucket with Block Public Access on, encryption (and optionally versioning), an IAM user/policy limited to `deliverables/*`, a CORS rule for the frontend origin, then set the four S3 variables and redeploy. Known limitation: replacing a deliverable leaves the previous object in the bucket.

**Redis (cache):** set `REDIS_URL` to a Redis the backend can reach. Pricing is cached 300s (invalidated on admin pricing writes); availability 120s (cleared on booking create/confirm/cancel and on business-hours or calendar changes). If Redis is unset or down, the app silently uses an in-process per-process cache; requests never fail because of the cache.

---

## 3. Frontend environment (Vercel)

The app will show "Internal Server Error" on Vercel if the Clerk variables are not set.

Go to: **Vercel Dashboard → Project → Settings → Environment Variables**

| Variable | Value |
|---|---|
| `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY` | `pk_live_...` from Clerk dashboard |
| `CLERK_SECRET_KEY` | `sk_live_...` from Clerk dashboard |
| `NEXT_PUBLIC_CLERK_SIGN_IN_URL` | `/sign-in` |
| `NEXT_PUBLIC_CLERK_SIGN_UP_URL` | `/sign-up` |
| `NEXT_PUBLIC_CLERK_AFTER_SIGN_IN_URL` | `/dashboard` |
| `NEXT_PUBLIC_CLERK_AFTER_SIGN_UP_URL` | `/dashboard` |
| `NEXT_PUBLIC_API_URL` | Your backend URL (e.g. `https://your-api.onrender.com`). **Required for booking**: pricing, quotes and availability all come from this API; there is no local fallback |
| `NEXT_PUBLIC_GA_MEASUREMENT_ID` | Your `G-XXXXXXXXXX` GA4 ID (optional) |
| `CLOUDINARY_CLOUD_NAME` | Cloudinary cloud name (site gallery/hero images) |
| `CLOUDINARY_API_KEY` | Cloudinary API key |
| `CLOUDINARY_API_SECRET` | Cloudinary API secret |

Clerk keys: Clerk Dashboard (dashboard.clerk.com) → your app → API Keys. Use `pk_live_` / `sk_live_` for production, `pk_test_` / `sk_test_` for preview/staging.

After adding variables, Vercel will prompt a redeploy.

---

## 4. Verification checklist

### 4a. After the backend deploy (before the frontend)

- [ ] `GET /health` → `{"status":"ok"}`
- [ ] `GET /api/v1/pricing` returns the slugged catalog (e.g. `headshot-basic`, `weekend-surcharge`) and **not** the legacy generic rules
- [ ] `GET /api/v1/availability?from=YYYY-MM-DD&to=YYYY-MM-DD` returns slots within business hours (Pacific); a day with a Google Calendar event or an existing booking shows those times removed
- [ ] `POST /api/v1/quotes` with a real package slug returns line items and a total matching the DB price; a weekend date adds the 15% modifier
- [ ] Create a **test booking** (use a test email you control): 201, `quote_total` matches the quote, and the booking appears in `/admin/bookings`
- [ ] Repeat the identical request with the same `Idempotency-Key`: returns the same booking, no second row
- [ ] Book an overlapping time: **409**
- [ ] Postgres-only smoke tests: the `booking_events_append_only_trg` trigger exists (`SELECT tgname FROM pg_trigger WHERE tgname = 'booking_events_append_only_trg';`), and an `UPDATE` on a `booking_events` row is rejected
- [ ] Confirm the test booking as admin (calendar event + email if configured); try an illegal transition (e.g. `pending_confirmation → completed`): 409
- [ ] If Redis is configured: `GET /pricing` twice, then edit a price in admin and confirm the next `GET /pricing` reflects it immediately
- [ ] If S3 is configured: see the verification list in `backend/AWS.md`. If not: `POST /api/v1/admin/uploads/presign` returns 503 (expected)
- [ ] Clean up the test booking (cancel it; `booking_events` rows are append-only by design and stay)

### 4b. After the frontend deploy

- [ ] `/services` renders prices from the API
- [ ] `/book`: catalog loads, quote panel updates, availability shows real slots, review → submit creates a booking, and the confirmation page appears
- [ ] Admin: bookings list, status transitions, pricing editor edit → visible on `/services` and in a new quote, business hours edit → availability changes, Google Calendar status
- [ ] Admin deliverables: gallery-link attach works; S3 file upload works if S3 is configured
- [ ] Client portal (`/dashboard`): own bookings only, deliverable download, messages, reschedule request

---

## 5. Rollback notes

- **App rollback is safe to try; database rollback is not automatic.** Rolling the backend/frontend back to the previous deploy is the normal first move. **Keep the new DB columns, indexes and the `booking_events` trigger in place** when you do: the previous code does not use them, and removing them discards data written by the new release.
- **Do not run `alembic downgrade` blindly.** Downgrade `002` drops the slug, idempotency, quote-date and S3 columns (and their data) and the append-only trigger. In particular:
  - Deliverables created with an S3 file only have `gallery_url = NULL`; the previous code expects a gallery URL and may error when reading them. The downgrade deliberately leaves `gallery_url` nullable in that case, but the S3 columns it drops are the only record of those files (the objects stay in the bucket).
  - Quote conversions (`quotes.converted_to_booking_id`) and `bookings.idempotency_key` / `request_fingerprint` are lost if those columns are dropped.
  - The previous frontend/backend pair prices from its own tables again; bookings made on the new release keep the totals and add-on snapshots they were created with.
- If a restore is truly needed, restore from the step-1 backup and accept loss of everything written since.
- Seeding is not reversed by rollback: the legacy generic pricing rules stay `active = false` and the slugged catalog remains. Reactivate legacy rules through the admin pricing editor only if the old release needs them.
- Roll back the frontend and backend together if the booking flow is affected: the new frontend requires the new API (`/pricing`, `/availability`, `/quotes`) and does not work against the previous backend.

---

## Local Development

See `README.md` ("Local dev setup") for the full flow. Short version:

```bash
# Backend
cd backend && python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt     # includes runtime deps + pytest/moto/fakeredis
cp .env.example .env                    # fill DATABASE_URL, CLERK_SECRET_KEY, CLERK_JWKS_URL
alembic upgrade head
python -m app.seed
uvicorn app.main:app --reload --port 8000

# Frontend (repo root)
npm ci
cp .env.example .env.local              # Clerk keys, NEXT_PUBLIC_API_URL=http://localhost:8000
npm run dev
```

Verification commands: `cd backend && pytest` (268 passed on this branch), then from the repo root `npm run typecheck`, `npm run lint`, `npm run build`. There are no frontend tests.

`.env.local` is gitignored — keep secret keys out of the repo. Example `.env.local` shape (placeholders only):

```
NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_test_...
CLERK_SECRET_KEY=sk_test_...
NEXT_PUBLIC_CLERK_SIGN_IN_URL=/sign-in
NEXT_PUBLIC_CLERK_SIGN_UP_URL=/sign-up
NEXT_PUBLIC_CLERK_AFTER_SIGN_IN_URL=/dashboard
NEXT_PUBLIC_CLERK_AFTER_SIGN_UP_URL=/dashboard
NEXT_PUBLIC_API_URL=http://localhost:8000
NEXT_PUBLIC_GA_MEASUREMENT_ID=
CLOUDINARY_CLOUD_NAME=
CLOUDINARY_API_KEY=
CLOUDINARY_API_SECRET=
```

---

## Build & Deploy Checklist (short form)

- [ ] DB backed up
- [ ] `alembic upgrade head` run against production, then `python -m app.seed`
- [ ] Backend env set (section 2), backend deployed, section 4a passes
- [ ] Frontend env set (section 3), `npm run typecheck && npm run lint && npm run build` pass locally, frontend deployed, section 4b passes
- [ ] Known limitations reviewed (README): no payments, group packages quoted at the one-person rate, S3 replacement orphans old objects, no reminder scheduler

## Notes

- `proxy.ts` is the Next.js 16 equivalent of `middleware.ts` — handles Clerk auth on all routes
- If the Vercel build fails, check **Vercel Dashboard → Deployments → [latest] → Build Logs**
- If the Render deploy fails the health check, check that `DATABASE_URL` is reachable and the migration was applied
