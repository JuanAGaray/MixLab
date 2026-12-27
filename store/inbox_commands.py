"""Comandos con barra del inbox. Se pueden cambiar en INBOX_SLASH_COMMANDS."""

DEFAULT_SLASH_COMMANDS = [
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


def slash_commands():
    from django.conf import settings

    raw = getattr(settings, 'INBOX_SLASH_COMMANDS', None) or DEFAULT_SLASH_COMMANDS
    commands = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        cmd = str(item.get('cmd') or '').strip().lower()
        text = str(item.get('text') or '').strip()
        label = str(item.get('label') or cmd.lstrip('/')).strip()
        if not cmd.startswith('/') or not text or cmd in seen:
            continue
        seen.add(cmd)
        commands.append({'cmd': cmd, 'label': label or cmd, 'text': text})
    return commands


def expand_slash_command(text):
    value = str(text or '').strip()
    key = value.lower()
    for item in slash_commands():
        if item['cmd'] == key:
            return item['text']
    return value
