import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "frozz.settings")
django.setup()

from django.contrib.auth import get_user_model
from django.test import Client

User = get_user_model()
juan = User.objects.get(username="JuanGaray")
other = User.objects.get(username="WaldyrAdmin")

anon = Client()
anon_response = anon.get("/videos/juan/")
print("ANON", anon_response.status_code, anon_response.get("Location", ""))

other_client = Client()
other_client.force_login(other)
other_response = other_client.get("/videos/juan/")
print("OTHER", other_response.status_code)

juan_client = Client()
juan_client.force_login(juan)
juan_response = juan_client.get("/videos/juan/")
print("JUAN", juan_response.status_code)
body = juan_response.content.decode("utf-8", errors="replace")
print("HAS_TITLE", "Videos" in body)
print("NOINDEX", "noindex" in body)
