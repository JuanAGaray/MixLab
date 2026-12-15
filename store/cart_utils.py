from decimal import Decimal

from .models import Product, ProductVariation


def session_cart_key(product_id, variation_id=None):
    if variation_id:
        return f'{int(product_id)}v{int(variation_id)}'
    return str(int(product_id))


def parse_session_cart_key(key):
    s = str(key)
    if 'v' in s:
        pid, vid = s.split('v', 1)
        return int(pid), int(vid)
    return int(s), None


class SessionCartItem:
    def __init__(self, product, quantity, variation=None, key=None):
        self.product = product
        self.quantity = int(quantity)
        self.variation = variation
        self.id = key or session_cart_key(product.id, getattr(variation, 'id', None))

    @property
    def unit_price(self):
        if self.variation:
            return Decimal(str(self.variation.final_price or 0))
        return self.product.selling_price

    @property
    def subtotal(self):
        return self.unit_price * self.quantity

    @property
    def display_name(self):
        if self.variation:
            return f'{self.product.name} · {self.variation.value}'
        return self.product.name


def iter_session_cart(session_cart):
    if not isinstance(session_cart, dict) or not session_cart:
        return [], Decimal('0.00'), 0

    parsed = []
    pids = []
    vids = []
    for key, qty in session_cart.items():
        try:
            pid, vid = parse_session_cart_key(key)
            q = int(qty)
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        parsed.append((str(key), pid, vid, q))
        pids.append(pid)
        if vid:
            vids.append(vid)

    products = Product.objects.filter(id__in=pids, available=True).in_bulk()
    variations = (
        ProductVariation.objects.filter(id__in=vids).select_related('product').in_bulk()
        if vids else {}
    )

    items = []
    total = Decimal('0.00')
    count = 0
    for key, pid, vid, q in parsed:
        product = products.get(pid)
        if not product:
            continue
        variation = variations.get(vid) if vid else None
        if vid and not variation:
            continue
        item = SessionCartItem(product, q, variation, key)
        items.append(item)
        total += item.subtotal
        count += q
    return items, total, count


def resolve_variation(product, raw_id):
    if not raw_id:
        return None
    try:
        vid = int(raw_id)
    except (TypeError, ValueError):
        return None
    return ProductVariation.objects.filter(id=vid, product=product).first()
