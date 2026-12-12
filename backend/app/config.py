from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, model_validator

class Settings(BaseSettings):
    app_name: str = 'WorkKit Studio API'
    api_prefix: str = '/api'
    database_url: str = 'sqlite:///./workkit.db'
    frontend_origin: str = 'http://localhost:5173'
    admin_token: str = 'change-me-in-production'
    jwt_secret: str = 'change-this-long-random-secret-in-production'
    access_token_minutes: int = 720
    admin_session_minutes: int = Field(default=60, ge=5, le=480)

    @model_validator(mode='after')
    def validate_secrets(self):
        for name in ('admin_token', 'jwt_secret'):
            value = getattr(self, name)
            if len(value.encode()) < 32 or value.lower().startswith(('change', 'replace')):
                raise ValueError(f'{name} must be a random secret of at least 32 bytes')
        if self.admin_token == self.jwt_secret:
            raise ValueError('ADMIN_TOKEN and JWT_SECRET must be different')
        return self

    # Mulen Pay (https://docs.mulenpay.com). Payments are disabled while the keys are empty.
    mulenpay_base_url: str = 'https://api.mulenpay.com/api'
    mulenpay_api_key: str = ''
    mulenpay_secret_key: str = ''
    mulenpay_shop_id: int = 0
    # Optional: only needed if a callback URL is configured in Mulen Pay. Status polling works without it.
    mulenpay_callback_token: str = ''
    # How often (seconds) recent unpaid orders are checked in Mulen Pay. 0 turns the background check off.
    payment_sync_interval: int = 60

    # resell.codes supplier for gift-card codes. Without a key gift cards are delivered manually from the admin.
    resellcodes_api_key: str = ''
    resellcodes_base_url: str = 'https://resell.codes/api/v1'
    # Where to send alerts about failed deliveries / low balance. Defaults to SMTP_FROM.
    admin_alert_email: str = ''

    # Keep this off while e-mail delivery is unavailable. SMTP must also be configured to enable it.
    email_verification_enabled: bool = False

    # SMTP for e-mail verification codes.
    smtp_host: str = ''
    smtp_port: int = 465
    smtp_user: str = ''
    smtp_password: str = ''
    smtp_from: str = ''
    smtp_security: str = 'ssl'  # ssl (port 465) | starttls (port 587) | none
    email_code_minutes: int = 15

    model_config = SettingsConfigDict(env_file='.env', extra='ignore')

    @property
    def payments_enabled(self) -> bool:
        return bool(self.mulenpay_api_key and self.mulenpay_secret_key and self.mulenpay_shop_id)

    @property
    def supplier_enabled(self) -> bool:
        return bool(self.resellcodes_api_key)

    @property
    def email_verification_active(self) -> bool:
        return self.email_verification_enabled and bool(self.smtp_host)

settings = Settings()
