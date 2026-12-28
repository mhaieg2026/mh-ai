from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration lives here.

    Switching the AI provider is one line: change AI_PROVIDER in .env
    (gemini | groq | openrouter | mistral | pollinations). Nothing else changes.
    """

    app_env: str = "development"

    # --- WhatsApp / Meta ---
    whatsapp_verify_token: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_app_secret: str = ""

    # --- AI provider ---
    ai_provider: str = "gemini"            # <- the one-line switch
    ai_fallback_providers: str = "pollinations"  # comma separated, tried in order
    ai_model: str = ""                     # empty = the provider's default model
    ai_timeout_seconds: int = 45

    gemini_api_key: str = ""
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    mistral_api_key: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
