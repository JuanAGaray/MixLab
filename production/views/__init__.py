from production.views.dashboard import dashboard
from production.views.formulas import (
    formula_create,
    formula_detail,
    formula_edit,
    formula_list,
    formula_publish,
    formula_scale_preview,
)
from production.views.prep import (
    order_cancel,
    order_detail,
    order_list,
    prep_finish,
    prep_home,
    prep_wizard,
)
from production.views.raw_materials import (
    adjustment_create,
    material_create,
    material_detail,
    material_edit,
    material_list,
    movement_list,
    purchase_create,
    supplier_create,
    supplier_list,
)

__all__ = [
    'dashboard',
    'material_list', 'material_create', 'material_edit', 'material_detail',
    'supplier_list', 'supplier_create',
    'purchase_create', 'adjustment_create', 'movement_list',
    'formula_list', 'formula_create', 'formula_edit', 'formula_detail',
    'formula_publish', 'formula_scale_preview',
    'prep_home', 'prep_wizard', 'prep_finish',
    'order_list', 'order_detail', 'order_cancel',
]
