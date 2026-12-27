import json
import ssl
import time
import urllib.error
import urllib.request

import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "frozz.settings")
django.setup()

from django.db import connection

payload = {
    "id_solicitud": "prueba-supabase-20261227-1500",
    "canal": "IA para negocios",
    "tema": "Prueba de guardado en Supabase",
    "guion_completo": "Guion de prueba para verificar el guardado.",
    "escenas": [
        {
            "n": 1,
            "duracion_seg": 8,
            "voz": "Bienvenidos a la prueba de Supabase.",
            "texto_en_pantalla": "Prueba",
            "prompt_visual": "Escena de prueba para copiar el prompt visual",
            "continuidad": "inicio",
            "transicion": "corte",
            "sonido": "ambiente suave",
        }
    ],
    "titulo": "Prueba Supabase Pablito",
    "descripcion": "Descripcion de prueba",
    "etiquetas": ["prueba", "supabase"],
    "estilo_visual": "limpio",
    "musica": "suave",
    "personajes_y_elementos": {"narrador": "voz principal"},
    "notas_editor": "Prueba de publicacion",
    "contenido_sintetico": True,
}

data = json.dumps(payload).encode("utf-8")
ctx = ssl._create_unverified_context()
url = "https://automations-n8n.8rktet.easypanel.host/webhook/pablito-callback"
req = urllib.request.Request(
    url,
    data=data,
    method="POST",
    headers={"Content-Type": "application/json"},
)
try:
    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
        print("STATUS", resp.status)
        print("BODY", resp.read().decode("utf-8", errors="replace"))
except urllib.error.HTTPError as exc:
    print("STATUS", exc.code)
    print("BODY", exc.read().decode("utf-8", errors="replace"))

time.sleep(4)

with connection.cursor() as cursor:
    cursor.execute(
        """
        select id, id_solicitud, canal, tema, titulo, etiquetas,
               personajes_y_elementos, estado
        from public.videos
        where id_solicitud = %s
        order by id
        """,
        [payload["id_solicitud"]],
    )
    print("VIDEOS")
    for row in cursor.fetchall():
        print(row)

    cursor.execute(
        """
        select id, id_solicitud, n, duracion_seg, prompt_visual, hecho
        from public.escenas
        where id_solicitud = %s
        order by id
        """,
        [payload["id_solicitud"]],
    )
    print("ESCENAS")
    for row in cursor.fetchall():
        print(row)

    cursor.execute(
        """
        select id, id_solicitud, left(payload, 80)
        from public.errores
        where id_solicitud = %s
        order by id
        """,
        [payload["id_solicitud"]],
    )
    print("ERRORES")
    rows = cursor.fetchall()
    if not rows:
        print("(none)")
    for row in rows:
        print(row)
