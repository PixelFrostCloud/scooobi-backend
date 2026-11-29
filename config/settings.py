"""Django settings for the Scooobi backend."""

import os
from pathlib import Path
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "development-only-insecure-key")
SUPERADMIN_EMAIL = os.environ.get("DJANGO_SUPERADMIN_EMAIL", "").strip()

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"

ALLOWED_HOSTS = [host.strip() for host in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if host.strip()]


# Application definition

INSTALLED_APPS = [
	"corsheaders",
    'api.admin_apps.RestrictedAdminConfig',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
	"api",
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
	"corsheaders.middleware.CorsMiddleware",
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'


# Database
# https://docs.djangoproject.com/en/4.2/ref/settings/#databases

DB_ENGINE = os.environ.get("DJANGO_DB_ENGINE", "django.db.backends.sqlite3")
DB_NAME = os.environ.get("DJANGO_DB_NAME", "db.sqlite3")
if DB_ENGINE == "django.db.backends.sqlite3" and not Path(DB_NAME).is_absolute():
    DB_NAME = BASE_DIR / DB_NAME

DATABASES = {
    "default": {
        "ENGINE": DB_ENGINE,
        "NAME": DB_NAME,
        "USER": os.environ.get("DJANGO_DB_USER", ""),
        "PASSWORD": os.environ.get("DJANGO_DB_PASSWORD", ""),
        "HOST": os.environ.get("DJANGO_DB_HOST", ""),
        "PORT": os.environ.get("DJANGO_DB_PORT", ""),
    }
}


# Password validation
# https://docs.djangoproject.com/en/4.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/4.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.2/howto/static-files/

STATIC_URL = 'static/'
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'
PRIVATE_CREATOR_IDENTITY_ROOT = BASE_DIR / 'private_creator_identity'
PRIVATE_PODCAST_MEDIA_ROOT = BASE_DIR / 'private_podcast_media'

# Default primary key field type
# https://docs.djangoproject.com/en/4.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

FRONTEND_ORIGINS = [origin.strip() for origin in os.environ.get(
    "FRONTEND_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"
).split(",") if origin.strip()]
CORS_ALLOWED_ORIGINS = FRONTEND_ORIGINS
CORS_ALLOW_CREDENTIALS = True
CSRF_TRUSTED_ORIGINS = FRONTEND_ORIGINS

# Payment gateway configuration. Credentials remain optional for local boot,
# while provider checkout endpoints stay unavailable until the corresponding
# keys and wallet details are configured in Backend/.env.
PUBLIC_APP_URL = os.environ.get("PUBLIC_APP_URL", "http://localhost:3001").rstrip("/")
PAYMENT_HTTP_TIMEOUT_SECONDS = int(os.environ.get("PAYMENT_HTTP_TIMEOUT_SECONDS", "20"))
IOTEC_AUTH_URL = os.environ.get("IOTEC_AUTH_URL", "https://id.iotec.io/connect/token").rstrip("/")
IOTEC_API_BASE_URL = os.environ.get("IOTEC_API_BASE_URL", "https://pay.iotec.io/api").rstrip("/")
IOTEC_CLIENT_ID = os.environ.get("IOTEC_CLIENT_ID", "")
IOTEC_CLIENT_SECRET = os.environ.get("IOTEC_CLIENT_SECRET", "")
IOTEC_WALLET_ID = os.environ.get("IOTEC_WALLET_ID", "")
FLW_API_BASE_URL = os.environ.get("FLW_API_BASE_URL", "https://api.flutterwave.com/v3").rstrip("/")
FLW_SECRET_KEY = os.environ.get("FLW_SECRET_KEY", "")
FLW_WEBHOOK_SECRET = os.environ.get("FLW_WEBHOOK_SECRET", "")
FLW_BANK_TRANSFER_MARKETS = os.environ.get("FLW_BANK_TRANSFER_MARKETS", "UG:UGX,NG:NGN,GH:GHS")
