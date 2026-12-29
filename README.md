# MH AI — Starter Project

MH AI is a personal assistant that runs as an app (PWA + Android APK) and answers in
Egyptian Arabic. It is live today on a free host, with a real model behind it.

**Live:** https://mh-ai-dd2a.onrender.com (Render Free, Gemini free tier)

| What | Status |
| --- | --- |
| Chat in Egyptian Arabic (`/api/chat`) | works, with conversation history |
| Voice: speech-to-text + spoken reply (`/api/voice`, `/api/tts`) | works, voice **Achird**; free tier allows ~10 TTS requests/day |
| Files: PDF / Word / text / image -> extract, summarise, translate (`/api/file/*`) | works |
| Recordings: an uploaded audio file -> transcript, summary, key points (`/api/audio/transcribe`) | works; free Gemini STT, a long file is split and the result stays in the conversation as an artifact |
| Images: AI generation + real photos (`/api/image`) | works (Gemini -> Pollinations -> Wikimedia) |
| Web search with sources (`/api/search`) | works (SearXNG + Wikipedia + DuckDuckGo) |
| Short video 1080x1920 (`/api/video`) | works; render runs on GitHub Actions, needs `GITHUB_TOKEN` |
| Charts: CSV / Excel / numbers -> analysis + PNG (`/api/chart`) | works, drawn on the server with matplotlib |
| Word and PowerPoint from the chat (`/api/chat` -> artifact) | works; `.docx` / `.pptx` built on the server, Arabic right-to-left, kept in the conversation |
| WhatsApp Cloud API webhook | code ready, **no Meta credentials yet** |
| Accounts, database, memory, tasks, approvals | **not built yet** - this is Phase 1, see `docs/` |

The app is a single-user assistant right now: no accounts, no server-side storage, and
the conversation lives on the device. Turning it into a personal agent (planner, tools,
memory, approvals) is the phased plan in
[`docs/تقرير_الفحص_وخطة_التنفيذ.md`](docs/تقرير_الفحص_وخطة_التنفيذ.md).

`GET /health` reports the running version, the deployed commit and which capability is
enabled - booleans only, never a key.

```bash
curl -s https://mh-ai-dd2a.onrender.com/health
```

## 0) Tests and CI

```bash
pip install -r backend/requirements.txt -r backend/requirements-dev.txt
cd backend && python -m pytest -q tests
```

`.github/workflows/ci.yml` runs a syntax check and the smoke tests on every push and
pull request. The tests never call an AI provider and need no key.

## 1) Backend setup

Requirements: Python 3.11+

```bash
cd backend
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000/health`.

Configure the Meta webhook callback URL as:
`https://YOUR_PUBLIC_DOMAIN/webhooks/whatsapp`

Set the same verify token in Meta and `WHATSAPP_VERIFY_TOKEN` in `.env`.
For production, use HTTPS and set `WHATSAPP_APP_SECRET` to validate webhook signatures.

## 2) Flutter app

Install Flutter SDK, then:

```bash
cd mobile
flutter pub get
flutter run
```

The Flutter app talks to `/api/chat`; build it with
`--dart-define=API_BASE=https://mh-ai-dd2a.onrender.com`. The PWA in `backend/app/static/`
is the fuller client today (voice, images, search, files).

## 3) Required secrets

Never put API keys in Flutter source code or commit `.env` files. Keep secrets on the backend:
- `WHATSAPP_ACCESS_TOKEN`
- `WHATSAPP_PHONE_NUMBER_ID`
- `WHATSAPP_VERIFY_TOKEN`
- `WHATSAPP_APP_SECRET`
- `AI_API_KEY`

## 4) Next milestones

1. Connect and verify a Meta WhatsApp Business Platform number.
2. Connect an AI provider behind the backend (not directly from the app).
3. Add secure file upload, malware/type checks, and document processing.
4. Add user accounts, quotas, subscription billing, and admin dashboard.
5. Test privacy, reliability, and costs before public launch.

## Product scope for MVP

- Arabic chat assistant
- Summarize PDF/text
- OCR from images
- Translation
- Draft letters and messages
- WhatsApp as the first customer channel, with Android app in parallel

## 5) AI provider (connected — v0.2)

The backend now answers with a real model instead of the placeholder text.
`app/ai.py` holds a provider registry and `app/config.py` holds the settings, so
**switching provider is one line in `.env`**:

```ini
AI_PROVIDER=gemini            # gemini | groq | openrouter | mistral | pollinations
AI_FALLBACK_PROVIDERS=pollinations
AI_MODEL=                     # empty = the provider's default model
```

Keys go in `.env` only, never in Flutter code or git:
`GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `MISTRAL_API_KEY`.

If the first provider fails (quota, outage, retired model) the chain in
`AI_FALLBACK_PROVIDERS` is tried automatically, so one dead provider does not
take the assistant down.

Free-tier limits as measured today (see `مقارنة_مزوّدي_الذكاء_الاصطناعي.md`):

| Provider | Free ceiling |
| --- | --- |
| Gemini 3.x Flash | 5 requests/min, 20 requests/day per project |
| Gemini 3.1 / 3.5 Flash-Lite | 15 requests/min, 500 requests/day per project |
| OpenRouter `:free` models | 20 requests/min, 50/day (1,000/day after a one-off $10 credit purchase) |
| Groq (published per-model table) | e.g. gpt-oss-120b: 10/min, 100/day |
| Pollinations (keyless) | 1 reply / 45s |

### Local test endpoints

```bash
curl -s http://127.0.0.1:8000/health
curl -s -X POST http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"عايز ألخص PDF فيه 20 صفحة، أعمل إيه؟"}'
```

`POST /webhooks/whatsapp` accepts a real Meta payload shape and, in
`APP_ENV=development`, echoes the model reply back in the response so the whole
WhatsApp flow can be tested without Meta credentials. It also answers Meta's
`hub.challenge` verification handshake.

### Still missing for live WhatsApp

1. A Meta developer app + a WhatsApp Business number (needs a dedicated phone
   number and Meta business verification — Mohamed has to own that step).
2. `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET`
   and `WHATSAPP_VERIFY_TOKEN` in `.env`.
3. A public HTTPS URL for the webhook (ngrok/Cloudflare tunnel for testing, a
   real host for production).
4. Per-user quota and a queue, because the free AI tiers are small (20–500
   messages a day in total).

## 6) Images and web search (v0.4, free and key-less)

Two more app features, both on free services that need no API key, no account
and no card:

- **Images** — `GET /api/image?prompt=...` returns the picture itself (JPEG),
  ready for an `<img src>`. `POST /api/image` with
  `{"prompt": "...", "style": "ai" | "real"}` returns a link plus the provider.
  AI pictures come from the same free Gemini key the chat uses, then from
  Pollinations (key-less, but its free tier allows one image every 45 seconds
  per network, so a shared server IP often has none left). Real photos come
  from Wikipedia / Wikimedia Commons. An Arabic description is translated to
  English first, because the generators render English prompts far better.
  When no generator answers, the same request returns a real photo instead.
- **Search** — `GET /api/search?q=...&limit=8` (or `POST /api/search`) returns
  results with their source: `web` (SearXNG JSON API), `wikipedia` (article
  intro, picture and link) and `duckduckgo` (instant answer). The sources run
  in parallel; a dead provider is reported in `providers` and the rest answer.

In the app: the two buttons above the message box — **صورة** (picture from the
description) and **بحث** (search the web) — take whatever is typed in the box.

```bash
curl -s 'http://127.0.0.1:8000/api/search?q=من هو خوفو&limit=5'
curl -s -o out.jpg 'http://127.0.0.1:8000/api/image?prompt=هرم الجيزة وقت الغروب'
curl -s 'http://127.0.0.1:8000/api/image?prompt=خوفو&style=real' -o khufu.jpg
```

## 7) Video (v0.5): topic in, 1080x1920 short out

`POST /api/video` with `{"topic": "...", "seconds": 30, "scenes": 6}` returns a
download link, a title and the scene list. The Render free instance (0.1 CPU)
never encodes video; it only does the cheap parts and hands the render to
GitHub Actions (4 cores, free on a public repo, ~80 s per short).

1. Gemini writes a 6-scene script in Egyptian Arabic (JSON mode).
2. One Gemini TTS take in the **Achird** voice. The free tier allows only 10 TTS
   requests a day per model, so a scene-per-call design would eat a day's budget
   per video; the runner splits the single take on its real silences instead.
3. One real photo per scene: Pexels -> Unsplash -> the Wikipedia article's lead
   photo -> Wikimedia Commons search. The last two need no key.
4. The take goes up as a release asset and `.github/workflows/video.yml` is
   dispatched with a base64 job spec.
5. `scripts/render_video.py` draws Arabic captions with Pillow (native RTL via
   Raqm, so nothing comes out mirrored), Ken-Burns each photo, muxes the audio,
   and the video lands as a run artifact **and** as `video.mp4` on the same
   release - that asset URL is what `/api/video` returns.

Poll `GET /api/video/{job_id}` until `status` is `ready`.

Environment (Render dashboard, never in the repo):

| variable | what it needs |
| --- | --- |
| `GITHUB_TOKEN` | Contents: write + Actions: write on this repo |
| `GITHUB_REPO` | `mhaieg2026/mh-ai` (default) |
| `VIDEO_VOICE` | `Achird` (default) |
| `PEXELS_API_KEY`, `UNSPLASH_ACCESS_KEY` | optional; Wikimedia needs no key |
| `VIDEO_API_KEY` | optional shared secret; when set, send `x-api-key` |

```bash
curl -s -X POST http://127.0.0.1:8000/api/video \
  -H 'Content-Type: application/json' \
  -d '{"topic": "ليه الهرم الأكبر لسه واقف"}'
```

## 8) الشخصيات (v0.6): نفس المساعد، نبرة على مزاجك

كل محادثة بتحمل شخصية، والرد بيتكتب بأسلوبها: **عادي** (الافتراضي)، **صاحب**،
**مستشار**، **مدير أعمال**، **مدرّب**. الشخصية بتغيّر النبرة واللهجة وشكل الرد —
مش الحقائق ولا الأمانة ولا اللغة (كلهن مصري).

- التعريف كله في `backend/app/personas.py`: زوّد عنصر واحد في `PERSONAS` وخلاص،
  والواجهة بتقرا القايمة من `GET /api/personas` (من غير بلوكات البرومبت).
- الاختيار بيتحفظ على المحادثة (`conversations.persona`)، وبيتبدّل في أي وقت من
  نفس المحادثة من غير ما تتقفل: `PATCH /api/conversations/{id} {"persona": "coach"}`.
- `/api/chat` و`/api/chat/stream` و`/api/voice` بياخدوا `persona` اختياري. البرومبت
  اللي بيوصل للموديل هو `personas.system_prompt(id)`: بلوك الشخصية الأول، وقواعد
  المصري والصدق بعديه.
- في الواجهة: زرار «الشخصية: …» فوق خانة الكتابة، وبيظهر كمان على أفاتار الردود.
- عايز تشوف الفرق بموديل حقيقي؟ `python3 scripts/persona_check.py "سؤالك"`.

```bash
curl -s https://mh-ai-dd2a.onrender.com/api/personas
curl -s -X POST https://mh-ai-dd2a.onrender.com/api/chat \
  -H 'Content-Type: application/json' -H "Authorization: Bearer $TOKEN" \
  -d '{"message":"أبدأ مشروع صغير إزاي؟","persona":"manager"}'
```

## 9) الأرقام: تحليل ورسم بياني (v0.7)

ابعت أرقام في الشات («حلل الأرقام دي: يناير 120، فبراير 90…») أو ارفع ملف CSV/Excel
على `POST /api/chart`، والرد بيرجّع تحليل قصير + صورة الرسم في نفس المحادثة.

- الحساب كله في `backend/app/charts.py`: العدد، الإجمالي، المتوسط، الوسيط، أعلى
  وأقل رقم، الفرق من أول رقم لآخره ونسبته، الاتجاه (صاعد/نازل/ثابت بميل خط
  الانحدار)، ونسبة كل بند من الإجمالي.
- الرسم بـ matplotlib: أعمدة لحد ١٠ فئات، وخط لو العناوين فترات (شهور/سنين/تواريخ)
  أو النقط كتير. العربي بيتشكّل بـ arabic-reshaper + python-bidi وبخط Amiri اللي
  في `app/static/fonts`، فالعنوان والمحاور بيتقروا من اليمين للشمال.
- من غير أي مزوّد: مفيش نداء شبكة ومفيش استهلاك كوتة صور. matplotlib بتتحمّل
  كسول جوه `render()`، فالشات العادي مش بيدفع تمنها في وقت التشغيل.
- حدود آمنة: ٢٠ ألف حرف، ٥٠٠٠ صف، ٦ ميجا للملف، والرسم بياخد ٦٠ نقطة بالكتير
  (الباقي بيتوزّع بالتساوي). الرقم الغلط بيترفض بجملة، مش بيتقص ويسكت.
- الصورة بتتحفظ كـ artifact زي أي صورة في المحادثة، فبتفضل بعد إعادة التحميل
  وبتنزل من نفس اللينك.
- Excel بيتقرا من غير مكتبة زيادة: zipfile + XML جوه الشيت، زي ما `files.py`
  بيقرا الـdocx.

```bash
curl -s -X POST http://127.0.0.1:8000/api/chart \
  -H "Authorization: Bearer $TOKEN" \
  -F 'file=@sales.csv' -F 'title=مبيعات أول السنة'
```

## 10) تصحيح الإجابات (v0.7): ورقة إجابة داخلة، تقرير بالدرجة والأخطاء خارجة

صورة ورقة إجابة (أو PDF أو إجابات مكتوبة) → التطبيق بيقراها بالرؤية المجانية
(جيميني)، بيصحح كل سؤال، وبيطلّع كارت في الشات: الدرجة، الصح والغلط، وشرح كل
غلطة مع الإجابة الصح. `backend/app/grading.py`.

- **المفتاح اختياري:** لو فيه مفتاح إجابة (صورة أو نص) التصحيح عليه؛ لو مفيش،
  التصحيح على معرفة المنهج — والتقرير بيقول ده صريح عشان الدرجة تتراجع قبل ما تتسلّم.
- **الجمع هنا مش عند الموديل:** الموديل بيحدد درجة السؤال، والكود بيجمعها
  (`build_report`)، فمستحيل تقرير يقول ١٢ من ١٠. الدرجات بتتقرب لأنصاص وبتتقفل عند `max`.
- **سؤال من غير حكم** بيتعلّم «مش واضح» وما بيتحسبش في الدرجة، والتقرير بيطلب مراجعته.
- **الحصة اليومية:** نوع `grade` لوحده (٤٠ تصحيح في اليوم للمستخدم، ١٢٠ للخدمة كلها)
  عشان تصحيح فصل ما ياكلش حصة الملفات.

```bash
curl -s -X POST https://mh-ai-dd2a.onrender.com/api/grade \
  -H "Authorization: Bearer $TOKEN" \
  -F 'file=@sheet.jpg' -F 'key=1) 1882  2) طلبة عصام' -F 'subject=تاريخ'
```

الرد: `{"report": {total, max_total, percent, counts, questions[...]}, "text": "تقرير جاهز للشات"}`.
في الواجهة: زرار «صحح إجابة» فوق خانة الكتابة، وكمان «صحح إجابة» على أي صورة بتترفع في الشات.
