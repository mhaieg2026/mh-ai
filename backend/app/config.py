from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration lives here.

    Switching the AI provider is one line: change AI_PROVIDER in .env
    (gemini | groq | openrouter | mistral | pollinations). Nothing else changes.
    """

    app_env: str = "development"

    # --- database ---
    # SQLite محليًا واختبارات. على السيرفر: postgresql+psycopg://... (Neon)
    database_url: str = ""

    # --- WhatsApp / Meta ---
    whatsapp_verify_token: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_app_secret: str = ""

    # --- WhatsApp bridge (unofficial multi-device pairing, see bridge/index.js) ---
    whatsapp_bridge_key: str = ""          # shared secret between the sidecar and the app
    whatsapp_bridge_url: str = "http://127.0.0.1:8099"
    whatsapp_pair_phone: str = ""          # the number being paired, digits only

    # --- AI provider ---
    tick_key: str = ""                     # lets a free cron wake due schedules
    # The background worker: one thread inside this service claims queued tasks.
    # It is what makes a task finish after the page is closed.
    worker_enabled: bool = True
    worker_interval_seconds: int = 5
    # Contact for the push service (a mailto: or https: URL, per RFC 8292).
    push_contact: str = "https://mh-ai-dd2a.onrender.com"
    ai_provider: str = "gemini"            # <- the one-line switch
    ai_fallback_providers: str = "pollinations"  # comma separated, tried in order
    ai_model: str = ""                     # empty = the provider's default model
    ai_timeout_seconds: int = 45
    # "lean" keeps the language rules that matter and drops the examples: the
    # prompt is paid for on every single turn. "full" restores the long one.
    system_prompt: str = "lean"
    max_output_tokens: int = 800           # one answer, not a document
    context_messages: int = 10             # how much of the thread the model sees

    gemini_api_key: str = ""
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    mistral_api_key: str = ""

    # --- video pipeline (/api/video) ---
    # Free stack: Gemini for script + voice, Wikimedia/Wikipedia for photos,
    # GitHub Actions for the render. Keys come from the environment only.
    github_token: str = ""                 # repo scope: contents + actions write
    github_repo: str = "mhaieg2026/mh-ai"
    github_branch: str = "main"
    video_workflow: str = "video.yml"
    video_voice: str = "Achird"            # Gemini TTS voice
    video_seconds: int = 30
    video_api_key: str = ""                # optional shared secret for /api/video
    pexels_api_key: str = ""               # optional; Wikimedia is keyless
    unsplash_access_key: str = ""          # optional

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
