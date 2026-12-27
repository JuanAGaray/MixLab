import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "frozz.settings")
django.setup()

from django.contrib.auth import get_user_model
from django.test import Client

User = get_user_model()
client = Client()
client.force_login(User.objects.get(username="JuanGaray"))
response = client.get("/videos/juan/")
body = response.content.decode("utf-8", errors="replace")
print("STATUS", response.status_code)
print("HAS_TEST_VIDEO", "Prueba Supabase Pablito" in body)
print("HAS_PROMPT", "Escena de prueba para copiar el prompt visual" in body)
print("HAS_COPY", "Copiar prompt visual" in body)
print("HAS_STATE", "Pendiente" in body)
print("HAS_HECHO", "Hecho" in body)
