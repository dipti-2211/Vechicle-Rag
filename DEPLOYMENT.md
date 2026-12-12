# Deploy Auron on the existing Render free services

The production frontend is `https://auron-vechicle-ai.onrender.com` (including the spelling “vechicle”). The API is `https://auron-backend-un4f.onrender.com`. The release consists of a Supabase schema update, a one-worker Docker web service and a Vite static build. The working five-minute cron continues to GET `/health`.

## 1. Before restarting the current backend

1. In Render, record the live commit, branch, service names, plan, environment variable **names**, build settings and deployment events. Check which services are actually managed by a Blueprint. For manually created services, edit those existing services in place. Importing the YAML as a new Blueprint can create separate services.
2. In backend logs look for `SQLite fallback initialized`, `using SQLite` or `Supabase PostgREST database ready`. Compare document counts, ownership, storage objects and chat counts with the current Supabase project. The old health handler returned zero on errors. Its count alone cannot establish where the data resides.
3. Back up the database using your existing Supabase backup/export workflow. Include the private original files separately. If the only copy of an upload or SQLite database is on the running Render filesystem, preserve/export it **before** a redeploy or restart. Reconcile unmatched records with their owners. This release cannot recover files already lost from an ephemeral instance. Do not run the historical null-user cleanup script during this rollout. [Render filesystem documentation](https://render.com/docs/disks)

## 2. Supabase dashboard

1. Select the existing project. In **SQL Editor**, check for `documents`, `document_chunks`, `conversations`, `messages`, `profiles` and `user_preferences`. On a fresh project, run `backend/supabase_schema.sql`, then `supabase_schema_v2.sql`, then `supabase_schema_v3.sql`. On the existing project, verify the earlier migrations are present and apply only missing migrations. Apply `backend/supabase_schema_v4.sql` before deploying the new backend. It adds the request deduplication table and reserves document/conversation writes for the backend. Existing app reads, profile and preference policies continue to apply. Existing records stay in place.
2. In **Storage**, select or create the **private** bucket `documents`. Match its file limits and permitted content types to the accepted PDF, CSV, XLSX, DOCX and TXT uploads. The backend reads and writes originals using its server credential. Keep the bucket private and check existing Storage policies for broad public access.
3. In **Authentication → Sign In / Providers**, enable Email and the anonymous sign-in option. Retain your email-confirmation policy. A signup with confirmation enabled must complete its email link before a session exists. [Supabase anonymous sign-ins](https://supabase.com/docs/guides/auth/auth-anonymous)
4. In **Authentication → URL Configuration**, set **Site URL** to `https://auron-vechicle-ai.onrender.com`. Add the exact redirect `https://auron-vechicle-ai.onrender.com/dashboard`. For local testing add `http://localhost:5173/dashboard`. [Supabase redirect URLs](https://supabase.com/docs/guides/auth/redirect-urls)
5. In **Authentication → Providers → Google**, copy the provider callback URL shown by Supabase. In Google Cloud's OAuth web client, register it under **Authorized redirect URIs** (normally `https://PROJECT_REF.supabase.co/auth/v1/callback`). Register the frontend origin under **Authorized JavaScript origins**. Set the Google client ID and secret in the Supabase Google provider panel and enable it. The Google client secret belongs in Supabase. [Google provider setup](https://supabase.com/docs/guides/auth/social-sign-in/auth-google)
6. From **Project Settings → API Keys** and the project's **Connect** panel, obtain the project URL, browser publishable/anon key and server secret/service-role key. For asymmetric signing the backend reads the project's public JWKS. For an existing legacy HS256 project, set its JWT signing secret on the backend as well. Retain the existing signing keys.

Run this read-only query to inventory persistence before and after release. Investigate missing source files, missing owner IDs, and discrepancies between ready chunk counts and durable rows before any bulk migration.

```sql
select d.id, d.status, (d.user_id is not null) as has_owner,
       (d.storage_path is not null) as has_storage_reference,
       d.chunk_count as expected_chunks, count(c.id) as durable_chunks
from public.documents d
left join public.document_chunks c on c.document_id = d.id
group by d.id
order by d.id;
```

## 3. Render backend

Open the current **Web Service → Settings**. Select the reviewed release commit, Docker runtime, repository root as the service root, Dockerfile `./backend/Dockerfile`, Docker build context `./backend`, instance **Free**, one instance, health path `/health`. Use the image's default start command. It binds to Render's injected `PORT` with one Uvicorn worker. Keep the existing region. The blueprint requests no disk. Uploads and Chroma under `/app/data` are temporary.

Configure **Environment** as follows.

| Variable | Value |
| --- | --- |
| APP_ENV | production |
| DEBUG | false |
| ALLOW_LOCAL_SQLITE | false |
| ALLOWED_ORIGINS | https://auron-vechicle-ai.onrender.com |
| GEMINI_API_KEY | Existing Google Gemini API key, backend secret |
| GEMINI_LLM_MODEL | gemini-3.1-flash-lite |
| GEMINI_EMBEDDING_MODEL | gemini-embedding-2 |
| GEMINI_EMBEDDING_DIMENSIONS | 3072 |
| TOP_K_RESULTS | 5 |
| SUPABASE_URL | Your existing project's HTTPS URL |
| SUPABASE_SERVICE_ROLE_KEY | Server secret or legacy service-role key for that project |
| SUPABASE_JWT_SECRET | Legacy HS256 signing secret only when the project uses HS256 |
| SUPABASE_STORAGE_BUCKET | documents |
| UPLOAD_DIR | /app/data/uploads |
| CHROMA_PERSIST_DIR | /app/data/chroma |
| CHROMA_COLLECTION_NAME | vehicle_docs (default prefix) |
| CHUNK_SIZE / CHUNK_OVERLAP | Preserve existing settings for interrupted uploads. App defaults are 1500 / 200 characters. The old blueprint set 800 / 200. |
| MAX_CHUNKS_PER_DOC / MAX_FILE_SIZE_MB | 200 / 50 by default. Supabase bucket limits must also allow the file. |

Remove obsolete model overrides. Supabase connectivity uses the Data API and Storage. A direct database URL is unnecessary. Use **Manual Deploy → Deploy latest commit** after selecting the release branch and checking the data inventory. Watch for `supabase_ready`, `model_configuration`, `startup_retry` and `readiness_failed`.

## 4. Render frontend and the verified direct-route failure

On the existing **Static Site**, set **Root Directory** to `frontend`, **Build Command** to `npm ci --include=dev && npm run build`, and **Publish Directory** to `dist` relative to that root. In **Redirects/Rewrites**, add **Source** `/*`, **Destination** `/index.html`, **Action** **Rewrite**. Put it after any intentional narrower rules. Save it on the service serving the exact public hostname. Direct navigation to `/dashboard` returned “Not Found” during this audit. This rule can be applied to the existing static site independently of the backend release. [Render rewrite instructions](https://render.com/docs/redirects-rewrites)

| Build variable | Value |
| --- | --- |
| NODE_VERSION | 22 |
| VITE_API_URL | https://auron-backend-un4f.onrender.com |
| VITE_SITE_URL | https://auron-vechicle-ai.onrender.com |
| VITE_SUPABASE_URL | Same project URL as the backend |
| VITE_SUPABASE_ANON_KEY | Public publishable key or legacy anon key |

Redeploy the static site after editing build variables. Anyone can inspect Vite variables in the downloaded bundle. Keep Gemini, Google OAuth and Supabase server credentials out of this service.

## 5. Model access and existing vectors

Use a trusted environment with the backend configuration. The first command checks metadata access, makes an embedding call, validates vector length and requests a short generation. It consumes project quota. The second inventories owned, ready documents and chunk continuity without generating vectors.

```sh
cd backend
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m scripts.verify_models
python -m scripts.migrate_vectors
```

Legacy collections lack a durable model identifier. The application uses a new Chroma collection keyed by model, dimensions and input format. First access to an owned ready document rebuilds from persistent chunks. Missing embeddings are generated in small batches and checkpointed per chunk in existing metadata. If interrupted, completed checkpoints are reused. A fresh Render filesystem requires local index reconstruction, with compatible checkpoints avoiding document re-embedding. A failed check on an incomplete document requires review of its original and chunk history. Preserve ownerless rows until ownership can be established.

For a planned migration, inspect quota and Supabase database space first. Float32 checkpoints use 16,384 base64 characters per 3072-dimensional vector before database overhead. Run one migration writer during a quiet period. Rerun the same command after interruption. Its local Chroma cache belongs to the machine running it. The durable checkpoints benefit the deployed instance as well.

```sh
python -m scripts.migrate_vectors --apply
```

The repository's selected models are published by Google. A key's project, quota and model entitlement need a live test. [Generation model](https://ai.google.dev/gemini-api/docs/models/gemini-3.1-flash-lite) · [Embedding format and dimensions](https://ai.google.dev/gemini-api/docs/embeddings)

## 6. Verify the deployed commit

```sh
api=https://auron-backend-un4f.onrender.com
site=https://auron-vechicle-ai.onrender.com
curl -fsS "$api/ping" | jq -e '.status == "alive"'
curl -fsS "$api/health" | jq -e '.status == "healthy" and .environment == "production"'
curl -fsS "$site/dashboard" | grep 'id="root"'
curl -fsS "$site/login" | grep 'id="root"'
curl -si "$api/api/documents" | head -n 12
curl -si -X OPTIONS "$api/api/chat/stream" -H "Origin: $site" \
  -H 'Access-Control-Request-Method: POST' \
  -H 'Access-Control-Request-Headers: authorization,content-type'
```

Expect 401 from the anonymous API request once ready, the exact frontend origin on the preflight, and an `X-Request-ID` on application responses. A JSON readiness failure gives 503. Health checks do a database read after the startup schema and bucket probes. They make no paid generation calls. A successful health check alone cannot certify Gemini availability.

In a fresh browser profile, open the site with the backend origin blocked. Verify the heading, navigation and CTAs, then unblock it and observe the connection notice clear. Sign in with email, log out, and complete Google consent from a fresh profile through `/dashboard`. Upload a small unique manual with a known fact, wait for **ready**, ask for that fact and verify the cited filename, streamed text and saved history after reload. With a second user verify the first user's document, conversation, export and rating are inaccessible. Refresh an anonymous account and confirm its workspace is fresh. After validating backups and durable checkpoints, repeat retrieval after a controlled restart. Inspect request IDs, sanitized timing events, Gemini quota and Render memory metrics on a representative upload. Check the existing cron receives the expected JSON. Record the deployed commit and results.

## Local checks and publishing the changes

From the repository root:

```sh
(cd frontend && npm ci && npm run lint && npm run build)
(cd backend && .venv/bin/python -m unittest -v test_vector_store)
(cd backend && .venv/bin/python -c 'from test_parser import test_parser; from test_chunker import test_chunker; test_parser(); test_chunker()')
```

For interactive local testing copy each example to its own directory's `.env`. Start `uvicorn app.main:app --port 8000` from `backend` and `npm run dev` from `frontend`. Local SQLite requires both development mode and explicit opt-in. Protected local routes still need a valid user token.

To review the release from a clean checkout, use the reliability branch.

```sh
git clone --branch reliability-audit https://github.com/dipti-2211/Vechicle-Rag.git
cd Vechicle-Rag
git diff --stat origin/main...HEAD
```

Review and merge the branch, then deploy in the dashboard order above. To roll back a code release, redeploy the prior compatible commit using the recorded environment and retained data. Recheck routing, authorization and persistence before serving traffic. The original code has the fallback and authorization issues described in the audit.
