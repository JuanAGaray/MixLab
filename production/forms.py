from decimal import Decimal

from django import forms
from django.forms import inlineformset_factory

from production.models import (
    Formula,
    FormulaIngredient,
    PurchaseEntry,
    PurchaseEntryLine,
    RawMaterial,
    Supplier,
    UnitOfMeasure,
)


class RawMaterialForm(forms.ModelForm):
    class Meta:
        model = RawMaterial
        fields = [
            'code', 'name', 'category', 'purchase_uom', 'consume_uom',
            'conversion_factor', 'min_stock', 'avg_unit_cost', 'is_active', 'notes',
        ]
        widgets = {
            'notes': forms.Textarea(attrs={'rows': 2}),
        }


class SupplierForm(forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ['name', 'nit', 'contact_email', 'contact_phone', 'notes', 'is_active']
        widgets = {'notes': forms.Textarea(attrs={'rows': 2})}


class PurchaseEntryForm(forms.ModelForm):
    class Meta:
        model = PurchaseEntry
        fields = ['supplier', 'reference', 'purchased_at', 'notes']
        widgets = {
            'purchased_at': forms.DateInput(attrs={'type': 'date'}),
            'notes': forms.Textarea(attrs={'rows': 2}),
        }


class PurchaseEntryLineForm(forms.ModelForm):
    class Meta:
        model = PurchaseEntryLine
        fields = ['material', 'quantity', 'uom', 'unit_cost', 'lot_code', 'expires_at']
        widgets = {
            'expires_at': forms.DateInput(attrs={'type': 'date'}),
        }


PurchaseLineFormSet = inlineformset_factory(
    PurchaseEntry,
    PurchaseEntryLine,
    form=PurchaseEntryLineForm,
    extra=3,
    can_delete=True,
)


class AdjustmentForm(forms.Form):
    material = forms.ModelChoiceField(queryset=RawMaterial.objects.filter(is_active=True))
    direction = forms.ChoiceField(choices=[('in', 'Entrada'), ('out', 'Salida')])
    quantity = forms.DecimalField(min_value=Decimal('0.000001'), max_digits=18, decimal_places=6)
    uom = forms.ModelChoiceField(queryset=UnitOfMeasure.objects.filter(is_active=True))
    unit_cost = forms.DecimalField(min_value=Decimal('0'), max_digits=18, decimal_places=6, required=False)
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}))


class FormulaForm(forms.ModelForm):
    class Meta:
        model = Formula
        fields = [
            'code', 'name', 'description', 'category', 'product_kind',
            'base_uom', 'base_qty', 'expected_yield_pct', 'prep_time_minutes',
            'output_product', 'status',
        ]
        widgets = {
            'description': forms.Textarea(attrs={'rows': 2}),
        }


class FormulaIngredientForm(forms.ModelForm):
    class Meta:
        model = FormulaIngredient
        fields = ['raw_material', 'component_product', 'quantity', 'uom', 'notes', 'sort_order']

    def clean(self):
        cleaned = super().clean()
        if self.cleaned_data.get('DELETE'):
            return cleaned
        raw = cleaned.get('raw_material')
        comp = cleaned.get('component_product')
        qty = cleaned.get('quantity')
        # fila vacía del formset
        if not raw and not comp and not qty:
            return cleaned
        if bool(raw) == bool(comp):
            raise forms.ValidationError('Indica exactamente un insumo o un producto semi-elaborado.')
        return cleaned


class BaseFormulaIngredientFormSet(forms.BaseInlineFormSet):
    def get_queryset(self):
        qs = super().get_queryset()
        return qs.filter(version__isnull=True)


FormulaIngredientFormSet = inlineformset_factory(
    Formula,
    FormulaIngredient,
    form=FormulaIngredientForm,
    formset=BaseFormulaIngredientFormSet,
    fk_name='formula',
    extra=4,
    can_delete=True,
)


class PrepStartForm(forms.Form):
    version_id = forms.IntegerField(widget=forms.HiddenInput)
    planned_qty = forms.DecimalField(
        min_value=Decimal('0.000001'), max_digits=18, decimal_places=6,
        label='Cantidad a fabricar',
    )
    observations = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}))


class PrepFinishForm(forms.Form):
    actual_qty = forms.DecimalField(
        min_value=Decimal('0.000001'), max_digits=18, decimal_places=6,
        label='Cantidad realmente producida',
    )
    observations = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}))
