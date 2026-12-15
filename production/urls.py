from django.urls import path

from production import views

app_name = 'production'

urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    # Insumos
    path('insumos/', views.material_list, name='material_list'),
    path('insumos/nuevo/', views.material_create, name='material_create'),
    path('insumos/<int:pk>/', views.material_detail, name='material_detail'),
    path('insumos/<int:pk>/editar/', views.material_edit, name='material_edit'),
    path('proveedores/', views.supplier_list, name='supplier_list'),
    path('proveedores/nuevo/', views.supplier_create, name='supplier_create'),
    path('compras/nueva/', views.purchase_create, name='purchase_create'),
    path('ajustes/nuevo/', views.adjustment_create, name='adjustment_create'),
    path('movimientos/', views.movement_list, name='movement_list'),
    # Formulaciones
    path('formulaciones/', views.formula_list, name='formula_list'),
    path('formulaciones/nueva/', views.formula_create, name='formula_create'),
    path('formulaciones/<int:pk>/', views.formula_detail, name='formula_detail'),
    path('formulaciones/<int:pk>/editar/', views.formula_edit, name='formula_edit'),
    path('formulaciones/<int:pk>/publicar/', views.formula_publish, name='formula_publish'),
    path('formulaciones/<int:pk>/escalar/', views.formula_scale_preview, name='formula_scale'),
    # Preparaciones
    path('preparaciones/', views.prep_home, name='prep_home'),
    path('preparaciones/formula/<int:formula_id>/', views.prep_wizard, name='prep_wizard'),
    path('preparaciones/orden/<int:pk>/finalizar/', views.prep_finish, name='prep_finish'),
    path('ordenes/', views.order_list, name='order_list'),
    path('ordenes/<int:pk>/', views.order_detail, name='order_detail'),
    path('ordenes/<int:pk>/cancelar/', views.order_cancel, name='order_cancel'),
]
