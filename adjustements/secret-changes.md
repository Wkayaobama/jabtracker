## Changes needed for secret changes:
backend/app/config.py	Line 27 adds apify_token, with the alias AliasChoices("APIFY_TOKEN", "APIFY_API_KEY").
backend/app/routes/apify_scraper.py	resolve_apify_token(db) (line 115) reads settings first, then db.secrets (line 126). run_apify_scrape(..., max_items) (line 141) sets actor_input["maxItems"] (line 158).
backend/app/routes/scraper.py	ApifyRunRequest has only max_items (line 374). GET /apify-status is at line 400. The background task is called with body.max_items (line 444).
backend/app/routes/secrets.py	New file. It has Fernet encryption (line 21) and the CRUD routes under /api/secrets, including /{name}/value.
backend/app/routes/admin.py	New file. POST /revoke-keys (line 27) clears the session keys and anything matching github (lines 49–54).
backend/app/main.py	Imports admin and secrets (line 10). Registers both routers (lines 71–72). Creates a unique index on variable_name (line 34).

## Changes needed for frontend:
frontend/src/pages/TargetsPage.tsx	It does the following:<br>- The Revoke All Keys button, confirmation and result banner are at lines 261–481. The handler posts to /api/admin/revoke-keys (line 343).<br>- The Max items state defaults to '50' (line 133).<br>- The panel calls /api/scraper/apify-status (line 142).<br>- The payload sends only max_items (line 359).<br>- Line 61 deletes the old hr_scout_apify_token from localStorage.
frontend/src/pages/SecretsPage.tsx	New file. It calls /api/secrets (lines 209, 231), the DELETE route (line 249) and /value (line 67).
frontend/src/App.tsx	Adds the 'secrets' tab type (line 13), the nav entry (line 22), the header text (line 32) and the render (line 97).

##Testing

For Testing: needs to be run or type-checked. That includes the backend start-up and the TypeScript build.