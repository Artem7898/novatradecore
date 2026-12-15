"""
ASGI config for config project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.0/howto/deployment/asgi/
"""

import os

from django.conf import settings
from django.core.asgi import get_asgi_application

from config.ingest import IngestApplication

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")

_django = get_asgi_application()
application = IngestApplication(_django, settings.NOVA_INGEST_WORKERS) if settings.NOVA_INGEST_WORKERS else _django
