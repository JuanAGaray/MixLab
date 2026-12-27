from functools import wraps

from django.contrib.auth.decorators import login_required
from django.db import connection
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

YOUTUBE_OWNER = "JuanGaray"
VIDEO_STATES = ("Pendiente", "Generando", "Editado", "Publicado")


def juan_only(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.user.username != YOUTUBE_OWNER:
            raise Http404()
        return view(request, *args, **kwargs)

    return wrapped


def _rows(sql, params=None):
    with connection.cursor() as cursor:
        cursor.execute(sql, params or [])
        columns = [col[0] for col in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]


@juan_only
def youtube_videos(request):
    videos = _rows(
        """
        select id, id_solicitud, fecha, canal, tema, titulo, guion_completo,
               descripcion, etiquetas, estilo_visual, musica,
               personajes_y_elementos, notas_editor, estado
        from public.videos
        order by id desc
        """
    )
    scenes = _rows(
        """
        select id, id_solicitud, n, duracion_seg, voz, texto_en_pantalla,
               prompt_visual, continuidad, transicion, sonido, hecho
        from public.escenas
        order by id_solicitud, n, id
        """
    )
    scenes_by_request = {}
    for scene in scenes:
        scenes_by_request.setdefault(scene["id_solicitud"], []).append(scene)
    for video in videos:
        video["escenas"] = scenes_by_request.get(video["id_solicitud"], [])
    return render(
        request,
        "store/youtube_videos.html",
        {"videos": videos, "states": VIDEO_STATES},
    )


@juan_only
@require_POST
def youtube_video_estado(request):
    try:
        video_id = int(request.POST.get("id") or "")
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "Video inválido"}, status=400)
    estado = (request.POST.get("estado") or "").strip()
    if estado not in VIDEO_STATES:
        return JsonResponse({"ok": False, "error": "Estado inválido"}, status=400)
    with connection.cursor() as cursor:
        cursor.execute(
            "update public.videos set estado = %s where id = %s",
            [estado, video_id],
        )
        if cursor.rowcount != 1:
            return JsonResponse({"ok": False, "error": "Video no encontrado"}, status=404)
    return JsonResponse({"ok": True, "estado": estado})


@juan_only
@require_POST
def youtube_escena_hecho(request):
    try:
        scene_id = int(request.POST.get("id") or "")
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "Escena inválida"}, status=400)
    hecho = (request.POST.get("hecho") or "").strip().lower() in ("1", "true", "on", "yes")
    with connection.cursor() as cursor:
        cursor.execute(
            "update public.escenas set hecho = %s where id = %s",
            [hecho, scene_id],
        )
        if cursor.rowcount != 1:
            return JsonResponse({"ok": False, "error": "Escena no encontrada"}, status=404)
    return JsonResponse({"ok": True, "hecho": hecho})
