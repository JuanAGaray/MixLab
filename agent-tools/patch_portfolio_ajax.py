# -*- coding: utf-8 -*-
from pathlib import Path
import re

path = Path('store/views.py')
text = path.read_text(encoding='utf-8')
start = text.index('def portfolio_manage(request):')
end = text.index('\ndef portfolio_public(request):', start)
before = text[:start]
block = text[start:end]
after = text[end:]

helper = '''def _portfolio_manage_respond(request, ok: bool, message: str, *, reload: bool = False, level: str = 'success'):
    """Respuesta unificada para POST del editor de portafolio (AJAX o redirect)."""
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if is_ajax:
        return JsonResponse({'ok': bool(ok), 'message': message or '', 'reload': bool(reload)})
    if ok:
        if level == 'warning':
            messages.warning(request, message)
        else:
            messages.success(request, message)
    elif message:
        messages.error(request, message)
    return redirect('store:portfolio_manage')


'''

# Insert helper before portfolio_manage if missing
if '_portfolio_manage_respond' not in before[-800:]:
    # place just before def portfolio_manage
    pass

new_block = block

# Replace success+redirect patterns
patterns = [
    # messages.error + redirect
    (
        re.compile(
            r"messages\.error\(request,\s*(.+?)\)\s*\n\s*return redirect\('store:portfolio_manage'\)",
            re.S,
        ),
        r"return _portfolio_manage_respond(request, False, \1)",
    ),
    # messages.success + redirect
    (
        re.compile(
            r"messages\.success\(request,\s*(.+?)\)\s*\n\s*return redirect\('store:portfolio_manage'\)",
            re.S,
        ),
        r"return _portfolio_manage_respond(request, True, \1)",
    ),
    # messages.warning + redirect
    (
        re.compile(
            r"messages\.warning\(request,\s*(.+?)\)\s*\n\s*return redirect\('store:portfolio_manage'\)",
            re.S,
        ),
        r"return _portfolio_manage_respond(request, True, \1, reload=True, level='warning')",
    ),
]

for rx, repl in patterns:
    new_block = rx.sub(repl, new_block)

# Bare redirects after success messages already handled; remaining bare redirects
# (e.g. remove_* when nothing to do, or after success message on same line blocks)
# Handle: messages.success(...)\n            return redirect  already done
# Remaining: return redirect without message — keep as respond ok empty? or reload
new_block = new_block.replace(
    "return redirect('store:portfolio_manage')",
    "return _portfolio_manage_respond(request, True, 'Listo.', reload=True)",
)

# Fix save_content tail that used if error: messages.error else success then respond
# After first pass it may look wrong. Check save_content ending.
# Pattern:
#        if error:
#            messages.error(request, error)
#        else:
#            settings_obj.save(...)
#            messages.success(request, '...')
#        return _portfolio_manage_respond(...)
# First pass would only convert messages.error+return if they were consecutive.
# The save_content block was:
#        if error:
#            messages.error(request, error)
#        else:
#            settings_obj.save(...)
#            messages.success(...)
#        return redirect
# After replace of bare redirect -> respond Listo, and success/error not converted.

tail_rx = re.compile(
    r"if error:\n"
    r"\s*messages\.error\(request, error\)\n"
    r"\s*else:\n"
    r"\s*settings_obj\.save\(update_fields=list\(dict\.fromkeys\(update_fields\)\)\)\n"
    r"\s*messages\.success\(request, 'Contenido del portafolio guardado\.'\)\n"
    r"\s*return _portfolio_manage_respond\(request, True, 'Listo\.', reload=True\)",
)
tail_repl = (
    "if error:\n"
    "            return _portfolio_manage_respond(request, False, error)\n"
    "        settings_obj.save(update_fields=list(dict.fromkeys(update_fields)))\n"
    "        return _portfolio_manage_respond(request, True, 'Contenido del portafolio guardado.')"
)
new_block, n_tail = tail_rx.subn(tail_repl, new_block)
print('tail fixed', n_tail)

# Mark create/delete/remove as reload=True
reload_actions = [
    "creado.'",
    "eliminado.'",
    "eliminada.'",
    "Foto agregada a la galería.'",
    "PDF interno eliminado.'",
    "Miniatura OG eliminada.'",
    "Imagen hero eliminada.'",
    "Video hero eliminado.'",
    "Imagen de experiencia eliminada.'",
]
for msg in reload_actions:
    needle = f"return _portfolio_manage_respond(request, True, f'Paquete “{{pkg.title}}” creado.')"
# Better: after True responses for add/delete, set reload=True via targeted replaces

replacements = [
    (
        "return _portfolio_manage_respond(request, True, f'Paquete “{pkg.title}” creado.')",
        "return _portfolio_manage_respond(request, True, f'Paquete “{pkg.title}” creado.', reload=True)",
    ),
    (
        "return _portfolio_manage_respond(request, True, f'Paquete “{title}” eliminado.', reload=True, level='warning')",
        "return _portfolio_manage_respond(request, True, f'Paquete “{title}” eliminado.', reload=True, level='warning')",
    ),
    (
        "return _portfolio_manage_respond(request, True, f'Adicional “{addon.title}” creado.')",
        "return _portfolio_manage_respond(request, True, f'Adicional “{addon.title}” creado.', reload=True)",
    ),
    (
        "return _portfolio_manage_respond(request, True, 'Foto agregada a la galería.')",
        "return _portfolio_manage_respond(request, True, 'Foto agregada a la galería.', reload=True)",
    ),
    (
        "return _portfolio_manage_respond(request, True, 'PDF interno eliminado.')",
        "return _portfolio_manage_respond(request, True, 'PDF interno eliminado.', reload=True)",
    ),
    (
        "return _portfolio_manage_respond(request, True, 'Miniatura OG eliminada.')",
        "return _portfolio_manage_respond(request, True, 'Miniatura OG eliminada.', reload=True)",
    ),
    (
        "return _portfolio_manage_respond(request, True, 'Imagen hero eliminada.')",
        "return _portfolio_manage_respond(request, True, 'Imagen hero eliminada.', reload=True)",
    ),
    (
        "return _portfolio_manage_respond(request, True, 'Video hero eliminado.')",
        "return _portfolio_manage_respond(request, True, 'Video hero eliminado.', reload=True)",
    ),
    (
        "return _portfolio_manage_respond(request, True, 'Imagen de experiencia eliminada.')",
        "return _portfolio_manage_respond(request, True, 'Imagen de experiencia eliminada.', reload=True)",
    ),
]
for a, b in replacements:
    if a in new_block:
        new_block = new_block.replace(a, b)
        print('replaced', a[:60])
    else:
        print('MISSING', a[:80])

# Also remove_* that became "Listo." when only redirect without message after empty if
# Those are fine with reload=True Listo

path.write_text(before + helper + new_block + after, encoding='utf-8')
print('OK wrote', path)
print('respond count', new_block.count('_portfolio_manage_respond'))
print('remaining redirect', new_block.count("redirect('store:portfolio_manage')"))
print('remaining messages', new_block.count('messages.'))
