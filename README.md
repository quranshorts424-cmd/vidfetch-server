# VidFetch server

Backend for the VidFetch downloader page (Blogger). The page is static and
cannot extract videos from social links by itself — this server does that
one job with yt-dlp + ffmpeg.

## Deploy on Render (free)

1. Create a Render account (email signup, no card needed for the free plan
   at the time of writing — Render asks for a card only for paid plans;
   if it ever asks, stop and say so).
2. Dashboard → **New** → **Web Service** → connect this GitHub repo
   (public repo is fine — there are no secrets in it).
3. Runtime **Docker**, plan **Free**, region closest to you. Render reads
   `render.yaml` and the `Dockerfile` at the repo root.
4. Deploy. The service URL looks like
   `https://vidfetch-server.onrender.com`.
5. Point the Blogger page at that URL (the page's JS has one
   `API_BASE` setting) and test a YouTube, TikTok, Instagram and
   Facebook link.

Free-plan notes: the service sleeps after 15 minutes idle and takes
about a minute to wake; files are ephemeral; max video length is 2 hours.

## Optional: login cookies

Some private / age-gated videos need login. Set the Render env var
`VIDFETCH_COOKIES_B64` to the base64 of a Netscape `cookies.txt` exported
from your own logged-in browser. Never commit cookies into the repo.

## Local test

```sh
python3 server.py          # listens on $PORT (default 10000)
curl localhost:10000/api/health
```

Only download videos you own or have permission to download.
