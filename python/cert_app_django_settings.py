"""Minimal Django settings for the OUMV certification app.

Nothing is installed that the certificate does not need: no admin, no sessions,
no templates. The SQLite database lives outside the workspace so the §4.1
workspace digest never sees database churn.
"""

import os
import tempfile

DB_DIR = os.environ.get("TOKENSAFE_CERT_DB_DIR") or tempfile.mkdtemp(prefix="oumv-django-db-")

SECRET_KEY = "certification-only-key-not-a-secret"
DEBUG = False
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "testserver"]

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
]
MIDDLEWARE = ["django.middleware.common.CommonMiddleware"]
ROOT_URLCONF = "cert_app_django_urls"
WSGI_APPLICATION = "cert_app_django.application"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(DB_DIR, "django.sqlite3"),
    }
}
