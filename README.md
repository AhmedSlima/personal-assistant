# Personal AI Assistant for WhatsApp (free LLM router + coding agent)

An open-source personal AI assistant you talk to on WhatsApp. It builds software for you (plans, writes files, runs tests, fixes errors) and runs on **free** LLM APIs. A built-in model router falls through free providers when one is rate limited, and paid models can be switched on later with one setting.

Built by [Ahmed Slima](https://github.com/AhmedSlima), a computer engineering student in Egypt. Arabic is a first-class use case (Arabic chat, Arabic voice models are supported by the free providers listed below).

> مساعد شخصي بالذكاء الاصطناعي على واتساب. بيكتب كود ويبني أنظمة، وبيشتغل على نماذج مجانية (Gemini وGroq وQwen وGLM وHermes وغيرها) مع راوتر بيبدّل بين النماذج لو واحد وصل للحد الأقصى.

## What it does today (v1)

- **WhatsApp assistant**: receives messages through the official Meta WhatsApp Cloud API webhook. Only phone numbers on your allowlist get a reply.
- **Coding / system-building agent**: plans the system, writes files, runs your tests, fixes failures. Each user gets a separate project folder (`data/users/<id>/`), so it can become multi-user later.
- **Free LLM router**: one OpenAI-compatible client, many providers. On a 429 or server error it cools that model down and tries the next. Dead keys and unknown models are dropped.
- **Paid models are off by default** (`ALLOW_PAID=1` turns them on). Running generated code is also off by default (`ALLOW_RUN=1` enables it, and the sandbox is not a hardened container, so only enable it on a machine you control).

## Free providers wired in

| Provider | Models in the config | Notes |
| --- | --- | --- |
| Google Gemini (AI Studio key) | gemini-3.8-flash, gemini-3.5-flash | free tier, limits shown in AI Studio |
| Groq | qwen/qwen3.8-27b, openai/gpt-oss-120b | free plan, request and token caps per day |
| NVIDIA NIM | Kimi, Nemotron | free trial endpoint |
| Z.ai (Zhipu) | glm-4.7-flash | free model |
| OpenRouter `:free` models | auto free router, Hermes 3 405B (Nous Research) | about 50 requests/day on free accounts |
| Alibaba Qwen (Model Studio) | qwen-plus, qwen3-coder-plus | new-user free quota, then pay as you go: use "Free Quota Only" |
| DeepSeek, Claude via OpenRouter | | paid, disabled unless `ALLOW_PAID=1` |

Model names change often. Check `providers/providers.json` and run `python -m app.cli models`. Free limits are set by the providers and can change.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env   # add the keys you have; the router skips the rest
pytest
uvicorn app.whatsapp:app --port 8000
```

Point your Meta WhatsApp Cloud API webhook at `https://<your-host>/webhook`, using the verify token and app secret from your `.env`.

## Layout

- `app/router.py`: model router with fall-through and cooldowns
- `app/agent.py`, `app/tools.py`: coding agent loop and the sandboxed file/run tools
- `app/whatsapp.py`: WhatsApp Cloud API webhook (signature check, owner allowlist)
- `providers/providers.json`: add or swap a model with one line

## Not built yet

Voice notes (Groq Whisper speech-to-text and Arabic TTS), browser voice chat, pushing finished projects to GitHub, real phone calls (paid telephony). Pull requests and issues are welcome.

## Keywords

personal AI assistant, WhatsApp AI assistant, WhatsApp chatbot, free LLM API router, AI coding agent, Arabic AI assistant, Gemini, Groq, Qwen, DeepSeek, GLM, Hermes, OpenRouter, FastAPI.
