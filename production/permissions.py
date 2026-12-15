"""Grupos production_admin / production_operator."""
from functools import wraps

from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.contrib.admin.views.decorators import staff_member_required

GROUP_ADMIN = 'production_admin'
GROUP_OPERATOR = 'production_operator'


def ensure_production_groups():
    Group.objects.get_or_create(name=GROUP_ADMIN)
    Group.objects.get_or_create(name=GROUP_OPERATOR)


def user_is_production_admin(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if user.groups.filter(name=GROUP_ADMIN).exists():
        return True
    # Bootstrap: staff sin grupo de producción = admin
    if user.is_staff and not user.groups.filter(name__in=[GROUP_ADMIN, GROUP_OPERATOR]).exists():
        return True
    return False


def user_is_production_operator(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user_is_production_admin(user):
        return True
    return user.groups.filter(name=GROUP_OPERATOR).exists() or user.is_staff


def production_admin_required(view_func):
    @staff_member_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        ensure_production_groups()
        if not user_is_production_admin(request.user):
            raise PermissionDenied('Se requiere permiso de administrador de producción.')
        return view_func(request, *args, **kwargs)
    return _wrapped


def production_operator_required(view_func):
    @staff_member_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        ensure_production_groups()
        if not user_is_production_operator(request.user):
            raise PermissionDenied('Se requiere acceso de producción.')
        return view_func(request, *args, **kwargs)
    return _wrapped
