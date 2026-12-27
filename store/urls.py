from django.urls import path
from . import event_supply, inbox_views, new_lead_voice
from . import views
from . import youtube_views
from . import managers_views
from . import service_review_views
from . import flow_diagram_views
from .dian import views as dian_views

app_name = 'store'

urlpatterns = [
    path('', views.home, name='home'),
    path('videos/juan/', youtube_views.youtube_videos, name='youtube_videos'),
    path('videos/juan/estado/', youtube_views.youtube_video_estado, name='youtube_video_estado'),
    path('videos/juan/hecho/', youtube_views.youtube_escena_hecho, name='youtube_escena_hecho'),
    path('about/', views.about, name='about'),
    path('privacy/', views.privacy_policy, name='privacy_policy'),
    path('normatividad/', views.normatividad, name='normatividad'),
    path('requisitos/', views.requisitos, name='requisitos'),
    path('alianza/', views.alianzas, name='alianzas'),
    path('alianza/biztra/', views.alianza_biztra, name='alianza_biztra'),
    path('alianza/drinzz/', views.alianza_drinzz, name='alianza_drinzz'),
    path('alianza/drinzz/contrato.pdf', views.drinzz_contract_pdf, name='drinzz_contract_pdf'),
    path('alianza-biztra/', views.alianza_biztra, name='alianza_biztra_legacy'),
    path('eventos/', views.event_landing, name='event_landing'),
    path('eventos/paquete-de-mesa/', views.paquete_mesa_landing, name='paquete_mesa_landing'),
    path('eventos/<slug:slug>/', views.event_landing_combo, name='event_landing_combo'),
    path('products/', views.product_list, name='product_list'),
    path('products/<slug:slug>/', views.product_detail, name='product_detail'),
    path('portafolio/', views.portfolio_public, name='portfolio_public'),
    path('portafolio/sabores/', views.portfolio_event_flavors, name='portfolio_event_flavors'),
    path('asesor/<str:token>/', views.advisor_client_form, name='advisor_client_form'),
    path('inventory/asesor/', views.advisor_invite_list, name='advisor_invite_list'),
    path('inventory/portafolio/', views.portfolio_manage, name='portfolio_manage'),
    path('preparacion/', views.prep_public, name='prep_public'),
    path('inventory/preparacion/', views.prep_manage, name='prep_manage'),

    # Diagramas de flujo (Mermaid)
    path('flujos/', flow_diagram_views.flow_diagram_public_list, name='flow_diagram_public_list'),
    path('flujos/<slug:slug>/', flow_diagram_views.flow_diagram_public_detail, name='flow_diagram_public_detail'),
    path('manager/flujos/', flow_diagram_views.flow_diagram_list, name='flow_diagram_list'),
    path('manager/flujos/nuevo/', flow_diagram_views.flow_diagram_create, name='flow_diagram_create'),
    path('manager/flujos/<int:pk>/editar/', flow_diagram_views.flow_diagram_edit, name='flow_diagram_edit'),
    path('manager/flujos/<int:pk>/publicar/', flow_diagram_views.flow_diagram_publish, name='flow_diagram_publish'),
    path('manager/flujos/<int:pk>/eliminar/', flow_diagram_views.flow_diagram_delete, name='flow_diagram_delete'),
    path('calculadora/', views.water_calculator, name='water_calculator'),
    path('cart/', views.cart, name='cart'),
    path('cart/add/<int:product_id>/', views.add_to_cart, name='add_to_cart'),
    path('cart/update/<str:item_id>/', views.update_cart_item, name='update_cart_item'),
    path('cart/remove/<str:item_id>/', views.remove_from_cart, name='remove_from_cart'),
    path('checkout/', views.checkout, name='checkout'),
    path('checkout/guest/', views.guest_checkout, name='guest_checkout'),
    path('checkout/guest/login/', views.guest_checkout_login, name='guest_checkout_login'),
    path('orders/', views.order_list, name='order_list'),
    path('orders/<int:order_id>/', views.order_detail, name='order_detail'),
    path('favorites/toggle/<int:product_id>/', views.favorite_toggle, name='favorite_toggle'),
    path('cotizacion/', views.quotation, name='quotation'),
    path('cotizaciones/', views.quotation_list, name='quotation_list'),
    path('cotizaciones/ajax/set-status/', views.quotation_ajax_set_status, name='quotation_ajax_set_status'),
    path('cotizaciones/ajax/sections/', views.quotation_ajax_list_sections, name='quotation_ajax_list_sections'),
    path('cotizaciones/<int:quotation_id>/', views.quotation_detail, name='quotation_detail'),
    path(
        'cotizaciones/<int:quotation_id>/ajax/extras/',
        views.quotation_ajax_detail_extras,
        name='quotation_ajax_detail_extras',
    ),
    path('cotizaciones/<int:quotation_id>/agendar/', views.quotation_schedule, name='quotation_schedule'),
    path('cotizaciones/<int:quotation_id>/wa/enviar/', views.quotation_wa_share, name='quotation_wa_share'),
    path('cotizaciones/<int:quotation_id>/wa/recordatorio-pago/', views.quotation_wa_payment_reminder, name='quotation_wa_payment_reminder'),
    path('cotizaciones/<int:quotation_id>/wa/comprobante-pago/', views.quotation_wa_payment_proof, name='quotation_wa_payment_proof'),
    path('cotizaciones/<int:quotation_id>/editar/', views.quotation_edit, name='quotation_edit'),
    path('cotizaciones/<int:quotation_id>/editar/cancelar/', views.quotation_edit_cancel, name='quotation_edit_cancel'),
    path('cotizaciones/<int:quotation_id>/pdf/', views.quotation_pdf, name='quotation_pdf'),
    path('cotizaciones/<int:quotation_id>/pdf/file/', views.quotation_pdf_file, name='quotation_pdf_file'),
    path('cotizaciones/<int:quotation_id>/factura/', views.quotation_invoice_download, name='quotation_invoice_download'),
    path('cotizaciones/<int:quotation_id>/cuenta-cobro/', views.quotation_cuenta_cobro, name='quotation_cuenta_cobro'),
    path('cotizaciones/<int:quotation_id>/fe/', dian_views.quotation_dian_invoice, name='quotation_dian_invoice'),
    path('cotizaciones/<int:quotation_id>/fe/emitir/', dian_views.quotation_dian_invoice_emit, name='quotation_dian_invoice_emit'),
    path('cotizaciones/<int:quotation_id>/fe/xml/', dian_views.quotation_dian_invoice_xml, name='quotation_dian_invoice_xml'),
    path('cotizaciones/<int:quotation_id>/fe/pdf/', dian_views.quotation_dian_invoice_pdf, name='quotation_dian_invoice_pdf'),
    path('cotizaciones/<int:quotation_id>/contrato-alquiler/', views.quotation_rental_contract, name='quotation_rental_contract'),
    path('cotizaciones/<int:quotation_id>/requisitos-contrato/', views.quotation_rental_requirements, name='quotation_rental_requirements'),
    path('cotizaciones/<int:quotation_id>/remitir-requisitos/', views.quotation_client_onboarding_manage, name='quotation_client_onboarding_manage'),
    path('cotizaciones/<int:quotation_id>/enviar-resena/', service_review_views.quotation_review_manage, name='quotation_review_manage'),
    path('cotizaciones/<int:quotation_id>/canjear-bono/', service_review_views.quotation_redeem_bonus, name='quotation_redeem_bonus'),
    path('cotizaciones/resenas/', service_review_views.service_reviews_dashboard, name='service_reviews_dashboard'),

    # Reseña pública + bono
    path('resena/<uuid:token>/', service_review_views.service_review_unlock, name='service_review_unlock'),
    path('resena/<uuid:token>/formulario/', service_review_views.service_review_form, name='service_review_form'),
    path('resena/<uuid:token>/gracias/', service_review_views.service_review_thanks, name='service_review_thanks'),
    path('cotizaciones/<int:quotation_id>/partes-maquina/', views.quotation_machine_parts, name='quotation_machine_parts'),
    path('requisitos/<uuid:token>/', views.client_rental_requirements_unlock, name='client_rental_requirements_unlock'),
    path('requisitos/<uuid:token>/formulario/', views.client_rental_requirements_form, name='client_rental_requirements_form'),
    path('requisitos/<uuid:token>/listo/', views.client_rental_requirements_done, name='client_rental_requirements_done'),
    path('requisitos/<uuid:token>/contrato.pdf', views.client_rental_contract_pdf, name='client_rental_contract_pdf'),
    path('requisitos/<uuid:token>/ajax/reverse-geocode/', views.client_rental_requirements_geocode, name='client_rental_requirements_geocode'),
    path('requisitos/<uuid:token>/ajax/guardar/', views.client_rental_requirements_save, name='client_rental_requirements_save'),
    path('requisitos/<uuid:token>/ajax/finalizar/', views.client_rental_requirements_finalize, name='client_rental_requirements_finalize'),
    path('cotizaciones/<int:quotation_id>/acta-recepcion/', views.quotation_delivery_acta, name='quotation_delivery_acta'),
    path('cotizaciones/<int:quotation_id>/acta-recepcion/pdf/', views.quotation_delivery_acta_pdf, name='quotation_delivery_acta_pdf'),
    path('cotizaciones/ajax/reverse-geocode/', views.ajax_reverse_geocode, name='ajax_reverse_geocode'),
    path('cotizaciones/<int:quotation_id>/eliminar/', views.quotation_delete, name='quotation_delete'),
    path('cotizacion/ajax/add/', views.quotation_ajax_add, name='quotation_ajax_add'),
    path('cotizacion/ajax/add-custom/', views.quotation_ajax_add_custom, name='quotation_ajax_add_custom'),
    path('cotizacion/ajax/add-portfolio/', views.quotation_ajax_add_portfolio, name='quotation_ajax_add_portfolio'),
    path('cotizacion/ajax/remove/', views.quotation_ajax_remove, name='quotation_ajax_remove'),
    path('cotizacion/ajax/update-qty/', views.quotation_ajax_update_qty, name='quotation_ajax_update_qty'),
    path('cotizacion/ajax/update-discount/', views.quotation_ajax_update_discount, name='quotation_ajax_update_discount'),
    
    # MixLab Managers — ejecución y productividad
    path('inventory/inbox/', inbox_views.inbox, name='inbox'),
    path('inventory/inbox/aviso/', inbox_views.inbox_notify, name='inbox_notify'),
    path('inventory/inbox/gowa/', inbox_views.inbox_gowa_webhook, name='inbox_gowa_webhook'),
    path('inventory/inbox/eventos/', inbox_views.inbox_events, name='inbox_events'),
    path('inventory/inbox/novedades/', inbox_views.inbox_updates, name='inbox_updates'),
    path('inventory/inbox/archivo/<int:message_id>/', inbox_views.inbox_file, name='inbox_file'),
    path('inventory/inbox/chats/', inbox_views.inbox_chats, name='inbox_chats'),
    path('inventory/inbox/hilos/', inbox_views.inbox_threads, name='inbox_threads'),
    path('inventory/inbox/predeterminados/', inbox_views.inbox_presets, name='inbox_presets'),
    path('inventory/inbox/predeterminados/guardar/', inbox_views.inbox_preset_save, name='inbox_preset_save'),
    path('inventory/inbox/predeterminados/<int:preset_id>/borrar/', inbox_views.inbox_preset_delete, name='inbox_preset_delete'),
    path('inventory/inbox/predeterminados/<int:preset_id>/imagen/', inbox_views.inbox_preset_image, name='inbox_preset_image'),
    path('inventory/inbox/predeterminados/tarjeta/<int:image_id>/', inbox_views.inbox_preset_card_image, name='inbox_preset_card_image'),
    path(
        'inventory/inbox/<int:conversation_id>/predeterminado/<int:preset_id>/',
        inbox_views.inbox_preset_send,
        name='inbox_preset_send',
    ),
    path('inventory/inbox/<int:conversation_id>/', inbox_views.inbox, name='inbox_conversation'),
    path('inventory/inbox/<int:conversation_id>/contacto/', inbox_views.inbox_save_customer, name='inbox_save_customer'),
    path('inventory/inbox/<int:conversation_id>/relacionadas/', inbox_views.inbox_related, name='inbox_related'),
    path('inventory/inbox/<int:conversation_id>/asociar/', inbox_views.inbox_associate, name='inbox_associate'),
    path('inventory/inbox/<int:conversation_id>/grupo/', inbox_views.inbox_save_group, name='inbox_save_group'),
    path('inventory/inbox/<int:conversation_id>/workflow/', inbox_views.inbox_assign_workflow, name='inbox_assign_workflow'),
    path('inventory/inbox/<int:conversation_id>/enviar/', inbox_views.inbox_send, name='inbox_send'),
    path(
        'inventory/inbox/<int:conversation_id>/medio/<str:message_id>/',
        inbox_views.inbox_media,
        name='inbox_media',
    ),

    path('managers/', managers_views.managers_dashboard, name='managers_dashboard'),
    path('managers/decision/add/', managers_views.managers_decision_add, name='managers_decision_add'),
    path('managers/decision/undo/', managers_views.managers_decision_undo, name='managers_decision_undo'),
    path('managers/actividades/', managers_views.managers_activities, name='managers_activities'),
    path('managers/actividades/<int:activity_id>/', managers_views.managers_activity_detail, name='managers_activity_detail'),
    path('managers/actividades/<int:activity_id>/completar/', managers_views.managers_quick_complete, name='managers_quick_complete'),
    path('managers/resultados/', managers_views.managers_results, name='managers_results'),
    path('managers/admin/', managers_views.managers_admin, name='managers_admin'),

    # Manager - Clientes
    path('manager/clientes/', views.client_list, name='client_list'),
    path('manager/clientes/crear/', views.client_create, name='client_create'),
    path('manager/clientes/<int:client_id>/', views.client_detail, name='client_detail'),
    path('manager/clientes/<int:client_id>/editar/', views.client_edit, name='client_edit'),
    path('manager/clientes/<int:client_id>/eliminar/', views.client_delete, name='client_delete'),
    path('manager/clientes/<int:client_id>/generar-password/', views.client_generate_password, name='client_generate_password'),

    # Manager - Personal (vendedores / admins)
    path('manager/personal/', views.staff_user_list, name='staff_user_list'),
    path('manager/personal/crear/', views.staff_user_create, name='staff_user_create'),
    path('manager/personal/<int:user_id>/editar/', views.staff_user_edit, name='staff_user_edit'),
    path('manager/personal/<int:user_id>/desactivar/', views.staff_user_toggle_active, name='staff_user_toggle_active'),

    # Manager - Ventas
    path('manager/ventas/', views.sales_list, name='sales_list'),

    # Manager - Gastos y pagos
    path('manager/finanzas/', views.finance_list, name='finance_list'),
    path('contabilidad/', views.contabilidad_app, name='contabilidad_app'),
    path('contabilidad/historial/', views.contabilidad_historial, name='contabilidad_historial'),
    path('contabilidad/nuevo/', views.contabilidad_tipo, name='contabilidad_tipo'),
    path('contabilidad/nuevo/<slug:tipo>/', views.contabilidad_nuevo, name='contabilidad_nuevo'),
    path('manager/finanzas/<int:record_id>/eliminar/', views.finance_delete, name='finance_delete'),
    path('manager/leads-eventos/', views.event_leads_list, name='event_leads_list'),
    
    # Inventory routes
    path('inventory/', views.inventory_dashboard, name='inventory_dashboard'),
    path('inventory/equipos/', views.inventory_equipment, name='inventory_equipment'),
    path('inventory/paquetes/', views.inventory_packages, name='inventory_packages'),
    path(
        'inventory/portafolio-eventos/',
        views.event_portfolio_agenda,
        name='event_portfolio_agenda',
    ),
    path('inventory/products/', views.inventory_list, name='inventory_list'),
    path('inventory/products/create/', views.inventory_create, name='inventory_create'),
    path(
        'inventory/products/quick-create/',
        views.inventory_quick_create_product,
        name='inventory_quick_create_product',
    ),
    path('inventory/products/<int:product_id>/', views.inventory_detail, name='inventory_detail'),
    path('inventory/products/<int:product_id>/edit/', views.inventory_edit, name='inventory_edit'),
    path(
        'inventory/products/<int:product_id>/quick-edit/',
        views.inventory_quick_edit_product,
        name='inventory_quick_edit_product',
    ),
    path(
        'inventory/products/variation-sources/',
        views.inventory_variation_sources,
        name='inventory_variation_sources',
    ),
    path('inventory/products/<int:product_id>/delete/', views.inventory_delete, name='inventory_delete'),
    path('inventory/products/<int:product_id>/duplicate/', views.inventory_duplicate, name='inventory_duplicate'),
    path('inventory/products/<int:product_id>/toggle-available/', views.inventory_toggle_available, name='inventory_toggle_available'),
    
    # Product images
    path('inventory/products/<int:product_id>/add-image/', views.inventory_add_image, name='inventory_add_image'),
    path('inventory/products/<int:product_id>/delete-image/<int:image_id>/', views.inventory_delete_image, name='inventory_delete_image'),
    
    # Product variations
    path('inventory/products/<int:product_id>/add-variation/', views.inventory_add_variation, name='inventory_add_variation'),
    path('inventory/products/<int:product_id>/edit-variation/<int:variation_id>/', views.inventory_edit_variation, name='inventory_edit_variation'),
    path('inventory/products/<int:product_id>/delete-variation/<int:variation_id>/', views.inventory_delete_variation, name='inventory_delete_variation'),
    
    # Variation images
    path('inventory/products/<int:product_id>/variation/<int:variation_id>/add-image/', views.inventory_add_variation_image, name='inventory_add_variation_image'),
    path('inventory/products/<int:product_id>/variation/<int:variation_id>/delete-image/<int:image_id>/', views.inventory_delete_variation_image, name='inventory_delete_variation_image'),
    
    # Technical specs
    path('inventory/products/<int:product_id>/add-spec/', views.inventory_add_technical_spec, name='inventory_add_technical_spec'),
    path('inventory/products/<int:product_id>/edit-spec/<int:spec_id>/', views.inventory_edit_technical_spec, name='inventory_edit_technical_spec'),
    path('inventory/products/<int:product_id>/delete-spec/<int:spec_id>/', views.inventory_delete_technical_spec, name='inventory_delete_technical_spec'),
    
    # Product attributes
    path('inventory/products/<int:product_id>/add-attribute/', views.inventory_add_attribute, name='inventory_add_attribute'),
    path('inventory/products/<int:product_id>/edit-attribute/<int:attribute_id>/', views.inventory_edit_attribute, name='inventory_edit_attribute'),
    path('inventory/products/<int:product_id>/delete-attribute/<int:attribute_id>/', views.inventory_delete_attribute, name='inventory_delete_attribute'),
    
    # Categories
    path('inventory/categories/create/', views.inventory_create_category, name='inventory_create_category'),
    path(
        'inventory/categories/<int:category_id>/delete/',
        views.inventory_delete_category,
        name='inventory_delete_category',
    ),
    path('inventory/maquinas/', event_supply.machine_city_stock, name='machine_city_stock'),
    path('inventory/n8n/paquetes/', event_supply.n8n_event_packages, name='n8n_event_packages'),
    path('inventory/n8n/disponibilidad/', event_supply.n8n_machine_availability, name='n8n_machine_availability'),
    path('inventory/n8n/respuesta-voz/', new_lead_voice.n8n_new_lead_voice, name='n8n_new_lead_voice'),
    path('inventory/combos/create/', views.inventory_combo_create, name='inventory_combo_create'),
    path('inventory/combos/', views.inventory_combo_metrics, name='inventory_combo_metrics'),
    path(
        'inventory/combos/metricas-ajax/',
        views.inventory_combo_metrics_ajax,
        name='inventory_combo_metrics_ajax',
    ),
    path('inventory/combos/<int:combo_id>/', views.inventory_combo_detail, name='inventory_combo_detail'),
    path(
        'inventory/combos/<int:combo_id>/calendar-ajax/',
        views.inventory_combo_calendar_ajax,
        name='inventory_combo_calendar_ajax',
    ),
    path(
        'inventory/combos/<int:combo_id>/resumen-dia/',
        views.inventory_combo_day_summary_pdf,
        name='inventory_combo_day_summary_pdf',
    ),
    path(
        'inventory/combos/<int:combo_id>/hoja-dia/',
        views.inventory_combo_day_sheet,
        name='inventory_combo_day_sheet',
    ),
    path('inventory/combos/<int:combo_id>/edit/', views.inventory_combo_edit, name='inventory_combo_edit'),
    path('inventory/combos/<int:combo_id>/delete/', views.inventory_combo_delete, name='inventory_combo_delete'),
    path('inventory/combos/<int:combo_id>/toggle-available/', views.inventory_combo_toggle_available, name='inventory_combo_toggle_available'),
    path('inventory/combos/<int:combo_id>/agendar/', views.inventory_combo_schedule, name='inventory_combo_schedule'),
    path(
        'inventory/combos/bookings/<int:booking_id>/editar/',
        views.inventory_combo_booking_edit,
        name='inventory_combo_booking_edit',
    ),
    path(
        'inventory/combos/bookings/<int:booking_id>/eliminar/',
        views.inventory_combo_booking_delete,
        name='inventory_combo_booking_delete',
    ),
    path(
        'inventory/combos/bookings/<int:booking_id>/detalle-ajax/',
        views.inventory_combo_booking_detail_ajax,
        name='inventory_combo_booking_detail_ajax',
    ),
    path(
        'inventory/combos/bookings/<int:booking_id>/notas/',
        views.inventory_combo_booking_notes,
        name='inventory_combo_booking_notes',
    ),
    path(
        'inventory/combos/bookings/<int:booking_id>/operario/',
        views.inventory_combo_booking_operator,
        name='inventory_combo_booking_operator',
    ),
    path(
        'inventory/combos/bookings/<int:booking_id>/maquinas/',
        views.inventory_combo_booking_machines,
        name='inventory_combo_booking_machines',
    ),
    path(
        'inventory/operarios/crear/',
        views.inventory_field_operator_create,
        name='inventory_field_operator_create',
    ),
    path('inventory/combos/ajax/product-price/', views.inventory_combo_product_price, name='inventory_combo_product_price'),

    # Calculadora de dilución (admin)
    path('inventory/calculadora/', views.dilution_product_list, name='dilution_product_list'),
    path('inventory/calculadora/nuevo/', views.dilution_product_create, name='dilution_product_create'),
    path('inventory/calculadora/<int:item_id>/editar/', views.dilution_product_edit, name='dilution_product_edit'),
    path('inventory/calculadora/<int:item_id>/eliminar/', views.dilution_product_delete, name='dilution_product_delete'),

    # Configuración del sitio (contacto, redes, WA), views públicas y contrato Drinzz
    path('inventory/configuracion/views/', views.site_views_hub, name='site_views_hub'),
    path('inventory/configuracion-sitio/', views.site_settings_edit, name='site_settings_edit'),
    path('inventory/contrato-drinzz/', views.drinzz_contract_edit, name='drinzz_contract_edit'),
]
