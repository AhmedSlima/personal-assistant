# Personal assistant (private)

WhatsApp coding/system-building agent with a free-model router.

- `app/router.py`: tries free providers in order, cools down on 429, skips dead keys. Paid models are off unless `ALLOW_PAID=1`. Add or swap a model in `providers/providers.json` (one line).
- `app/agent.py` + `app/tools.py`: plan, write files, run tests, fix, finish. Runs in a per-user sandbox folder with no secrets and no network commands.
- `app/whatsapp.py`: Meta WhatsApp Cloud API webhook, owner phone allowlist, signature check.
- Per-user data lives in `data/users/<id>/`, so it can become a multi-user product later.

Run: `pip install -r requirements.txt && pytest && uvicorn app.whatsapp:app --port 8000`
Check which providers are on: `python -m app.cli models`

## Not built yet
Voice notes (speech-to-text via Groq Whisper, free tier), browser voice chat, pushing finished projects to GitHub, real phone calls (paid).
