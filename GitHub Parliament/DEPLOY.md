# Put the UK Bill Tracker online (free) — anyone-with-the-link

This folder is a **deploy-ready copy** of the tracker. A folder on your Mac can't
be reached by the outside world, so you host it once on a free service and get a
public URL (`https://something.onrender.com`) that anyone can open — **no Claude,
no account, no install for visitors.**

It uses only the Python standard library and is *host-aware*: run it locally and it
behaves like your normal tool; on a host it binds the public port automatically.

---

## Easiest: Render.com (free, ~5 minutes)

1. **Put this folder on GitHub** (a new repo; private is fine).
2. **render.com** → sign up (free) → **New ► Web Service** → connect the repo.
   Render reads `render.yaml` and fills everything in.
3. **Create Web Service.** Live at `https://<name>.onrender.com` in a minute or two.

> **Render gotcha:** Render defaults the Build Command to `pip install -r
> requirements.txt`. This app has **no dependencies** — set **Build Command =
> empty** and **Start Command = `python3 bill-tracker.py`**. That's the whole fix.

### Hosts compared (checked 2026)
A `Procfile` is included, so most hosts auto-detect the start command.

| Host | Genuinely free? | Wake-up after idle | For this app |
|---|---|---|---|
| **Render** | ✅ yes, no card | ~60 s (15-min idle) | **Great — set Build Command empty** |
| **Koyeb** | ✅ yes, 1 free service | **~1–5 s** | **Best alternative — wakes far faster** |
| **Google Cloud Run** | ✅ generous | <1–2 s | Robust, needs a card + `gcloud run deploy --source .` |
| Railway / Fly.io | ❌ paid/card | — | only if you'll pay |

---

## Honest caveats for a *public* deployment

- **Free tiers sleep.** First visit after ~15 min idle takes ~30–50 s to wake (Render).
- **Shared "NEW" state.** "New since you last looked" is tracked per-browser, but the
  server-side snapshot (which underpins amendment-newness) is **shared across all
  visitors** on a single hosted instance, and it resets on redeploy (the state file
  lives on the host's ephemeral disk). Fine for a small team; not per-user isolated.
- **Rate limits.** Heavy traffic could trip the Parliament APIs' rate limiting; the
  tracker fails soft (a feed shows an error, the rest still load).
- **No login.** Anyone with the link can use it (read-only search of public data).
  Ask if you'd like a simple password gate before deploying.
- **Branding.** It carries Flint's logo and house colours — a public, firm-branded
  site really should have sign-off, or I can ship a neutral unbranded build.

To stop sharing, delete/suspend the service. Nothing of yours is stored — it only
reads public UK Parliament APIs.
