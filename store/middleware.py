from store.error_alerts import notify_system_error


class SystemErrorAlertMiddleware:
    """Avisa excepciones no capturadas de las vistas. No oculta el error."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        where = getattr(request, 'path', '') or 'vista'
        notify_system_error(type(exception).__name__, where, str(exception))
        return None
