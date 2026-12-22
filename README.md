Create a Virtual environment n the Root folder:

python -m env myenv 

and activate it

myenv\Scripts\activate

Inside the Env run the Run :
python manage.py runserver

You will see the App in localhost:8000 but Only for DataLyzer Tenant Due to SSO and Mail sending Via MS Graph!


## Sign-in: Datalyzer Portal SSO

Sailor has no login page of its own. Users enter only through the Datalyzer Portal
(Microsoft Entra ID sign-in + access check). Settings live in `.env` — see `.env.example`:

| Variable | Example | Purpose |
|---|---|---|
| `PORTAL_URL` | `https://portal.datalyzerint.com` | Token issuer, JWKS host, authorize/"All apps" target |
| `PORTAL_APP_ID` | `sailor` | Token audience and `app=` on the authorize URL |
| `APP_URL` | `https://sailor.datalyzerint.com` | Allowed `Origin` for POST/PUT/PATCH/DELETE |
| `SESSION_IDLE_TIMEOUT_MINUTES` | `60` | Sliding idle timeout of Sailor's session |
| `SESSION_ABSOLUTE_TIMEOUT_HOURS` | `8` | Hard cap; then a silent trip through the portal |

How it works:

- `GET /sso?token=<JWT>&returnTo=<path>` — the server verifies the portal token (RS256,
  JWKS at `{PORTAL_URL}/.well-known/jwks.json`, `iss`/`aud`/`exp`, single-use `jti`
  stored in `used_portal_tokens`), maps the user, starts Sailor's own DB-backed session
  (host-only HttpOnly cookie) and redirects to `returnTo` (paths inside Sailor only).
- No session → pages bounce silently through `{PORTAL_URL}/sso/authorize?app=…&returnTo=…`
  and land back on the same page; API/HTMX/fetch calls get `401` JSON and the page bounces.
  3 bounces within 2 minutes in a tab → "Sign-in link expired or invalid" page (no loops).
- Access and roles are Sailor's own: the email must be active in **Allowed logins**
  (Django admin), which also sets the role. Others see "No access in this app".
- Logout ends only the Sailor session and goes to the portal. While the portal session is
  active, opening Sailor signs you in again; sign out in the portal to leave everything.
- Microsoft (MSAL) is used only after a portal sign-in, to link the user's mailbox for
  Graph `Mail.Send` (silently, `prompt=none`; otherwise a "Connect Outlook" banner).

Run the tests (needs the Postgres from `docker compose up -d db`):

    python manage.py test apps.core.tests
