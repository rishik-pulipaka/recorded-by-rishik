# AWS: what is true today, and what "running on AWS" would actually take

Plain version first: **this app is not running on AWS today.** Production is
Vercel (frontend) + Render (FastAPI backend) + PostgreSQL via `DATABASE_URL`,
with Cloudinary serving gallery images. The code is AWS-*ready*: a real Redis
cache layer (`app/services/cache.py`) and S3 presigned uploads
(`app/services/storage.py`) exist and activate from environment variables.
Until those variables point at real AWS resources, the cache is an
in-process fallback and `POST /api/v1/admin/uploads/presign` returns 503.

## The networking facts that decide everything

| Piece | Reachable from Render? | Why |
| --- | --- | --- |
| S3 | Yes | S3 is a public AWS API endpoint. Presigned PUT/GET works from Render with `S3_BUCKET` + IAM credentials. |
| RDS (PostgreSQL) | Only with public access | An RDS instance is in a VPC. From Render it needs "Publicly accessible" turned on, a security group allowing Render's egress, and TLS (`sslmode=require`). That works, but the database then has a public endpoint, so credentials and TLS are the only fence. |
| ElastiCache (Redis/Valkey) | **No** | ElastiCache nodes only have private VPC addresses. There is no public endpoint option. A backend running on Render cannot connect to ElastiCache at all, no matter what `REDIS_URL` says. |

So the sentence "running on AWS with RDS, S3, and Redis caching through
ElastiCache" is only literally true if the **compute also moves into the
VPC** (EC2, ECS/Fargate, Elastic Beanstalk, etc. in the same VPC as
ElastiCache and RDS). Setting three env vars on Render cannot make it true.

## Option A — cheapest honest partial move (S3 + RDS from Render)

- Create the S3 bucket (block public access ON; everything is presigned),
  an IAM user/policy scoped to `s3:PutObject`/`s3:GetObject` on
  `deliverables/*` only, and set `S3_BUCKET`, `AWS_ACCESS_KEY_ID`,
  `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION` on Render. Presign stops
  returning 503 immediately.
- Optionally move Postgres to RDS with public access + TLS and point
  `DATABASE_URL` at it (dump/restore with `pg_dump`/`pg_restore`, then
  `alembic upgrade head`).
- Redis stays the in-process fallback, or use a hosted Redis with a public
  endpoint (e.g. Upstash) via `REDIS_URL`.
- Cost: roughly $0 while AWS credits last (S3 at this scale is cents;
  a small RDS instance is the only real line item).
- Honest wording for this tier: "S3 presigned uploads and RDS Postgres,
  Redis caching layer with in-process/hosted fallback." **Do not say
  ElastiCache** — it is not in this picture.

## Option B — literal "running on AWS (RDS, S3, ElastiCache)"

Move the backend compute into the VPC so all three data services are
private-network neighbors:

- Compute: EC2 `t4g.micro` (~$6/mo + ~$3.65/mo for a public IPv4 address)
  or ECS Fargate for the existing Docker image.
- ElastiCache: `cache.t4g.micro`, ~$11.68/mo for Redis OSS or ~$9.34/mo
  for Valkey. Set `REDIS_URL` to the cluster endpoint from inside the VPC.
- RDS: `db.t4g.micro` PostgreSQL, ~$14-16/mo, private (no public access),
  security group allowing only the compute's security group.
- S3 as in Option A (IAM role on the compute instead of access keys,
  if on EC2/ECS).
- Total list price: roughly **$26-28/mo** before credits. Prices are
  approximate list figures; check the AWS pricing pages for the chosen
  region before committing.

Free-tier reality in 2026: new AWS accounts get **$100 in credits at
signup plus up to $100 more for completing starter tasks**, expiring in
6 months — not the old 12-months-free RDS/ElastiCache/EC2 allowances.
Budget as if the ~$26-28/mo is real money once credits run out.

## Cutover checklist (either option)

1. S3: bucket + block public access + scoped IAM, set the four env vars,
   verify as admin that presign returns a URL instead of 503.
2. Database: dump current Postgres, restore into RDS, point
   `DATABASE_URL` at RDS (TLS on), run `alembic upgrade head`, verify
   `GET /health` and `GET /api/v1/pricing`.
3. Cache: Option A — leave `REDIS_URL` unset (in-process) or set a hosted
   Redis URL. Option B — set `REDIS_URL` to the ElastiCache endpoint from
   compute inside the VPC; pricing/availability caches pick it up on the
   next request.
4. Run the test suite before and after: `pip install -r requirements-dev.txt && pytest`.

## Teardown (so a demo setup does not bill forever)

- **RDS**: stopping an instance only pauses it — AWS auto-restarts it
  after 7 days and billing resumes. To actually stop paying, delete the
  instance (take a final snapshot first if the data matters; snapshots
  bill per GB-month).
- **ElastiCache**: there is no pause/stop. Delete the cluster to stop
  billing.
- **S3**: empty the bucket (including versions/delete markers if
  versioning is on), then delete the bucket.
- **Compute**: terminate the EC2 instance / delete the Fargate service,
  and release any Elastic IP (an unattached EIP bills hourly).
- **IAM**: delete the access keys created for Render, then the IAM user.
- Verify in Billing → Cost Explorer a day later that charges flatlined.
