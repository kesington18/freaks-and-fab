# Freaks & Fab POS (web app)

React + TypeScript + Vite + Tailwind + Dexie (IndexedDB) + html5-qrcode, installable as a PWA.
One app, two roles: the login decides whether you see the **cashier till** or the **owner screens**.

## Run it (development)

```bat
cd web
npm install
npm run dev                 (http://localhost:5173; /api is proxied to http://localhost:8000)
```
Start the API first (`uvicorn app.main:app --reload` in the repo root). The browser camera works on `localhost`; on a real tablet it needs **https**.

## Check it

```bat
npm run typecheck
npm test                    (offline queue, money, API client)
npm run build               (type-check + production build + service worker)
```
Live check against a running API on a throw-away database:
`LIVE_API=1 VITE_API_URL=http://127.0.0.1:8765/api/v1 OWNER_PIN=.. STAFF_PIN=.. npx vitest run e2e`

## How offline works
- A finished sale is written to IndexedDB **first**; only then does the screen say "Saved". It survives the tablet switching off.
- Scanning uses the pack list cached on the tablet (refreshed every minute while online), so it works with no internet.
- Each sale belongs to the cashier who made it and is only sent when that cashier is signed in.
- Sending retries when the network returns and on a back-off timer. Duplicates are impossible: every sale has a unique id.
- Shift close is blocked while sales are still waiting to be sent.
- Sign-in, opening a shift, adding a delivery app and all owner screens need the internet.

## Going live (one site, one deploy)
- `npm run build`, then the API serves `web/dist` itself (`WEB_DIST_DIR`, default `web/dist`), so the app and the API share one address and the session cookie (`HttpOnly`, `SameSite=Strict`) just works. Use https.
- The root `Dockerfile` does the build and runs the API (not yet tried on a real host).
- Set `ENVIRONMENT=production`, `CORS_ALLOWED_ORIGINS=https://your-address`, and run **one** uvicorn worker (the owner's live feed is in-process).
- Splitting the app (e.g. Vercel) and the API onto different hosts only works if both sit under one domain you own (`app.x.ng` + `api.x.ng`); on `vercel.app` + another host the login cookie is blocked.
- Install the app on the tablet ("Add to Home screen") and do not clear browser data.
