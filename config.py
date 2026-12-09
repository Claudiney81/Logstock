import os

# This default exists only on the training branch; main keeps normal login.
LOGISTOCK_DEMO_PUBLICO = os.getenv("LOGISTOCK_DEMO_PUBLICO", "true").lower() == "true"

SECRET_KEY = os.getenv("SECRET_KEY", "chave-local-dev")
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = bool(os.getenv("RENDER"))
PREFERRED_URL_SCHEME = "https" if os.getenv("RENDER") else "http"

if os.getenv("RENDER"):
    SQLALCHEMY_DATABASE_URI = os.getenv("DATABASE_URL")

    if not SQLALCHEMY_DATABASE_URI:
        data_path = "/var/data"
        try:
            os.makedirs(data_path, exist_ok=True)
        except PermissionError:
            data_path = "/tmp"
            os.makedirs(data_path, exist_ok=True)

        SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(data_path, "logistock.db")
else:
    SQLALCHEMY_DATABASE_URI = "sqlite:///logistock.db"

if SQLALCHEMY_DATABASE_URI.startswith("postgres://"):
    SQLALCHEMY_DATABASE_URI = SQLALCHEMY_DATABASE_URI.replace(
        "postgres://",
        "postgresql://",
        1
    )

SQLALCHEMY_TRACK_MODIFICATIONS = False


# ==================================================
# EMAIL - BREVO
# ==================================================

MAIL_SERVER = os.getenv("MAIL_SERVER", "smtp-relay.brevo.com")
MAIL_PORT = int(os.getenv("MAIL_PORT", 587))
MAIL_USE_TLS = True
MAIL_USE_SSL = False

MAIL_USERNAME = os.getenv("MAIL_USERNAME")
MAIL_PASSWORD = os.getenv("MAIL_PASSWORD")

MAIL_DEFAULT_SENDER = (
    "LogiStock",
    os.getenv("MAIL_DEFAULT_SENDER", "claudineymoura@gmail.com")
)

# Enable Financeiro only in the authenticated environment.
FINANCEIRO_HABILITADO = os.getenv('FINANCEIRO_HABILITADO', '0') == '1' and not LOGISTOCK_DEMO_PUBLICO
