from decimal import Decimal

from django.db.models import Sum
from django.shortcuts import render

from production.models import (
    InventoryMovement,
    ProductionOrder,
    RawMaterial,
    WasteRecord,
)
from production.permissions import production_operator_required, user_is_production_admin


@production_operator_required
def dashboard(request):
    materials = list(RawMaterial.objects.filter(is_active=True))
    low_stock = [m for m in materials if m.is_low_stock][:10]
    orders_qs = ProductionOrder.objects.all()
    ctx = {
        'is_admin': user_is_production_admin(request.user),
        'orders_total': orders_qs.count(),
        'orders_pending': orders_qs.filter(
            status__in=[ProductionOrder.STATUS_PENDING, ProductionOrder.STATUS_IN_PROGRESS]
        ).count(),
        'orders_finished': orders_qs.filter(status=ProductionOrder.STATUS_FINISHED).count(),
        'low_stock': low_stock,
        'low_stock_count': sum(1 for m in materials if m.is_low_stock),
        'materials_value': sum((m.qty_on_hand * m.avg_unit_cost for m in materials), Decimal('0')),
        'recent_orders': orders_qs.select_related('formula_version__formula', 'operator')[:8],
        'waste_qty': WasteRecord.objects.aggregate(s=Sum('quantity'))['s'] or Decimal('0'),
        'recent_movements': InventoryMovement.objects.select_related('material')[:8],
    }
    return render(request, 'production/dashboard.html', ctx)
