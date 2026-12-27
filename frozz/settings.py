"""
Django settings for frozz project.
"""

from pathlib import Path
import os
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Cargar variables desde el archivo .env en la raíz del proyecto
load_dotenv(BASE_DIR / '.env')


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or os.environ.get("SECRET_KEY") or "django-insecure-change-this-in-production"

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = True

ALLOWED_HOSTS = ['*', '.vercel.app']
CSRF_TRUSTED_ORIGINS = [
    'https://*.trycloudflare.com',
    'https://*.vercel.app',
    'http://127.0.0.1:8000',
    'http://localhost:8000',
]


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'store',
    'accounts',
    'rentals',
    'production.apps.ProductionConfig',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'store.middleware.SystemErrorAlertMiddleware',
]

ROOT_URLCONF = 'frozz.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'store.context_processors.cart',
                'store.context_processors.categories',
                'store.context_processors.site_settings',
            ],
        },
    },
]

WSGI_APPLICATION = 'frozz.wsgi.application'


# Database
# https://docs.djangoproject.com/en/4.2/ref/settings/#databases

def _database_from_url(url: str) -> dict:
    """Parse postgresql://user:pass@host:port/dbname into Django DATABASES config."""
    from urllib.parse import urlparse, unquote

    parsed = urlparse(url)
    return {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': (parsed.path or '/postgres').lstrip('/') or 'postgres',
        'USER': unquote(parsed.username or 'postgres'),
        'PASSWORD': unquote(parsed.password or ''),
        'HOST': parsed.hostname or '',
        'PORT': str(parsed.port or 5432),
        'OPTIONS': {
            'sslmode': 'require',
        },
    }


_use_sqlite = os.environ.get('USE_SQLITE', '').lower() in ('1', 'true', 'yes')
# Pooler (IPv4) — recomendado en redes sin IPv6. Supabase → Connect → Session mode
_database_url_pooler = os.environ.get('DATABASE_URL_POOLER', '').strip()
_database_url = os.environ.get('DATABASE_URL', '').strip()
_db_host = os.environ.get('DB_HOST', '').strip()
_db_password = os.environ.get('DB_PASSWORD', '').strip()

if _use_sqlite:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }
elif _database_url_pooler:
    DATABASES = {'default': _database_from_url(_database_url_pooler)}
elif _database_url:
    DATABASES = {'default': _database_from_url(_database_url)}
elif _db_host and _db_password:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.environ.get('DB_NAME', 'postgres'),
            'USER': os.environ.get('DB_USER', 'postgres'),
            'PASSWORD': _db_password,
            'HOST': _db_host,
            'PORT': os.environ.get('DB_PORT', '5432'),
            'OPTIONS': {
                'sslmode': 'require',
            },
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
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

LANGUAGE_CODE = 'es-co'

TIME_ZONE = 'America/Bogota'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.2/howto/static-files/

STATIC_URL = '/static/'
STATICFILES_DIRS = [
    BASE_DIR / 'static',
]
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Supabase Storage — TODO el media (avatars, productos, comprobantes, etc.)
# En Vercel/Lambda el disco es read-only: obligatorio configurar estas variables.
_db_host_for_supabase = os.environ.get('DB_HOST', '').strip()
_supabase_project_ref = ''
if '.supabase.co' in _db_host_for_supabase and 'pooler.supabase.com' not in _db_host_for_supabase:
    _supabase_project_ref = _db_host_for_supabase.replace('db.', '').split('.supabase.co')[0]

SUPABASE_URL = os.environ.get('SUPABASE_URL', '').strip() or (
    f'https://{_supabase_project_ref}.supabase.co' if _supabase_project_ref else ''
)
SUPABASE_SERVICE_ROLE_KEY = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '').strip()
SUPABASE_STORAGE_BUCKET = os.environ.get('SUPABASE_STORAGE_BUCKET', 'Mixlab').strip()

# En serverless (Vercel) siempre forzar Supabase; en local se permite fallback a disco si falta la key.
_on_serverless = bool(
    os.environ.get('VERCEL')
    or os.environ.get('AWS_LAMBDA_FUNCTION_NAME')
    or str(BASE_DIR).replace('\\', '/').startswith('/var/task')
)
FORCE_SUPABASE_MEDIA = os.environ.get('FORCE_SUPABASE_MEDIA', '').lower() in ('1', 'true', 'yes') or _on_serverless
USE_SUPABASE_MEDIA = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY and SUPABASE_STORAGE_BUCKET)

if FORCE_SUPABASE_MEDIA or USE_SUPABASE_MEDIA:
    # Siempre el backend de Supabase: si falta la key, falla con mensaje claro (no escribe en /var/task/media).
    _default_file_storage = 'store.storage_backends.SupabaseMediaStorage'
else:
    _default_file_storage = 'django.core.files.storage.FileSystemStorage'

STORAGES = {
    'default': {
        'BACKEND': _default_file_storage,
    },
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
    },
}

# Cache temporal de PDFs: en serverless usar /tmp (escribible)
if _on_serverless:
    PDF_CACHE_ROOT = Path('/tmp') / 'frozz_pdf_cache'
else:
    PDF_CACHE_ROOT = Path(os.environ.get('PDF_CACHE_ROOT', str(MEDIA_ROOT / 'quotations' / 'pdf_cache')))


# Default primary key field type
# https://docs.djangoproject.com/en/4.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mixlab-store',
        'TIMEOUT': 120,
    }
}

# Custom User Model (if using custom user)
# AUTH_USER_MODEL = 'accounts.User'

# Login URLs
LOGIN_URL = '/accounts/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/'

# REST Framework settings
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',
        'rest_framework.authentication.TokenAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticatedOrReadOnly',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20
}

# Telegram integration (alerts)
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', '')

# ---------------------------------------------------------------------------
# Facturación electrónica DIAN (Colombia)
# ---------------------------------------------------------------------------
DIAN_ENVIRONMENT = os.environ.get('DIAN_ENVIRONMENT', 'HABILITACION').strip().upper()
DIAN_SOFTWARE_ID = os.environ.get('DIAN_SOFTWARE_ID', 'TU_ID_DEL_SOFTWARE').strip()
DIAN_SOFTWARE_PIN = os.environ.get('DIAN_SOFTWARE_PIN', 'TU_PIN').strip()
DIAN_TEST_PREFIX = os.environ.get('DIAN_TEST_PREFIX', 'SETP').strip()
DIAN_TEST_FROM = int(os.environ.get('DIAN_TEST_FROM', '990000000'))
DIAN_TEST_TO = int(os.environ.get('DIAN_TEST_TO', '995000000'))
DIAN_TEST_TECHNICAL_KEY = os.environ.get(
    'DIAN_TEST_TECHNICAL_KEY',
    'fc8eac422eba16e22ffd8c6f94b3f40a6e38162c',
).strip()
DIAN_CERTIFICATE_PATH = os.environ.get('DIAN_CERTIFICATE_PATH', '').strip()
DIAN_CERTIFICATE_PASSWORD = os.environ.get('DIAN_CERTIFICATE_PASSWORD', '').strip()
DIAN_CERTIFICATE_BASE64 = os.environ.get('DIAN_CERTIFICATE_BASE64', '').strip()
DIAN_AUTO_EMIT_ON_PAYMENT = os.environ.get('DIAN_AUTO_EMIT_ON_PAYMENT', 'false').lower() in (
    '1', 'true', 'yes',
)
DIAN_WS_URL_HABILITACION = os.environ.get(
    'DIAN_WS_URL_HABILITACION',
    'https://vpfe-hab.dian.gov.co/WcfDianCustomerServices.svc',
).strip()
DIAN_WS_URL_PRODUCCION = os.environ.get(
    'DIAN_WS_URL_PRODUCCION',
    'https://vpfe.dian.gov.co/WcfDianCustomerServices.svc',
).strip()
DIAN_QR_URL_HABILITACION = os.environ.get(
    'DIAN_QR_URL_HABILITACION',
    'https://catalogo-vpfe-hab.dian.gov.co/document/searchqr?documentkey=',
).strip()
DIAN_QR_URL_PRODUCCION = os.environ.get(
    'DIAN_QR_URL_PRODUCCION',
    'https://catalogo-vpfe.dian.gov.co/document/searchqr?documentkey=',
).strip()
DIAN_RESOLUTION_NUMBER = os.environ.get('DIAN_RESOLUTION_NUMBER', '18760000001').strip()
DIAN_RESOLUTION_FROM = os.environ.get('DIAN_RESOLUTION_FROM', '2019-01-19').strip()
DIAN_RESOLUTION_TO = os.environ.get('DIAN_RESOLUTION_TO', '2030-01-19').strip()
DIAN_TEST_SET_ID = os.environ.get('DIAN_TEST_SET_ID', '').strip()
DIAN_HAB_INVOICES = int(os.environ.get('DIAN_HAB_INVOICES', '30'))
DIAN_HAB_CREDIT_NOTES = int(os.environ.get('DIAN_HAB_CREDIT_NOTES', '10'))
DIAN_HAB_DEBIT_NOTES = int(os.environ.get('DIAN_HAB_DEBIT_NOTES', '10'))

# GOWA: el inbox lee el historial aquí. Supabase solo guarda metadatos.
GOWA_BASE_URL = os.environ.get(
    'GOWA_BASE_URL',
    'https://automations-gowa.8rktet.easypanel.host',
).strip()
GOWA_BASIC_USER = os.environ.get('GOWA_BASIC_USER', '').strip()
GOWA_BASIC_PASSWORD = os.environ.get('GOWA_BASIC_PASSWORD', '')
GOWA_DEVICE_ID = os.environ.get('GOWA_DEVICE_ID', '').strip()
# Secreto HMAC del webhook de GOWA. Vacío: el receptor acepta el aviso, pero conviene configurarlo.
GOWA_WEBHOOK_SECRET = os.environ.get('GOWA_WEBHOOK_SECRET', '').strip()

# ElevenLabs: análisis y nota de voz para contactos nuevos. La clave no va en el repo.
ELEVENLABS_API_KEY = (
    os.environ.get('ELEVENLABS_API_KEY', '')
    or os.environ.get('ELEVENLABS-API-KEY', '')
).strip()
ELEVENLABS_VOICE_ID = (
    os.environ.get('ELEVENLABS_VOICE_ID', '')
    or os.environ.get('ID_VOICE', '')
    or 'qIvdA6Hd1V5csJbzlVbN'
).strip()
ELEVENLABS_AGENT_ID = os.environ.get('ELEVENLABS_AGENT_ID', '').strip()

# Grupo de WhatsApp "Errores y Seguimientos". El entorno puede reemplazar este ID.
N8N_WHATSAPP_GROUP_ID = os.environ.get(
    'N8N_WHATSAPP_GROUP_ID',
    '120363416379956063@g.us',
).strip()

# Comandos con barra del inbox. Cambiar esta lista para personalizar los textos.
INBOX_SLASH_COMMANDS = [
    {
        'cmd': '/saludo',
        'label': 'Saludo',
        'text': 'Hola, gracias por escribir a MixLab. ¿En qué te podemos ayudar?',
    },
    {
        'cmd': '/gracias',
        'label': 'Gracias',
        'text': 'Gracias por tu mensaje. Quedamos atentos a cualquier otra consulta.',
    },
    {
        'cmd': '/horario',
        'label': 'Horario',
        'text': 'Nuestro horario de atención es de lunes a viernes, de 8:00 a. m. a 5:00 p. m.',
    },
    {
        'cmd': '/catalogo',
        'label': 'Catálogo',
        'text': 'Te comparto nuestro catálogo. Si quieres, te indico disponibilidad y precios.',
    },
]
