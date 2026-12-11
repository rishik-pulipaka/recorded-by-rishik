# Recorded by Rishik — Photography Booking Platform

A full-stack photography booking platform built with Next.js 16.2.6 / React 19, FastAPI, PostgreSQL, and Clerk auth. Clients can request instant quotes, book sessions, message the photographer, and receive gallery deliverables — all from a single polished interface.

**API (live, `/health` verified):** https://recorded-by-rishik-api.onrender.com  
**Frontend:** Vercel deployment. Note: the custom domain `recordedbyrishik.com` referenced in `app/sitemap.ts` and internal docs does not currently resolve in DNS (NXDOMAIN, checked 2026-12-11), so it is not a working live URL until the domain/DNS is set up

---

## Features

- **Multi-step booking form** — 7-step flow with persistent state and a live quote panel computed locally in the browser (`lib/pricing.ts`); time slots are generated locally (hourly, 9 AM-6 PM Pacific). The booking UI does not call the backend availability or quote endpoints today
- **Instant quoting** — the booking UI computes quotes locally from pricing constants in `lib/pricing.ts` for zero-latency feedback. A separate backend quote engine (`POST /api/v1/quotes`, Decimal math over DB `pricing_rules`, weekend modifier, quotes persisted 24h) exists as an API but is not wired into the booking UI yet; the two pricing sources are a known limitation (see below)
- **Admin dashboard** — bookings with status state machine, CRM client view (lifetime value, days since last shoot), unconverted quote recovery, pricing editor, funnel analytics, business hours, and Google Calendar OAuth
- **Client portal** — upcoming/past bookings, gallery delivery, reschedule requests, messaging thread
- **Transactional emails** — Resend for booking received (admin), booking confirmed (client), and gallery ready. A reminder template exists in code but no scheduler sends it
- **Google Calendar sync** — OAuth flow in admin settings; confirming a booking creates a calendar event and cancelling deletes it. The backend also exposes `GET /api/v1/availability` (Google Calendar freebusy over business hours), but the booking form does not use it yet — it shows locally generated slots
- **Auth** — Clerk (email + Google), JWT verification on FastAPI, role-based middleware (`admin` vs `client`)
- **Database** — PostgreSQL with SQLModel (SQLAlchemy + Pydantic), Alembic migrations (SQL DDL visible in `backend/alembic/versions/`)
- **Redis cache** — cache-aside layer (`backend/app/services/cache.py`) for `GET /api/v1/pricing` (300s TTL, invalidated on admin pricing writes) and `GET /api/v1/availability` (120s TTL). Uses real Redis when `REDIS_URL` is set; otherwise falls back to an in-process TTL store, and cache failures degrade to a miss instead of failing requests
- **S3 presigned uploads** — admin-only `POST /api/v1/admin/uploads/presign` returns a presigned PUT URL (900s) so file bytes go browser-to-S3 directly and never pass through the API; returns 503 when `S3_BUCKET` is unset. Gallery/hero images served to visitors today come from Cloudinary, not S3, and the presign endpoint has no frontend caller yet
- **Tests** — 30-test pytest suite in `backend/tests/` (quote-engine unit tests; public/client/admin API integration tests incl. ownership 403s; cache tests with fakeredis; S3 presign tests with moto). Run: `cd backend && pip install -r requirements-dev.txt && pytest`

---

## Tech stack

| Layer | Choice | Why |
|---|---|---|
| Frontend | Next.js 16.2.6 / React 19 (App Router) | Server components for SEO, streaming, ISR |
| Styling | Tailwind CSS v4 | Utility-first, zero runtime |
| Auth | Clerk | Drop-in Next.js + FastAPI JWT integration, free tier |
| Backend | FastAPI (Python) | Async, typed, great DX, Pydantic already in SQLModel |
| ORM | SQLModel | SQLAlchemy DDL visible in Alembic migrations (resume evidence) |
| Database | PostgreSQL (via `DATABASE_URL`) | Relational integrity for bookings/pricing/users; JSONB for semi-structured meta |
| Email | Resend | Simple SDK, generous free tier (3k emails/mo) |
| Calendar | Google Calendar API | Free, already where shoots live |
| Images | Cloudinary (CDN) | Serves gallery/hero images today, on-the-fly transforms |
| Cache | Redis (`REDIS_URL`) with in-process fallback | Shared cache when configured; graceful degradation when not |
| Object storage | S3 presigned URLs (boto3), env-gated | Direct browser-to-S3 uploads; disabled (503) until `S3_BUCKET` is set |
| Deploy FE | Vercel | Next.js native, free tier |
| Deploy BE | Render | Free web service, Dockerfile support |

---

## Architecture

```
Browser
  │
  ├── Vercel (Next.js)
  │     ├── /book             — multi-step booking form (client component)
  │     ├── /dashboard        — client portal (Clerk protected)
  │     ├── /admin            — admin dashboard (Clerk + role protected)
  │     └── /sign-in, /sign-up — Clerk hosted components
  │
  └── Render (FastAPI)
        ├── /api/v1/pricing          — public pricing rules
        ├── /api/v1/quotes           — quote engine
        ├── /api/v1/availability     — Google Calendar freebusy
        ├── /api/v1/bookings         — create booking, messaging
        ├── /api/v1/me/*             — client portal API
        └── /api/v1/admin/*          — admin API (role-gated)

PostgreSQL (DATABASE_URL) ──────────────── FastAPI (SQLModel)
Redis (REDIS_URL, optional) ─────────────── cache-aside: pricing 300s, availability 120s
S3 (S3_BUCKET, optional) ───────────────── presigned PUT/GET, bytes bypass the API
Cloudinary ─────────────────────────────── gallery/hero images served to visitors today
Clerk ──── JWT ────────────────────────── FastAPI auth middleware
Google Calendar ──── OAuth refresh token ─ FastAPI calendar service
Resend ──────────────────────────────────── FastAPI email service
```

**Auth flow:**
1. User signs in via Clerk on the Next.js frontend
2. Clerk issues a JWT with `metadata.role` claim
3. Next.js middleware (`proxy.ts`) checks the claim — redirects non-admins away from `/admin/*`
4. API calls from the frontend include `Authorization: Bearer <token>`
5. FastAPI `auth.py` fetches Clerk JWKS (TTL-cached 10 min), verifies the JWT, upserts the user row on first login

**Booking state machine:**
```
pending_confirmation → confirmed → deposit_paid → completed
                    ↘ cancelled
                    ↘ archived
```
Every state transition writes a `BookingEvent` row (audit log).

---

## Production today vs AWS-ready

**Production today:** frontend deployed on Vercel (custom domain `recordedbyrishik.com` does not currently resolve — see note at top), FastAPI backend live on Render (https://recorded-by-rishik-api.onrender.com, `/health` returns ok), PostgreSQL reached via `DATABASE_URL`, Clerk auth, Resend email, Google Calendar sync, and Cloudinary serving gallery/hero images. It is **not** running on AWS today.

**AWS-ready, not AWS-hosted:** the code contains a real Redis cache layer and S3 presigned-upload flow, activated purely by environment variables (`REDIS_URL`, `S3_BUCKET` + AWS credentials). Until those are set against real AWS resources, the cache runs as an in-process fallback and the presign endpoint returns 503. Moving the data layer to RDS + ElastiCache + S3 is a deployment/account step, not a code rewrite — but it is not a pure env-var flip from Render either: ElastiCache is VPC-only and unreachable from Render, so literally running on RDS + S3 + ElastiCache requires compute inside the VPC. See `backend/AWS.md` for the honest options, costs, and teardown.

---

## Known limitations

- **No payment processor.** Deposit/balance are workflow fields only (`deposit_amount`, `balance_paid`); there is no Stripe or other payment integration. Deposits are arranged outside the platform.
- **Pricing has multiple sources of truth.** The booking UI prices from `lib/pricing.ts` constants, booking creation prices from slug-keyed dicts in the backend, and the quote engine prices from DB `pricing_rules`. Admin pricing edits do not change the live booking total yet.
- **Availability/quote APIs are not wired into the booking UI.** `/book` generates slots and quotes locally; `GET /api/v1/availability` (Google freebusy) and `POST /api/v1/quotes` exist but have no frontend caller.
- **S3 presign has no frontend caller yet**, and deliverables are a `gallery_url` (Cloudinary) today.
- **No double-booking conflict check or idempotency keys** on booking creation; the pending-confirmation step is the human gate.
- Alembic has one migration so far and startup also runs `create_all()`.

---

## Local dev setup

### Prerequisites
- Node.js 20+
- Python 3.12+
- A PostgreSQL database and Clerk app (free tiers exist) — see `SECRETS_TODO.md`

### Frontend

```bash
# Install dependencies
npm install

# Create .env.local from example
cp .env.example .env.local
# Fill in Clerk keys and NEXT_PUBLIC_API_URL=http://localhost:8000

# Run dev server
npm run dev
```

### Backend

```bash
cd backend

# Create virtualenv
python -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows

# Install dependencies
pip install -r requirements.txt

# Create .env from example
cp .env.example .env
# Fill in DATABASE_URL, CLERK_SECRET_KEY, CLERK_JWKS_URL (see SECRETS_TODO.md)

# Run migrations and seed pricing rules
alembic upgrade head
python -m app.seed

# Start API
uvicorn app.main:app --reload --port 8000
```

---

## Database schema

Managed via Alembic — the full SQL DDL is in `backend/alembic/versions/`. Key tables:

| Table | Purpose |
|---|---|
| `users` | Clerk-linked users, role: `client` \| `admin` |
| `pricing_rules` | Shoot types, packages, add-ons, modifiers |
| `bookings` | State machine, FK to user + package |
| `booking_addons` | Junction: booking ↔ pricing rule |
| `booking_events` | Immutable audit log for every state change |
| `quotes` | Pre-booking quote snapshots (lead tracking) |
| `messages` | Per-booking message thread |
| `deliverables` | Gallery URL delivery per booking |
| `settings` | KV store for business hours, calendar tokens |

---

## Deployment

See `SECRETS_TODO.md` for step-by-step instructions. Summary:

1. Push repo to GitHub
2. Create a PostgreSQL database → copy `DATABASE_URL`
3. Create Clerk app → copy keys, configure JWKS
4. Deploy backend to Render (root dir: `backend`) → set env vars
5. Deploy frontend to Vercel → set env vars with Render URL as `NEXT_PUBLIC_API_URL`
6. Set yourself as admin in your Postgres SQL editor:
   ```sql
   UPDATE users SET role = 'admin' WHERE email = 'your@email.com';
   ```
7. Log into `/admin/settings` → connect Google Calendar

---

## Project structure

```
.
├── app/                    # Next.js App Router
│   ├── (auth)/             # Clerk sign-in / sign-up pages
│   ├── admin/              # Admin dashboard (protected)
│   ├── book/               # Multi-step booking form
│   ├── dashboard/          # Client portal (protected)
│   ├── gallery/            # Photo galleries by category
│   ├── services/           # Services & pricing page
│   ├── contact/            # Contact form
│   └── ...
├── lib/
│   ├── pricing.ts          # Local pricing constants (mirrors DB seed)
│   └── api.ts              # Typed fetch wrapper for FastAPI
├── backend/
│   ├── app/
│   │   ├── main.py         # FastAPI app, CORS, routers
│   │   ├── auth.py         # Clerk JWT verification, user upsert
│   │   ├── db.py           # Postgres connection, session dep
│   │   ├── models/         # SQLModel table definitions
│   │   ├── schemas/        # Pydantic request/response schemas
│   │   ├── routers/        # public, client, admin route handlers
│   │   ├── services/       # QuoteEngine, CalendarService, EmailService, cache, storage
│   │   └── seed.py         # Default pricing rules
│   ├── tests/              # pytest suite (unit + API integration)
│   ├── alembic/            # Migrations (SQL DDL here for resume)
│   ├── Dockerfile
│   └── render.yaml
├── proxy.ts                 # Clerk route protection (middleware)
├── .env.example
└── SECRETS_TODO.md
```
