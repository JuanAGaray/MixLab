from django.contrib import admin

from production import models as m


@admin.register(m.UnitOfMeasure)
class UnitOfMeasureAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'dimension', 'to_base_factor', 'is_active')


@admin.register(m.Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ('name', 'nit', 'is_active')


class LotInline(admin.TabularInline):
    model = m.RawMaterialLot
    extra = 0


@admin.register(m.RawMaterial)
class RawMaterialAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'category', 'qty_on_hand', 'avg_unit_cost', 'is_active')
    list_filter = ('category', 'is_active')
    search_fields = ('code', 'name')
    inlines = [LotInline]


@admin.register(m.InventoryMovement)
class InventoryMovementAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'material', 'movement_type', 'quantity', 'unit_cost')
    list_filter = ('movement_type',)
    readonly_fields = [f.name for f in m.InventoryMovement._meta.fields]

    def has_delete_permission(self, request, obj=None):
        return False


class PurchaseLineInline(admin.TabularInline):
    model = m.PurchaseEntryLine
    extra = 1


@admin.register(m.PurchaseEntry)
class PurchaseEntryAdmin(admin.ModelAdmin):
    list_display = ('id', 'purchased_at', 'supplier', 'total_cost', 'inventory_applied')
    inlines = [PurchaseLineInline]


class DraftIngredientInline(admin.TabularInline):
    model = m.FormulaIngredient
    fk_name = 'formula'
    extra = 1


@admin.register(m.Formula)
class FormulaAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'status', 'base_qty', 'estimated_cost')
    list_filter = ('status',)
    inlines = [DraftIngredientInline]


@admin.register(m.FormulaVersion)
class FormulaVersionAdmin(admin.ModelAdmin):
    list_display = ('formula', 'version', 'base_qty', 'frozen_at')


@admin.register(m.ProductionOrder)
class ProductionOrderAdmin(admin.ModelAdmin):
    list_display = ('order_number', 'status', 'planned_qty', 'actual_qty', 'total_cost', 'operator')
    list_filter = ('status',)


@admin.register(m.ProductionBatch)
class ProductionBatchAdmin(admin.ModelAdmin):
    list_display = ('code', 'product', 'quantity', 'unit_cost', 'produced_at')


@admin.register(m.WasteRecord)
class WasteRecordAdmin(admin.ModelAdmin):
    list_display = ('order', 'material', 'quantity', 'created_at')
