from decimal import Decimal

from django.core.cache import cache

from .cart_utils import iter_session_cart
from .models import Cart, Category, SiteSettings, SidebarBanner, PromoBanner


def cart(request):
    """Add cart to context"""
    if request.user.is_authenticated:
        cart_obj, created = Cart.objects.get_or_create(user=request.user)
        items = list(cart_obj.items.select_related('product', 'variation'))
        return {
            'cart': cart_obj,
            'cart_item_count': sum(item.quantity for item in items),
            'cart_total': sum((item.subtotal for item in items), Decimal('0.00')),
            'session_cart_items': None,
        }
    session_cart = request.session.get('cart', {})
    cart_items, cart_total, cart_item_count = iter_session_cart(session_cart)
    return {
        'cart': None,
        'cart_item_count': cart_item_count,
        'cart_total': cart_total,
        'session_cart_items': cart_items,
    }


def categories(request):
    """Add categories to context"""
    cats = cache.get('nav_categories')
    if cats is None:
        cats = list(Category.objects.only('id', 'name', 'slug').order_by('name'))
        cache.set('nav_categories', cats, 300)
    return {'categories': cats}


def site_settings(request):
    """Configuración global: contacto, redes, WhatsApp, banners."""
    payload = cache.get('site_chrome')
    if payload is None:
        payload = {
            'site_settings': SiteSettings.load(),
            'sidebar_banners': list(
                SidebarBanner.objects.filter(is_active=True).order_by('sort_order', '-created_at')[:4]
            ),
            'promo_banners': list(
                PromoBanner.objects.filter(is_active=True).order_by('sort_order', '-created_at')[:3]
            ),
        }
        cache.set('site_chrome', payload, 120)
    return payload

