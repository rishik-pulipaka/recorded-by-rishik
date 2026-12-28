# Recorded by Rishik — Photography Booking Platform

A full-stack photography booking platform built with Next.js 16.2.6 / React 19, FastAPI, PostgreSQL, and Clerk auth. Clients can request instant quotes, book sessions, message the photographer, and receive deliverables — all from a single interface.

> **Branch status (`feat/resume-truth-coding`):** this document describes what the code on this branch does. This branch is **not production yet**. Production (`main`) is still the previous release: Vercel frontend + Render FastAPI + PostgreSQL via `DATABASE_URL` + Clerk + Resend + Google Calendar + Cloudinary. Nothing on this branch runs on AWS, and nothing here has been deployed. Rolling it out is a manual, ordered process — see [`DEPLOY.md`](DEPLOY.md).

**API (production, previous release, `/health` verified):** https://recorded-by-rishik-api.onrender.com
**Frontend:** Vercel deployment. The custom domain `recordedbyrishik.com` referenced in `app/sitemap.ts` and internal docs did **not** resolve in DNS when last checked (NXDOMAIN, 2026-12-11), so it is not a working live URL until the domain/DNS is set up.

---

## Features (as implemented on this branch)

- **Multi-step booking form** — 7-step flow with persistent state. The service catalog comes from `GET /api/v1/pricing`; the live quote panel, review step and submit all use the backend (`POST /api/v1/quotes`, via `app/book/useQuote.ts`). The frontend contains no prices (`lib/pricing.ts` only maps API rules into view models).
- **Database pricing catalog** — `pricing_rules` rows with stable slugs (`headshot-basic`, `extra-edits`, `weekend-surcharge`, ...), seeded from the real product catalog by `python -m app.seed` (6 shoot types, 17 packages, 3 add-ons, and a weekend modifier that is switched off). Admin pricing edits change what is quoted *and* what a booking is charged, because there is one source of truth.
- **Instant quoting** — `POST /api/v1/quotes` prices with Decimal math from the DB (weekend modifier follows the Pacific calendar date), persists the quote for 24 hours, and the booking later converts that persisted quote (`quote_id`), after checking it matches the shoot type, package, add-ons and weekday/weekend, is unexpired and unused.
- **Real availability** — the booking UI calls `GET /api/v1/availability`: business hours (Pacific, admin-configurable) minus Google Calendar freebusy minus blocking bookings in the database. Google failures fail open; database bookings always block.
- **Booking creation** — priced from the DB (never from client-sent totals), `BookingAddon` rows snapshot each add-on price, overlapping time slots return **409**, and an optional `Idempotency-Key` header makes retries return the original booking (same key + different body is rejected). Check-then-insert is serialized with a Postgres advisory lock.
- **Booking lifecycle** — explicit allowed transitions only (`pending_confirmation → confirmed → deposit_paid → completed`, with `cancelled`/`archived` exits; terminal states have no way out). Illegal transitions return 409; confirming re-checks for conflicts. Every change writes an append-only `booking_events` row, enforced both by SQLAlchemy mapper events and by database triggers.
- **Admin dashboard** — bookings with the lifecycle above, CRM client view (lifetime value, days since last shoot), unconverted quote recovery, pricing editor, funnel analytics (quote → booking conversion from persisted conversions; "next 7 days" uses a true 7-day window), business hours, Google Calendar OAuth, and deliverable upload.
- **Client portal** — upcoming/past bookings, deliverable download, reschedule requests, messaging thread.
- **Deliverables** — two forms, both supported: an external `gallery_url` (backward compatible; Cloudinary/other link) and an S3-backed file. For S3 the admin UI asks the API for a presigned PUT, the browser uploads straight to S3 (bytes never pass through the API), then the API verifies the object with `HeadObject` (size, content type, booking tag) before recording it. Clients and admins download through short-lived presigned GET URLs. Returns **503** when S3 is not configured.
- **Redis cache** — cache-aside layer (`backend/app/services/cache.py`) for `GET /api/v1/pricing` (300s TTL, invalidated on admin pricing writes) and `GET /api/v1/availability` (120s TTL, whole prefix invalidated when a booking is created/confirmed/cancelled, or business hours / calendar connection change). Uses real Redis when `REDIS_URL` is set; otherwise an in-process TTL store (per process, not shared). Cache failures degrade to a miss instead of failing requests.
- **Transactional emails** — Resend for booking received (admin), booking confirmed (client), and gallery ready. A reminder template exists in code but no scheduler sends it.
- **Google Calendar sync** — OAuth flow in admin settings; confirming a booking creates a calendar event and cancelling deletes it.
- **Auth** — Clerk (email + Google), JWT verification on FastAPI, role-based access (`admin` vs `client`).
- **Database** — PostgreSQL with SQLModel (SQLAlchemy + Pydantic) and two Alembic migrations (`001_string_package_id`, `002_resume_truth_coding`).
- **Tests** — backend pytest suite: **268 tests passed** on this branch (quote engine, pricing catalog/seed, availability, booking flow incl. conflicts and idempotency, lifecycle, deliverables/S3 with moto, cache with fakeredis, migration, public/client/admin API incl. ownership 403s). The frontend has **no automated tests**; it is verified by `npm run typecheck`, `npm run lint` and `npm run build`, which pass.

---

## Tech stack

| Layer | Choice | Why |
|---|---|---|
| Frontend | Next.js 16.2.6 / React 19 (App Router) | Server components for SEO, streaming, ISR |
| Styling | Tailwind CSS v4 | Utility-first, zero runtime |
| Auth | Clerk | Drop-in Next.js + FastAPI JWT integration, free tier |
| Backend | FastAPI (Python) | Async, typed, great DX, Pydantic already in SQLModel |
| ORM | SQLModel | SQLAlchemy DDL visible in Alembic migrations |
| Database | PostgreSQL (via `DATABASE_URL`) | Relational integrity for bookings/pricing/users; JSONB for event payloads |
| Email | Resend | Simple SDK, generous free tier (3k emails/mo) |
| Calendar | Google Calendar API | Free, already where shoots live |
| Images | Cloudinary (CDN) | Serves site gallery/hero images today, on-the-fly transforms |
| Cache | Redis (`REDIS_URL`) with in-process fallback | Shared cache when configured; graceful degradation when not |
| Object storage | S3 presigned URLs (boto3), env-gated | Direct browser-to-S3 deliverable transfer; disabled (503) until `S3_BUCKET` is set |
| Deploy FE | Vercel | Next.js native, free tier |
| Deploy BE | Render | Free web service, Dockerfile support |

---

## Architecture

```
Browser
  │
  ├── Vercel (Next.js)
  │     ├── /book             — booking form: catalog, quote, availability, submit all via the API
  │     ├── /services         — pricing page rendered from GET /pricing
  │     ├── /dashboard        — client portal (Clerk protected)
  │     ├── /admin            — admin dashboard (Clerk + role protected)
  │     └── /sign-in, /sign-up — Clerk hosted components
  │
  ├── Render (FastAPI)
  │     ├── GET  /api/v1/pricing              — active pricing rules (cached 300s)
  │     ├── POST /api/v1/quotes               — DB-priced, persisted quote (24h)
  │     ├── GET  /api/v1/availability         — hours − Google freebusy − DB bookings (cached 120s)
  │     ├── POST /api/v1/bookings             — DB pricing, conflict 409, Idempotency-Key
  │     ├── /api/v1/bookings/{id}/*, /me/*    — client portal API (messages, deliverables, downloads)
  │     └── /api/v1/admin/*                   — admin API (role-gated): lifecycle, pricing, uploads, analytics
  │
  └── S3 (only when configured) — browser PUTs/GETs deliverable bytes directly with presigned URLs

PostgreSQL (DATABASE_URL) ──────────────── FastAPI (SQLModel)
Redis (REDIS_URL, optional) ─────────────── cache-aside: pricing 300s, availability 120s
S3 (S3_BUCKET, optional) ───────────────── presigned PUT/GET, bytes bypass the API
Cloudinary ─────────────────────────────── site gallery/hero images; also usable as a gallery_url target
Clerk ──── JWT ────────────────────────── FastAPI auth middleware
Google Calendar ──── OAuth refresh token ─ FastAPI calendar service (token stored in settings table)
Resend ──────────────────────────────────── FastAPI email service
```

**Auth flow:**
1. User signs in via Clerk on the Next.js frontend
2. Clerk issues a JWT with `metadata.role` claim
3. Next.js middleware (`proxy.ts`) checks the claim — redirects non-admins away from `/admin/*`
4. API calls from the frontend include `Authorization: Bearer <token>`
5. FastAPI `auth.py` fetches Clerk JWKS (TTL-cached 10 min), verifies the JWT, upserts the user row on first login

**Booking creation flow:**
1. `/book` loads `GET /pricing`, then `GET /availability` for the chosen date range.
2. The quote panel calls `POST /quotes`; the review step and submit reuse that persisted quote.
3. Submit sends `POST /bookings` with an `Idempotency-Key` and the `quote_id`. The server re-prices from the DB, takes the schedule lock, rejects overlaps with 409, writes the booking, add-on snapshots, a `booking_created` event, marks the quote converted, and clears the availability cache.

**Booking lifecycle (allowed transitions only):**
```
pending_confirmation → confirmed → deposit_paid → completed → archived
        │                  │             │
        └──────────────────┴─────────────┴──→ cancelled   (terminal)
        (pending/confirmed/deposit_paid can also → archived)
```
`deposit_paid` is a workflow status an admin sets by hand; there is no payment processor behind it. Every transition and admin edit writes a `booking_events` row; the table is append-only.

---

## Production today vs this branch vs AWS

**Production today (`main`):** frontend on Vercel (custom domain does not currently resolve — see note at top), FastAPI on Render, PostgreSQL via `DATABASE_URL`, Clerk, Resend, Google Calendar, Cloudinary. It is **not** on AWS, and it does not yet have this branch's pricing catalog, availability wiring, conflict/idempotency, lifecycle rules, or S3 deliverables.

**This branch:** code only. Nothing is deployed, no database has been migrated, and no AWS resources are claimed to exist.

**AWS-capable, not AWS-hosted:** the code can use Redis (`REDIS_URL`) and S3 presigned upload/download (`S3_BUCKET` + AWS credentials), activated purely by environment variables. Until those are set against real resources, the cache is the in-process fallback and S3 endpoints return 503. RDS, ElastiCache, S3 and Redis are **not** live today. Moving Postgres to RDS is a database-URL change plus a dump/restore. ElastiCache is VPC-only and unreachable from Render, so literally running on RDS + S3 + ElastiCache requires backend compute inside the VPC. See `backend/AWS.md` for honest options, costs and teardown.

---

## Known limitations

- **No payment processor.** `deposit_amount`, `balance_paid` and the `deposit_paid` status are workflow fields an admin sets; there is no Stripe or other integration. Deposits are arranged outside the platform.
- **Group packages are quoted at the one-person rate.** Group packages are priced per person in the catalog, but the booking flow has no headcount field, so quotes and bookings carry a single person's price; the UI says the final group total depends on attendees and it must be settled with the client.
- **S3 replacement orphans the old object.** Replacing a deliverable's S3 file updates the database row but does not delete the previous object. Optional S3 lifecycle rules can clean up; there is no cleanup job in code.
- **Google refresh token is stored in the `settings` table** (database), not in a secrets manager.
- **Reminder emails have no scheduler.** The template exists; nothing sends it.
- **`create_all()` still runs at startup**, but it only creates missing tables — it does not add columns to existing ones. An existing database must be migrated with `alembic upgrade head` (migration `002`) before the new backend serves traffic.
- **Postgres-specific pieces need rollout verification.** The advisory lock, the `booking_events` triggers and migration `002` are exercised by the test suite on SQLite; their Postgres behavior should be smoke-tested in staging or during the manual rollout (see the checklist in `DEPLOY.md`).
- **The in-process cache fallback is per process.** Without `REDIS_URL`, multiple workers/instances each cache separately; invalidation only reaches the process that handled the write, bounded by the 120s/300s TTLs.
- **No frontend tests.** Only typecheck, lint and build.

---

## Local dev setup

### Prerequisites
- Node.js 20+
- Python 3.12+
- A PostgreSQL database and Clerk app (free tiers exist) — see `SECRETS_TODO.md`

### Backend

```bash
cd backend

# Create virtualenv
python -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows

# Runtime deps, plus test deps (pytest, moto, fakeredis) if you will run tests
pip install -r requirements.txt
pip install -r requirements-dev.txt

# Create .env from example (names only; fill in your own values)
cp .env.example .env
# Fill in DATABASE_URL, CLERK_SECRET_KEY, CLERK_JWKS_URL (see SECRETS_TODO.md)

# Apply migrations, then seed the pricing catalog (idempotent upsert)
alembic upgrade head
python -m app.seed

# Start API
uvicorn app.main:app --reload --port 8000
```

### Frontend

```bash
# From the repo root
npm ci

# Create .env.local from example
cp .env.example .env.local
# Fill in Clerk keys and NEXT_PUBLIC_API_URL=http://localhost:8000

npm run dev
```

The booking page needs the backend running **and seeded** — it has no local price list to fall back on.

### Verification commands

```bash
# Backend (from backend/)
pytest

# Frontend (from the repo root)
npm run typecheck
npm run lint
npm run build
```

On this branch: backend `pytest` — 268 passed; frontend typecheck, lint and build pass.

---

## Database schema

Managed via Alembic — the DDL is in `backend/alembic/versions/` (`001_string_package_id`, `002_resume_truth_coding`). Key tables:

| Table | Purpose |
|---|---|
| `users` | Clerk-linked users, role: `client` \| `admin` |
| `pricing_rules` | Shoot types, packages, add-ons, modifiers; unique `slug` |
| `bookings` | Lifecycle status, package slug/id, quote total, unique `idempotency_key` + `request_fingerprint`; indexes on `start_time`, `status` |
| `booking_addons` | Junction: booking ↔ pricing rule, with `price_snapshot` |
| `booking_events` | Append-only audit log (mapper events + Postgres triggers) |
| `quotes` | Persisted quotes (24h validity), `service_date`, `converted_to_booking_id` |
| `messages` | Per-booking message thread |
| `deliverables` | Optional `gallery_url`, plus S3 fields: unique `s3_key`, `original_filename`, `content_type`, `size_bytes` |
| `settings` | KV store for business hours, calendar tokens |

Migration `002` adds the slug, idempotency, quote-date and deliverable/S3 columns and indexes, makes `deliverables.gallery_url` nullable, and installs the `booking_events` triggers. Each step is skipped if already present.

---

## Deployment

**This branch must be rolled out manually and in order.** The full runbook (env tables, migration-first order, verification, rollback) is in [`DEPLOY.md`](DEPLOY.md); AWS specifics are in [`backend/AWS.md`](backend/AWS.md); initial service setup is in `SECRETS_TODO.md`.

Order, in short:

1. Back up the production database.
2. Run `alembic upgrade head` against the production database (before deploying the new backend).
3. Run `python -m app.seed` to upsert the catalog and deactivate legacy generic rules.
4. Configure backend env (Redis/S3 are optional).
5. Deploy the backend; verify `/health`, `/pricing`, `/availability`, then a quote and a test booking.
6. Deploy the frontend; verify booking, admin and client flows.

First-time admin setup: `UPDATE users SET role = 'admin' WHERE email = 'your@email.com';` then connect Google Calendar in `/admin/settings`.

---

## Project structure

```
.
├── app/                    # Next.js App Router
│   ├── (auth)/             # Clerk sign-in / sign-up pages
│   ├── admin/              # Admin dashboard (protected): bookings, pricing, quotes, analytics, settings
│   ├── book/               # Multi-step booking form (+ useQuote.ts quote hook)
│   ├── dashboard/          # Client portal (protected)
│   ├── gallery/            # Photo galleries by category
│   ├── services/           # Services & pricing page (rendered from GET /pricing)
│   ├── contact/            # Contact form
│   └── ...
├── lib/
│   ├── api.ts              # Typed fetch wrapper: pricing, quotes, availability, bookings, deliverables, S3 upload
│   ├── pricing.ts          # Types + mappers for API pricing rules (no prices)
│   ├── scheduling.ts       # Pacific-time helpers for slots/dates (slots come from the API)
│   └── cloudinary.ts       # Site image hosting helpers
├── backend/
│   ├── app/
│   │   ├── main.py         # FastAPI app, CORS, routers
│   │   ├── auth.py         # Clerk JWT verification, user upsert
│   │   ├── config.py       # Environment settings
│   │   ├── db.py           # Postgres connection, create_all, session dep
│   │   ├── db_triggers.py  # booking_events append-only triggers (startup install)
│   │   ├── models/         # SQLModel table definitions
│   │   ├── schemas/        # Pydantic request/response schemas
│   │   ├── routers/        # public, client, admin route handlers
│   │   ├── services/       # quote_engine, scheduling, calendar, email, cache, storage, deliverables
│   │   └── seed.py         # Pricing catalog upsert (python -m app.seed)
│   ├── tests/              # pytest suite (unit + API integration)
│   ├── alembic/            # Migrations 001, 002
│   ├── AWS.md              # AWS options, S3/Redis setup, costs, teardown
│   ├── Dockerfile
│   └── render.yaml
├── proxy.ts                # Clerk route protection (middleware)
├── DEPLOY.md               # Rollout runbook
├── .env.example
└── SECRETS_TODO.md
```
