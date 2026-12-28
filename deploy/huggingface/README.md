---
title: MH AI Assistant
emoji: 💬
colorFrom: yellow
colorTo: black
sdk: docker
app_port: 7860
pinned: false
---

# MH AI — مساعد ذكي بالعامية المصرية

FastAPI backend + واجهة محادثة (PWA) في نفس الخدمة.
المزوّد بيتغير من متغيّر بيئة واحد: `AI_PROVIDER=gemini|groq|openrouter|mistral|pollinations`.

الأسرار تتظبط من Settings → Variables and secrets، مش من ملف في الكود:
`GEMINI_API_KEY` (secret) و`AI_PROVIDER` و`AI_FALLBACK_PROVIDERS`.
