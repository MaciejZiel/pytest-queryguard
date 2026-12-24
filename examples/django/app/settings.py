SECRET_KEY = "example"
INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "app",
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
MIGRATION_MODULES = {"app": None}
