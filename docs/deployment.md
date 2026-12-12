# Cloud deployment

The demo deploys as two services from one repository:

- Cloudflare Pages builds `apps/web`.
- Railway runs the self-contained FastAPI service using `Dockerfile.api`.
- Extraction is scheduled as an in-process background task after submission.

The demo runtime keeps extraction and generation jobs in memory. It has no
Supabase/PostgreSQL dependency, and its jobs disappear whenever Railway restarts
or redeploys. Restore a durable adapter before using this with customer data.

## Near-free hosting (December 2026)

Checked 12 December 2026 against the providers' own pages. Prices and limits
change, so check them again before relying on them.

### Where things stand

GitHub's deployment history shows the Pages site last deployed on 4 September
2026. The Railway API deployed from 3 August and its deployments went inactive
on 3 September, 30 days later, which matches the end of Railway's 30-day trial.
So the web app most likely still loads but calls an API that is stopped.

### Recommended setup

| Part | Host and plan | Cost | Limits that matter here |
| --- | --- | --- | --- |
| Web app | Cloudflare Pages, Free | $0 | 500 builds a month, 1 build at a time, 20,000 files, 25 MiB per file |
| API | Railway, Free plan | $0 while usage stays within the $5 monthly credit | 1 project, up to 3 services, 0.5 GB RAM and 1 vCPU per service, sleeps after 5 to 10 minutes without outbound traffic, no card needed |
| Analysis | DeepSeek API | Pay per token | Key is set on Railway only |

Both hosts sign in with GitHub and need no card.

### What the API needs from a host

- One container built from `Dockerfile.api`: Python 3.12, Node 22 for the
  PowerPoint renderer, and Tesseract for English OCR.
- Exactly one replica. Jobs live in process memory, and extraction and
  generation run as in-process background tasks, so the browser polls the same
  instance.
- Uploads up to 25 MB and 200 pages. Native extraction has a 30-second
  wall-clock limit (`ExtractionLimits.timeout_seconds`), so CPU speed matters as
  much as memory.
- Outbound HTTPS to the model provider, with calls of up to 90 seconds.

Free-plan risks: 0.5 GB may not hold the longest 200-page reports, and jobs
disappear when the service sleeps or redeploys, so download each deck straight
away. If long reports fail on memory or time, Railway Hobby costs $5 a month,
includes $5 of usage, and lets the service use 1 to 2 GB.

### Railway settings without the config file

Railway stops reading `railway.toml` and `railway.json` on 1 January 2027, and
new services can no longer opt into them. Set these in the Railway dashboard
instead, which works before and after that date:

| Setting | Value |
| --- | --- |
| Source | `thelonelymars225/financialSlidesGenerator`, branch `dev`, root `/` |
| Variable `RAILWAY_DOCKERFILE_PATH` | `Dockerfile.api` |
| Healthcheck path | `/health/live`, timeout 120 seconds |
| Restart policy | On failure |
| Replicas | 1 |

If the existing service's config file path is `/deploy/railway-api.toml`, clear
it after the dashboard settings above are saved. Keep the file in git until no
service points at it.

### API variables

Set these on the Railway service. Never commit real values.

```dotenv
APP_ENV=production
FINANCIAL_SLIDES_STORE=memory
FINANCIAL_SLIDES_SOURCE_RETENTION_HOURS=24
FINANCIAL_SLIDES_ARTIFACT_RETENTION_HOURS=24
CORS_ALLOWED_ORIGINS=https://financial-slides-generator.pages.dev
RAILWAY_DOCKERFILE_PATH=Dockerfile.api
MODEL_PROVIDER=deepseek
MODEL_API_KEY=<set in Railway only>
MODEL_NAME=deepseek-v4-flash
MODEL_DATA_RETENTION_DISABLED=true
MODEL_TIMEOUT_SECONDS=90
MODEL_MAX_OUTPUT_TOKENS=8192
```

Set `MODEL_DATA_RETENTION_DISABLED=true` only after confirming the provider's
retention terms; use only public or synthetic documents until then. Leave
`DATABASE_URL`, `SUPABASE_URL` and `SUPABASE_SECRET_KEY` unset.

### Web app variables

The Pages workflow already holds the `CLOUDFLARE_ACCOUNT_ID` and
`CLOUDFLARE_API_TOKEN` secrets. If Railway gives the API a domain other than
`financialslidesgenerator-production.up.railway.app`, add the repository
variable `API_BASE_URL` with the new `https://` origin and run the
"Deploy Cloudflare Pages" workflow again. No code change is needed.

### Owner steps

1. In Railway, move the account to the Free plan, then open the stopped project
   or create one from the GitHub repository.
2. Apply the dashboard settings and API variables above, and add the model key.
3. Generate a public domain under Networking, and set `API_BASE_URL` on GitHub
   if it changed.
4. Deploy, then run the smoke test below.

### Alternatives checked

- Google Cloud Run: more headroom for the free tier (240,000 vCPU-seconds and
  450,000 GiB-seconds a month on instance-based billing), but it needs a Google
  Cloud billing account and more setup. Use 1 vCPU, 2 GiB, minimum instances
  0, maximum instances 1, and instance-based billing (no CPU throttling) so
  background jobs keep running after the response.
- Render Free: 512 MB with a small CPU share and a 15-minute spin-down; the
  CPU share puts long reports at risk of the 30-second extraction limit.
- Hugging Face Spaces: Docker Spaces now need the $9 a month PRO plan.
- Koyeb: no free compute instance is listed.

## Railway

Create one Railway service sourced from this GitHub repository and the release
branch. Leave the root directory at `/` because the
Python packages and Node presentation packages share root lockfiles.

| Service | Config file | Public domain |
| --- | --- | --- |
| `financial-slides-api` | `/deploy/railway-api.toml` | Generate one |
Do not set `DATABASE_URL`, `SUPABASE_URL`, or `SUPABASE_SECRET_KEY` for this
runtime. Remove `FINANCIAL_SLIDES_STORE`, or set it to `memory` explicitly.

```dotenv
APP_ENV=production
FINANCIAL_SLIDES_STORE=memory
FINANCIAL_SLIDES_SOURCE_RETENTION_HOURS=24
FINANCIAL_SLIDES_ARTIFACT_RETENTION_HOURS=24
```

Set the hosted-model variables on the API service:

```dotenv
MODEL_PROVIDER=deepseek
MODEL_API_KEY=<server-only provider key>
MODEL_NAME=deepseek-v4-flash
MODEL_DATA_RETENTION_DISABLED=true
MODEL_TIMEOUT_SECONDS=90
MODEL_MAX_OUTPUT_TOKENS=8192
```

Production fails readiness and does not generate a deterministic fixture deck when
the hosted provider is missing or unavailable. `GET /health` reports the configured
provider, model, and `analysis_ready` state without exposing credentials.

The separate Railway worker service and Supabase variables are intentionally
unused in this demo profile.

## Cloudflare Pages

Create one Pages project from the same repository with these build settings:

| Setting | Value |
| --- | --- |
| Root directory | `/` |
| Build command | `corepack enable && pnpm install --frozen-lockfile && pnpm --filter @financial-slides/web build` |
| Build output directory | `apps/web/dist` |
| Node version | `.node-version` |
| Build variable | `VITE_API_BASE_URL=https://<api-domain>.up.railway.app` |

After Cloudflare assigns the Pages domain, set the API service variable
`CORS_ALLOWED_ORIGINS` to that exact `https://...pages.dev` origin. Add the
custom domain later as a second comma-separated origin.

For an initial private demo, deploy `dev`. Before a customer-facing release,
promote the tested commit to `main`, add authentication-derived owner IDs, and
persist generation jobs and presentation artifacts outside API process memory.

## Smoke test

1. Confirm `GET https://<api-domain>/health` returns HTTP 200.
2. Open the Pages URL and submit safe pasted text.
3. Confirm the in-process worker changes the extraction job from queued to succeeded.
4. Generate and download a PowerPoint file.
5. Delete the test source and generated artifact.
