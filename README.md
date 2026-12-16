# Scooobi Django backend

The Next.js frontend uses this API for health checks and session based account authentication.

## Local setup

Copy `.env.example` to `.env` before running Django. Keep `.env` private; it contains the local Django secret and database connection settings.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

Start the frontend separately from `sp` with `npm run dev`. Use `http://localhost:3000` for the frontend; Django allows that origin by default. The frontend API base defaults to `http://localhost:8000/api`; copy `sp/.env.example` to `sp/.env.local` and edit `NEXT_PUBLIC_API_URL` to change it.

The Django admin is at `http://localhost:8000/admin/`. The API health endpoint is `http://localhost:8000/api/health/`.

## Production PostgreSQL

The backend supports PostgreSQL through the `DJANGO_DB_*` variables in `.env.example`. For production, set `DJANGO_DB_ENGINE=django.db.backends.postgresql`, then provide the database name, user, password, host, and port (`5432` by default). Keep the SQLite values for local development. Install the PostgreSQL driver with `python -m pip install -r requirements.txt` before running migrations.

## Free test deployment

The `render.yaml` Blueprint configures a free Render web service and a free Render PostgreSQL database in Virginia. Render's free Postgres expires after 30 days, so export any test data before then. The free Render filesystem is ephemeral, so uploaded audio, images, identity documents, and podcast media are not durable and may disappear after a restart or redeploy. Do not use this configuration for production or upload real identity documents.

Authentication endpoints are `GET /api/auth/csrf/`, `GET /api/auth/me/`, `POST /api/auth/login/`, `POST /api/auth/register/`, `POST /api/auth/profile/`, and `POST /api/auth/logout/`. The custom admin also uses `POST /api/auth/admin/login/`, `GET /api/auth/admin/me/`, and `POST /api/auth/admin/logout/`; access is limited to the configured `DJANGO_SUPERADMIN_EMAIL`, and admin sessions expire when the browser closes. Endpoints use Django sessions and CSRF protection. `FRONTEND_ORIGINS` is a comma separated list of allowed frontend origins.

## Listener catalog

`GET /api/listener/catalog/` returns approved, published Creator Studio releases with their artist profile, recent unique listeners, song and album credits, and lyrics. Admin review and takedown status determine whether a release is visible. Signed-in listeners can follow or unfollow an active creator with `POST /api/listener/artists/<creator_id>/follow/` and `{"following": true|false}`; follow counts and relationships are stored in Django.

## Podcast publishing

Creators manage shows and audio episodes in `/studio/podcasts`. A show is submitted for review with its title, description, category, language, explicit-content flag, and cover art. Once approved, each episode is submitted separately with its description, runtime, release date, and audio file. Draft, pending, and rejected items remain private; the listener catalog only returns approved shows that have at least one approved episode, and approved episodes from active creators. Admins review submissions in Admin → Approvals → Podcasts.

The workflow follows the distinction in [Spotify's show-distribution guidance](https://support.spotify.com/us/creators/article/getting-your-show-on-spotify/) between shows hosted directly on a platform and shows distributed by an external host. It also uses Apple Podcasts' published RSS requirements as a quality reference: podcast artwork and at least one episode are required for directory submission ([Apple requirements](https://podcasters.apple.com/support/823-podcast-requirements)). Scooobi-hosted audio is published only to Scooobi after internal review; external RSS submission to Spotify, Apple Podcasts, or other directories is not part of this workflow.

## Account and admin data

The admin account list is served by `GET /api/admin/users/`; account detail and active/disabled status updates use the related `/api/admin/users/<id>/` endpoints. Responses never include password hashes. Password changes use Django's built in user administration, which is restricted to the configured superadmin. New platform models should be registered in Django admin, and custom admin API endpoints must use `admin_session_required` so new system data remains manageable from the admin panel.
