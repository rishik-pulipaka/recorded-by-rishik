# AWS: what is true today, and what "running on AWS" would actually take

Plain version first: **this app is not running on AWS today.** Production is
Vercel (frontend) + Render (FastAPI backend) + PostgreSQL via `DATABASE_URL`,
with Cloudinary serving site gallery images. No S3 bucket, RDS instance,
ElastiCache cluster or Redis is claimed to exist. Nothing below has been
provisioned.

The branch `feat/resume-truth-coding` (not yet in production) makes the code
AWS-*capable*. Everything activates from environment variables:

| Capability | Env | Behavior when unset |
| --- | --- | --- |
| Redis cache (`app/services/cache.py`): `GET /pricing` 300s, `GET /availability` 120s | `REDIS_URL` | In-process TTL cache (per process, not shared); Redis failures degrade to a cache miss, never a failed request |
| S3 deliverables (`app/services/storage.py`, `app/services/deliverables.py`) | `S3_BUCKET` + standard AWS credentials/region | Presign, completion and download endpoints return **503** |

S3 flow (all bytes go browser ↔ S3; the API only signs and verifies):

1. Admin UI → `POST /api/v1/admin/uploads/presign` (booking id, filename,
   content type, size). The API returns a presigned **PUT** URL (900s) plus the
   headers to send. The object key is always
   `deliverables/{booking_id}/{uuid}/{safe_filename}`. Allowed types: images,
   video, PDF, ZIP; max 2 GB. The signature binds `Content-Type`,
   `Content-Length` and an `x-amz-meta-booking-id` header (SigV4).
2. Browser PUTs the file straight to S3 with the returned headers.
3. Admin UI → `POST /api/v1/admin/bookings/{id}/deliverables/complete`. The API
   calls `HeadObject` and only records the deliverable if the object exists and
   size, content type and booking tag match.
4. Client (own booking only) and admin download with
   `GET .../deliverables/download`, which returns a short-lived (3600s)
   presigned **GET** URL.
5. `gallery_url` deliverables (external link) still work and are unaffected.

Known limitation: replacing a booking's S3 file updates the database but does
**not** delete the previous object (orphaned). Optional cleanup is an S3
lifecycle rule or a manual sweep; there is no cleanup code.

## The networking facts that decide everything

| Piece | Reachable from Render? | Why |
| --- | --- | --- |
| S3 | Yes | S3 is a public AWS API endpoint. Presigned PUT/GET and `HeadObject` work from Render with `S3_BUCKET` + IAM credentials. |
| RDS (PostgreSQL) | Only with public access | An RDS instance is in a VPC. From Render it needs "Publicly accessible" turned on, a security group allowing Render's egress, and TLS (`sslmode=require`). That works, but the database then has a public endpoint, so credentials and TLS are the only fence. |
| ElastiCache (Redis/Valkey) | **No** | ElastiCache nodes only have private VPC addresses. There is no public endpoint option. A backend running on Render cannot connect to ElastiCache at all, no matter what `REDIS_URL` says. |

So the sentence "running on AWS with RDS, S3, and Redis caching through
ElastiCache" is only literally true if the **compute also moves into the
VPC** (EC2, ECS/Fargate, Elastic Beanstalk, etc. in the same VPC as
ElastiCache and RDS). Setting env vars on Render cannot make it true.

## Option A — cheapest honest partial move (S3 + RDS from Render)

- S3 bucket and IAM user per the checklist below; set `S3_BUCKET`,
  `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION` on
  Render. The S3 endpoints stop returning 503 once the backend is redeployed
  with them.
- Optionally move Postgres to RDS with public access + TLS and point
  `DATABASE_URL` at it (dump/restore with `pg_dump`/`pg_restore`, then
  `alembic upgrade head` and `python -m app.seed`).
- Redis stays the in-process fallback, or use a hosted Redis with a public
  endpoint (e.g. Upstash) via `REDIS_URL`.
- Cost (estimate; **check current AWS pricing for your region**): roughly $0
  while AWS credits last (S3 at this scale is cents; a small RDS instance is
  the only real line item).
- Honest wording for this tier: "S3 presigned deliverable uploads and RDS
  Postgres, Redis caching layer with in-process/hosted fallback." **Do not say
  ElastiCache** — it is not in this picture.

## Option B — literal "running on AWS (RDS, S3, ElastiCache)"

Move the backend compute into the VPC so all three data services are
private-network neighbors:

- Compute: EC2 `t4g.micro` (~$6/mo + ~$3.65/mo for a public IPv4 address)
  or ECS Fargate for the existing Docker image.
- ElastiCache: `cache.t4g.micro`, ~$11.68/mo for Redis OSS or ~$9.34/mo
  for Valkey. Set `REDIS_URL` to the cluster endpoint from inside the VPC
  (use `rediss://` if in-transit encryption is enabled).
- RDS: `db.t4g.micro` PostgreSQL, ~$14-16/mo, private (no public access),
  security group allowing only the compute's security group.
- S3 as in Option A (IAM role on the compute instead of access keys,
  if on EC2/ECS; boto3 picks it up automatically).
- Total list price: roughly **$26-28/mo** before credits. These are
  approximate list-price **estimates**; check the AWS pricing pages for the
  chosen region before committing.

Free-tier reality in 2026 (also verify against AWS's current terms): new AWS
accounts get **$100 in credits at signup plus up to $100 more for completing
starter tasks**, expiring in 6 months — not the old 12-months-free
RDS/ElastiCache/EC2 allowances. Budget as if the ~$26-28/mo is real money once
credits run out.

## Manual S3 setup checklist

Nothing here is automated by the repo. Do it in the AWS console/CLI, then set
the env vars.

1. **Bucket:** create a private bucket in the same region you will set in
   `AWS_DEFAULT_REGION`. Turn **Block all public access** ON. Do not add a
   public bucket policy or public ACLs; all access is via presigned URLs.
2. **Encryption/versioning (recommended):** default encryption (SSE-S3 is
   fine); versioning optional (if on, deleting the bucket later needs version
   cleanup, see Teardown).
3. **IAM least privilege:** a dedicated IAM user (or role on AWS compute) with
   only the following, scoped to the bucket's `deliverables/*` prefix:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": ["s3:PutObject", "s3:GetObject"],
         "Resource": "arn:aws:s3:::<BUCKET_NAME>/deliverables/*"
       }
     ]
   }
   ```

   `HeadObject` is authorized by `s3:GetObject`, so no separate action is
   needed. If you also want a missing object to return a clean 404 (instead of
   403) from `HeadObject`, additionally allow `s3:ListBucket` on
   `arn:aws:s3:::<BUCKET_NAME>` (optionally with a `s3:prefix` condition of
   `deliverables/*`); without it S3 reports a missing key as access denied and
   the API surfaces a storage error instead of "object not found". Do not grant
   `s3:DeleteObject`, `s3:*` or bucket-wide access; the app never deletes
   objects.
4. **CORS** on the bucket, because the browser PUTs/GETs directly. Replace the
   origin with the real frontend origin (the Vercel URL, and any custom domain
   once it resolves). Add a second entry or origin for local dev only if you
   test uploads locally:

   ```json
   [
     {
       "AllowedOrigins": ["https://<your-frontend-origin>"],
       "AllowedMethods": ["PUT", "GET", "HEAD"],
       "AllowedHeaders": ["Content-Type", "Content-Length", "x-amz-meta-booking-id"],
       "ExposeHeaders": ["ETag"],
       "MaxAgeSeconds": 3000
     }
   ]
   ```

   The browser must send exactly the headers returned by the presign response
   (`Content-Type` and `x-amz-meta-booking-id`; the browser adds
   `Content-Length` itself). `ETag` exposure is optional.
5. **Env on the backend host (Render):** `S3_BUCKET`, `AWS_ACCESS_KEY_ID`,
   `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`. Redeploy/restart.
6. **Optional lifecycle rules:** expire old noncurrent versions, abort
   incomplete multipart uploads, and (if you accept the risk) expire objects
   under `deliverables/` that no longer correspond to a deliverable. The app
   will not do this for you.

### S3 verification

As admin, with a test booking:

- [ ] `POST /api/v1/admin/uploads/presign` returns `upload_url`, `key`
  (`deliverables/<booking>/<uuid>/<name>`) and `headers` — not 503.
- [ ] Browser PUT of a small file from the real frontend origin succeeds with no
  CORS error (check the Network tab), sending the returned headers.
- [ ] `POST .../deliverables/complete` returns 201; a second identical call
  returns 200 (idempotent); a wrong size/content type returns 409.
- [ ] Admin and the owning client can download via
  `GET .../deliverables/download`; another client gets 403.
- [ ] Opening the bucket URL of the object directly (no signature) is denied.
- [ ] A `deliverable_uploaded` event appears on the booking's event log.

## Manual Redis setup

- Set `REDIS_URL` to a hosted Redis the backend can reach (for Render, a
  public-endpoint host such as Upstash/Redis Cloud, or Render's own Redis; use
  `rediss://` for TLS). ElastiCache only works with compute inside its VPC
  (Option B).
- Unset or unreachable → the cache silently uses an in-process store
  (per-process; retries Redis at most every 30 seconds). Requests still work.
- Pricing key `pricing:active` (TTL 300s) is deleted on admin pricing writes
  and by `python -m app.seed`. Availability keys (`availability:*`, TTL 120s)
  are cleared by prefix on booking create/confirm/cancel/delete, business-hours
  changes and Google Calendar connect (start and OAuth callback).
- Verify: `GET /api/v1/pricing` twice, change a price in `/admin/pricing`, and
  confirm the next `GET /api/v1/pricing` shows the new price immediately; with
  Redis, check `pricing:active` exists with a TTL (`TTL pricing:active`).

## Cutover checklist (either option)

Order matters; see `DEPLOY.md` for the full rollout of this branch.

1. Database (only if moving to RDS): dump current Postgres, restore into RDS,
   point `DATABASE_URL` at it (TLS on). Then, **before the new backend
   serves traffic**: `alembic upgrade head`, then `python -m app.seed`.
   Verify `GET /health` and `GET /api/v1/pricing`.
2. S3: bucket + Block Public Access + scoped IAM + CORS (checklist above), set
   the four env vars, run the S3 verification list.
3. Cache: Option A — leave `REDIS_URL` unset (in-process) or set a hosted
   Redis URL. Option B — set `REDIS_URL` to the ElastiCache endpoint from
   compute inside the VPC; caches pick it up on the next request after a
   restart.
4. Run the test suite before and after:
   `pip install -r requirements-dev.txt && pytest` (268 passed on this
   branch). Tests use moto/fakeredis; they do not touch real AWS.
5. Postgres-specific behavior (advisory lock, `booking_events` trigger,
   migration `002`) should be smoke-tested on the real database during this
   rollout; the checklist is in `DEPLOY.md` section 4a.

## Teardown (so a demo setup does not bill forever)

- **RDS**: stopping an instance only pauses it — AWS auto-restarts it
  after 7 days and billing resumes. To actually stop paying, delete the
  instance (take a final snapshot first if the data matters; snapshots
  bill per GB-month).
- **ElastiCache**: there is no pause/stop. Delete the cluster to stop
  billing.
- **S3**: empty the bucket (including versions/delete markers if
  versioning is on), then delete the bucket. Remember deliverable files
  live only here once uploaded; back up anything a client still needs first.
- **Compute**: terminate the EC2 instance / delete the Fargate service,
  and release any Elastic IP (an unattached EIP bills hourly).
- **IAM**: delete the access keys created for Render, then the IAM user.
- If S3 is removed while deliverable rows still point at it, downloads return
  404/503 for those bookings; `gallery_url` deliverables are unaffected.
- Verify in Billing → Cost Explorer a day later that charges flatlined.
