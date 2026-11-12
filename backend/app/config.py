from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    project_name: str = "jabtracker"

    mongo_url: str = "mongodb://mongo:27017"
    mongo_db: str = "jabtracker"

    anthropic_api_key: str = ""
    ai_model: str = "claude-sonnet-4-6"

    # Apify token — fallback when no secret is stored in the vault.
    # Accepts either APIFY_TOKEN or APIFY_API_KEY in the environment.
    apify_token: str = Field(
        default="",
        validation_alias=AliasChoices("APIFY_TOKEN", "APIFY_API_KEY"),
    )

    # Fernet-vault seed. Never derived from Anthropic / Apify keys so those
    # can rotate without destroying stored secrets. Generate once with:
    #   python -c "import secrets; print(secrets.token_urlsafe(32))"
    # If unset, secrets.py will refuse to encrypt / decrypt — intentional.
    vault_seed: str = Field(
        default="",
        validation_alias=AliasChoices("VAULT_SEED"),
    )

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
