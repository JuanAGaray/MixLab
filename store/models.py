import uuid
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


class Category(models.Model):
    """Product categories"""
    name = models.CharField(max_length=100, verbose_name='Nombre')
    slug = models.SlugField(unique=True, verbose_name='Slug')
    description = models.TextField(blank=True, verbose_name='Descripción')
    image = models.ImageField(upload_to='categories/', blank=True, null=True, verbose_name='Imagen')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Categoría'
        verbose_name_plural = 'Categorías'
        ordering = ['name']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class Product(models.Model):
    """Products for sale or rental."""
    PRODUCT_TYPE_CHOICES = [
        ('sale', 'Venta'),
        ('rental', 'Alquiler'),
    ]

    name = models.CharField(max_length=200, verbose_name='Nombre')
    slug = models.SlugField(unique=True, verbose_name='Slug')
    description = models.TextField(
        verbose_name='Descripción',
        help_text='Puedes usar formato de texto enriquecido: negrita, cursiva, listas, etc.'
    )
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name='products', verbose_name='Categoría')
    product_type = models.CharField(
        max_length=20,
        choices=PRODUCT_TYPE_CHOICES,
        default='sale',
        verbose_name='Tipo'
    )
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
        verbose_name='Precio de Venta'
    )
    promotional_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[MinValueValidator(Decimal('0.01'))],
        help_text='Precio promocional (opcional). Si se establece, este será el precio mostrado.',
        verbose_name='Precio Promocional'
    )
    purchase_cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='Costo de compra del producto',
        verbose_name='Costo de Compra'
    )
    stock = models.DecimalField(
        max_digits=18,
        decimal_places=6,
        default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0'))],
        verbose_name='Stock',
    )
    is_produced = models.BooleanField(
        default=False,
        verbose_name='Producto fabricado',
        help_text='Si está activo, el stock puede aumentar por órdenes de producción.',
    )
    available = models.BooleanField(default=True, verbose_name='Disponible')
    image = models.ImageField(upload_to='products/', blank=True, null=True, verbose_name='Imagen principal')
    keywords = models.CharField(
        max_length=500,
        blank=True,
        help_text='Separadas por comas. Ej: granizadora, hielo, bebida, frío',
        verbose_name='Palabras Clave'
    )
    accent_color = models.CharField(
        max_length=7,
        blank=True,
        default='',
        verbose_name='Color de diseño',
        help_text='Opcional. Hex (#0F6FFF). Se usa como fondo o acento en vitrinas y fichas del producto.',
    )
    UNIT_MEASURE_CHOICES = [
        ('oz', 'Onz'),
        ('l', 'Litros'),
        ('unit', 'Unidad'),
        ('g', 'Gr'),
        ('kg', 'Kilos'),
    ]
    unit_price_enabled = models.BooleanField(
        default=False,
        verbose_name='Precio unitario',
        help_text='Si está activo, se calcula el valor por medida (precio ÷ unidades totales).',
    )
    unit_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        blank=True,
        null=True,
        validators=[MinValueValidator(Decimal('0.001'))],
        verbose_name='Unidades totales',
        help_text='Cantidad total del producto en la medida elegida (ej. 5 litros, 500 gr).',
    )
    unit_measure = models.CharField(
        max_length=10,
        choices=UNIT_MEASURE_CHOICES,
        blank=True,
        default='l',
        verbose_name='Unidad de medida',
    )
    related_products = models.ManyToManyField(
        'self',
        blank=True,
        help_text='Selecciona de 3 a 5 productos relacionados',
        limit_choices_to={'available': True},
        verbose_name='Productos Relacionados'
    )
    # Datos para contrato de alquiler (máquinas)
    rental_brand = models.CharField(max_length=120, blank=True, default='', verbose_name='Marca')
    rental_model = models.CharField(max_length=120, blank=True, default='', verbose_name='Modelo')
    rental_serial = models.CharField(max_length=120, blank=True, default='', verbose_name='Número de serie')
    rental_commercial_value = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Valor comercial',
        help_text='Referencia para indemnización por pérdida, hurto o daño total.',
    )
    rental_condition = models.CharField(
        max_length=200,
        blank=True,
        default='Buen estado de funcionamiento',
        verbose_name='Estado del equipo',
    )
    rental_accessories = models.TextField(
        blank=True,
        default='',
        verbose_name='Accesorios incluidos',
        help_text='Lista de accesorios (cables, tapas, bandejas, manuales, etc.).',
    )
    rental_deposit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Depósito / garantía (opcional)',
        help_text='Opcional. Si el arrendador lo exige, el contrato aplica el 8% del valor comercial.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Producto'
        verbose_name_plural = 'Productos'
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.slug = self._ensure_valid_unique_slug()
        super().save(*args, **kwargs)

    def _ensure_valid_unique_slug(self) -> str:
        """Normaliza el slug (sin espacios) y evita colisiones."""
        import re

        base = slugify(self.slug or self.name) or slugify(self.name) or 'producto'
        # Defensa extra: solo caracteres válidos para la URL
        base = re.sub(r'[^a-zA-Z0-9_-]+', '-', base).strip('-_') or 'producto'
        slug = base
        qs = Product.objects.all()
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        counter = 1
        while qs.filter(slug=slug).exists():
            slug = f'{base}-{counter}'
            counter += 1
        return slug

    @property
    def in_stock(self):
        return self.stock > 0
    
    @property
    def has_discount(self):
        """Check if product has promotional price"""
        return self.promotional_price is not None and self.promotional_price < self.price
    
    @property
    def discount_percentage(self):
        """Calculate discount percentage"""
        if self.has_discount:
            return int(((self.price - self.promotional_price) / self.price) * 100)
        return 0

    @property
    def selling_price(self):
        """Price to use for display and cart: promotional if has_discount else price"""
        if self.has_discount:
            return self.promotional_price
        return self.price

    @property
    def has_unit_price(self):
        return bool(
            self.unit_price_enabled
            and self.unit_quantity
            and self.unit_quantity > 0
            and self.selling_price
        )

    @property
    def unit_measure_label(self):
        labels = {
            'oz': 'Onz',
            'l': 'Litros',
            'unit': 'Unidad',
            'g': 'Gr',
            'kg': 'Kilos',
        }
        return labels.get(self.unit_measure, self.get_unit_measure_display() if self.unit_measure else '')

    @property
    def unit_measure_singular(self):
        labels = {
            'oz': 'Onz',
            'l': 'Litro',
            'unit': 'Unidad',
            'g': 'Gr',
            'kg': 'Kilo',
        }
        return labels.get(self.unit_measure, self.unit_measure_label)

    @property
    def price_per_unit(self):
        """Precio de venta (u oferta) ÷ unidades totales."""
        if not self.has_unit_price:
            return None
        price = Decimal(str(self.selling_price))
        qty = Decimal(str(self.unit_quantity))
        if qty <= 0:
            return None
        return (price / qty).quantize(Decimal('0.01'))

    @property
    def unit_price_display_suffix(self):
        """Ej: /Litro, /Onz, /Unidad"""
        if not self.has_unit_price:
            return ''
        label = self.unit_measure_singular
        return f'/{label}' if label else ''

    @property
    def unit_quantity_display(self):
        """Ej: 5 Litros, 500 Gr"""
        if not self.unit_quantity:
            return ''
        qty = self.unit_quantity
        if qty == qty.to_integral_value():
            qty_str = str(int(qty))
        else:
            qty_str = format(qty.normalize(), 'f').rstrip('0').rstrip('.')
        label = self.unit_measure_label
        return f'{qty_str} {label}'.strip()

    @property
    def profit_margin(self):
        """Calculate profit margin percentage"""
        if self.purchase_cost > 0:
            return float(((self.price - self.purchase_cost) / self.purchase_cost) * 100)
        return 0

    @property
    def is_rental(self):
        return self.product_type == 'rental'

    def get_rental_price(self, period_type):
        """Precio de alquiler para un periodo (hora, día, semana, mes)."""
        entry = self.rental_prices.filter(period_type=period_type, is_active=True).first()
        return entry.price if entry else None

    def sync_rental_catalog_price(self):
        """Sincroniza price base del catálogo desde tarifas de alquiler."""
        if not self.is_rental:
            return
        prices = self.rental_prices.filter(is_active=True).order_by('order', 'period_type')
        if not prices.exists():
            return
        preferred = prices.filter(period_type='daily').first() or prices.first()
        self.price = preferred.price
        self.purchase_cost = Decimal('0.00')
        self.promotional_price = None
        self.save(update_fields=['price', 'purchase_cost', 'promotional_price'])


class ProductRentalPrice(models.Model):
    """Tarifas de alquiler por periodo de tiempo."""

    PERIOD_CHOICES = [
        ('hourly', 'Por hora'),
        ('daily', 'Por día'),
        ('weekly', 'Por semana'),
        ('monthly', 'Por mes'),
    ]

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='rental_prices',
        verbose_name='Producto',
    )
    period_type = models.CharField(
        max_length=20,
        choices=PERIOD_CHOICES,
        verbose_name='Periodo',
    )
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
        verbose_name='Precio',
    )
    is_active = models.BooleanField(default=True, verbose_name='Activo')
    order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Tarifa de alquiler'
        verbose_name_plural = 'Tarifas de alquiler'
        ordering = ['order', 'period_type']
        unique_together = [['product', 'period_type']]

    def __str__(self):
        return f'{self.product.name} — {self.get_period_type_display()}: {self.price}'

    @property
    def period_short_label(self):
        labels = {
            'hourly': '/hora',
            'daily': '/día',
            'weekly': '/semana',
            'monthly': '/mes',
        }
        return labels.get(self.period_type, '')


class RentalCombo(models.Model):
    """Paquete / combo de alquiler (p. ej. para eventos)."""

    PERIOD_CHOICES = [
        ('event', 'Por evento'),
        ('daily', 'Por día'),
        ('hourly', 'Por hora'),
        ('weekly', 'Por semana'),
    ]

    name = models.CharField(max_length=200, verbose_name='Nombre del combo')
    slug = models.SlugField(max_length=200, unique=True, verbose_name='Slug')
    description = models.TextField(blank=True, default='', verbose_name='Descripción')
    image = models.ImageField(
        upload_to='rental_combos/',
        blank=True,
        null=True,
        verbose_name='Imagen',
    )
    for_events = models.BooleanField(
        default=True,
        verbose_name='Para eventos',
        help_text='Marca si este combo está pensado para alquiler de eventos.',
    )
    period_type = models.CharField(
        max_length=20,
        choices=PERIOD_CHOICES,
        default='event',
        verbose_name='Periodo del paquete',
    )
    package_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Precio del paquete',
        help_text='Si lo dejas vacío se usa la suma de los elementos. Si lo defines, es el precio cobrado del combo.',
    )
    available = models.BooleanField(default=True, verbose_name='Disponible')
    notes = models.TextField(blank=True, default='', verbose_name='Notas internas')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Combo de alquiler'
        verbose_name_plural = 'Combos de alquiler'
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    @property
    def items_subtotal(self) -> Decimal:
        total = Decimal('0.00')
        for item in self.items.all():
            total += item.line_total
        return total

    @property
    def selling_price(self) -> Decimal:
        if self.package_price is not None:
            return Decimal(str(self.package_price))
        return self.items_subtotal

    @property
    def items_count(self) -> int:
        return self.items.count()


class RentalComboItem(models.Model):
    """Elemento dentro de un combo: producto, categoría (slot) o extra con costo propio."""

    combo = models.ForeignKey(
        RentalCombo,
        on_delete=models.CASCADE,
        related_name='items',
        verbose_name='Combo',
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_usages',
        verbose_name='Producto de inventario',
        help_text='Producto fijo. El costo se toma del costo de compra.',
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_usages',
        verbose_name='Categoría (slot)',
        help_text='Al confirmar el pedido se toma un producto disponible de esta categoría.',
    )
    rental_price = models.ForeignKey(
        ProductRentalPrice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_usages',
        verbose_name='Tarifa de alquiler',
    )
    custom_name = models.CharField(
        max_length=200,
        blank=True,
        default='',
        verbose_name='Nombre del extra',
        help_text='Para elementos que no están en inventario (mesas, decoración, personal, etc.).',
    )
    quantity = models.PositiveIntegerField(default=1, verbose_name='Cantidad')
    unit_cost = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Costo unitario',
        help_text='Costo de compra / costo estipulado (no el precio de venta).',
    )
    is_modifiable = models.BooleanField(
        default=False,
        verbose_name='Modificable al agendar',
        help_text='Si está activo, al agendar se puede cambiar cantidad, producto/tipo y valor. '
                  'Si está apagado, el elemento es obligatorio y queda fijo.',
    )
    notes = models.CharField(max_length=255, blank=True, default='', verbose_name='Notas')
    order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Elemento de combo'
        verbose_name_plural = 'Elementos de combo'
        ordering = ['order', 'id']

    def __str__(self):
        return f'{self.display_name} × {self.quantity}'

    @property
    def is_inventory_item(self) -> bool:
        return bool(self.product_id)

    @property
    def is_category_item(self) -> bool:
        return bool(self.category_id) and not self.product_id

    @property
    def display_name(self) -> str:
        if self.product_id:
            name = self.product.name
            if self.rental_price_id:
                name = f'{name} ({self.rental_price.get_period_type_display()})'
            return name
        if self.category_id:
            return f'Categoría: {self.category.name}'
        return (self.custom_name or '').strip() or 'Extra'

    @property
    def line_total(self) -> Decimal:
        return Decimal(str(self.unit_cost or 0)) * Decimal(self.quantity or 0)

    def category_products_qs(self):
        """Productos candidatos de la categoría (disponibles, con stock)."""
        if not self.category_id:
            return Product.objects.none()
        return (
            Product.objects.filter(category_id=self.category_id, available=True)
            .order_by('-stock', 'name')
        )

    def pick_available_product(self, *, prefer_rental: bool = True):
        """
        Al confirmar un pedido: toma UN producto de la categoría (o el fijo).
        Prefiere alquiler con stock > 0; si no hay, cualquier disponible.
        """
        if self.product_id:
            return self.product
        if not self.category_id:
            return None
        qs = self.category_products_qs()
        if prefer_rental:
            rental = qs.filter(product_type='rental', stock__gt=0).first()
            if rental:
                return rental
            rental_any = qs.filter(product_type='rental').first()
            if rental_any:
                return rental_any
        with_stock = qs.filter(stock__gt=0).first()
        if with_stock:
            return with_stock
        return qs.first()


class ProductImage(models.Model):
    """Additional images for products"""
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to='products/', verbose_name='Imagen')
    alt_text = models.CharField(max_length=200, blank=True, verbose_name='Texto alternativo')
    is_primary = models.BooleanField(
        default=False,
        help_text='Marcar como imagen principal del producto',
        verbose_name='Imagen Principal'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Imagen de Producto'
        verbose_name_plural = 'Imágenes de Productos'
        ordering = ['-is_primary', 'created_at']

    def __str__(self):
        return f"Imagen de {self.product.name}"


class ProductVariation(models.Model):
    """Product variations (flavor, size, presentation, etc.)"""
    VARIATION_TYPE_CHOICES = [
        ('capacity', 'Capacidad'),
        ('size', 'Tamaño'),
        ('flavor', 'Sabor'),
        ('presentation', 'Presentación'),
        ('other', 'Otro'),
    ]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='variations', verbose_name='Producto')
    variation_type = models.CharField(
        max_length=20,
        choices=VARIATION_TYPE_CHOICES,
        default='other',
        verbose_name='Tipo de Variación'
    )
    name = models.CharField(
        max_length=100,
        help_text='Ej: Sabor, Tamaño, Presentación',
        verbose_name='Nombre de la Variación'
    )
    value = models.CharField(
        max_length=100,
        help_text='Ej: Fresa, Grande, Botella 500ml',
        verbose_name='Valor'
    )
    description = models.TextField(
        blank=True,
        default='',
        verbose_name='Descripción',
        help_text='Detalle comercial de esta variante (capacidad, incluye, etc.).',
    )
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Precio de venta',
        help_text='Precio propio de esta variante. Si está vacío, se usa el precio base del producto.',
    )
    price_modifier = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Precio adicional (positivo) o descuento (negativo). Dejar en 0 para usar precio base.',
        verbose_name='Modificador de Precio'
    )
    stock = models.PositiveIntegerField(default=0, verbose_name='Stock')
    available = models.BooleanField(default=True, verbose_name='Disponible')
    sku = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        unique=True,
        default=None,
        help_text='Código único del producto. Vacío = sin SKU (permitido en varias variantes).',
        verbose_name='SKU'
    )
    image = models.ImageField(upload_to='products/variations/', blank=True, null=True, verbose_name='Imagen')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Variación de Producto'
        verbose_name_plural = 'Variaciones de Productos'
        ordering = ['variation_type', 'value']
        unique_together = [['product', 'variation_type', 'value']]

    def __str__(self):
        return f"{self.product.name} - {self.name}: {self.value}"

    def save(self, *args, **kwargs):
        # '' choca con unique en PostgreSQL; NULL sí permite varias sin SKU.
        if self.sku is not None and not str(self.sku).strip():
            self.sku = None
        super().save(*args, **kwargs)

    @property
    def final_price(self):
        """Precio de la variante: propio si existe; si no, base + modificador."""
        if self.price is not None:
            return Decimal(str(self.price))
        base = Decimal(str(getattr(self.product, 'price', 0) or 0))
        return base + Decimal(str(self.price_modifier or 0))


class ProductVariationImage(models.Model):
    """Additional images for product variations"""
    variation = models.ForeignKey(ProductVariation, on_delete=models.CASCADE, related_name='images', verbose_name='Variación')
    image = models.ImageField(upload_to='products/variations/', verbose_name='Imagen')
    alt_text = models.CharField(max_length=200, blank=True, verbose_name='Texto alternativo')
    is_primary = models.BooleanField(
        default=False,
        help_text='Marcar como imagen principal de la variación',
        verbose_name='Imagen Principal'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Imagen de Variación'
        verbose_name_plural = 'Imágenes de Variaciones'
        ordering = ['-is_primary', 'created_at']

    def __str__(self):
        return f"Imagen de {self.variation}"


class ProductTechnicalSpec(models.Model):
    """Flexible technical specifications for products"""
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='technical_specs', verbose_name='Producto')
    name = models.CharField(
        max_length=200,
        help_text='Ej: Tipo de Empaque, Duración, Peso, Dimensiones, etc.',
        verbose_name='Nombre de la Característica'
    )
    description = models.CharField(
        max_length=500,
        help_text='Ej: Bolsa, 12 meses, 500g, 20x15x10 cm, etc.',
        verbose_name='Descripción/Valor'
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text='Orden de visualización (menor número aparece primero)',
        verbose_name='Orden'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Especificación Técnica'
        verbose_name_plural = 'Especificaciones Técnicas'
        ordering = ['order', 'name']

    def __str__(self):
        return f"{self.product.name} - {self.name}: {self.description}"


class ProductAttribute(models.Model):
    """Flexible attributes for products (warranty, size, etc.)"""
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='attributes', verbose_name='Producto')
    key = models.CharField(
        max_length=100,
        help_text='Ej: Garantía, Tamaño, Peso, Dimensiones, Material, etc.',
        verbose_name='Atributo'
    )
    value = models.CharField(
        max_length=500,
        help_text='Ej: 12 meses, Grande, 500g, 20x15x10 cm, Plástico, etc.',
        verbose_name='Valor'
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text='Orden de visualización (menor número aparece primero)',
        verbose_name='Orden'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Atributo de Producto'
        verbose_name_plural = 'Atributos de Productos'
        ordering = ['order', 'key']
        unique_together = [['product', 'key']]

    def __str__(self):
        return f"{self.product.name} - {self.key}: {self.value}"


class Cart(models.Model):
    """Shopping cart"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='cart', verbose_name='Usuario')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Carrito'
        verbose_name_plural = 'Carritos'

    def __str__(self):
        return f"Carrito de {self.user.username}"

    @property
    def item_count(self):
        """Total number of items in cart"""
        return sum(item.quantity for item in self.items.all())

    @property
    def total(self):
        """Total price of all items in cart"""
        return sum(item.subtotal for item in self.items.all())


class CartItem(models.Model):
    """Items in shopping cart"""
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name='items', verbose_name='Carrito')
    product = models.ForeignKey(Product, on_delete=models.CASCADE, verbose_name='Producto')
    variation = models.ForeignKey(
        'ProductVariation',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cart_items',
        verbose_name='Variante',
    )
    quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)], verbose_name='Cantidad')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Item de Carrito'
        verbose_name_plural = 'Items de Carrito'
        constraints = [
            models.UniqueConstraint(
                fields=['cart', 'product'],
                condition=models.Q(variation__isnull=True),
                name='uniq_cart_product_novar',
            ),
            models.UniqueConstraint(
                fields=['cart', 'product', 'variation'],
                condition=models.Q(variation__isnull=False),
                name='uniq_cart_product_variation',
            ),
        ]

    def __str__(self):
        return f"{self.quantity}x {self.display_name} en {self.cart}"

    @property
    def display_name(self):
        if self.variation_id:
            return f'{self.product.name} · {self.variation.value}'
        return self.product.name

    @property
    def unit_price(self):
        if self.variation_id:
            return Decimal(str(self.variation.final_price or 0))
        return self.product.selling_price

    @property
    def subtotal(self):
        return self.unit_price * self.quantity


class Order(models.Model):
    """Customer orders"""
    STATUS_CHOICES = [
        ('pending', 'Pendiente'),
        ('paid', 'Pagado'),
        ('preparing', 'En preparación'),
        ('shipped', 'Enviado'),
        ('delivered', 'Entregado'),
        ('cancelled', 'Cancelado'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='orders', verbose_name='Usuario')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name='Estado')
    total = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'), verbose_name='Total')
    shipping_address = models.TextField(verbose_name='Dirección de envío')
    shipping_city = models.CharField(max_length=100, verbose_name='Ciudad')
    shipping_phone = models.CharField(max_length=20, verbose_name='Teléfono')
    shipping_notes = models.TextField(blank=True, verbose_name='Notas de envío')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    paid_at = models.DateTimeField(blank=True, null=True)
    delivered_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        verbose_name = 'Pedido'
        verbose_name_plural = 'Pedidos'
        ordering = ['-created_at']

    def __str__(self):
        return f"Pedido #{self.id} de {self.user.username}"


class OrderItem(models.Model):
    """Items in an order"""
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items', verbose_name='Pedido')
    product = models.ForeignKey(Product, on_delete=models.CASCADE, verbose_name='Producto')
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)], verbose_name='Cantidad')
    price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name='Precio unitario')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Item de Pedido'
        verbose_name_plural = 'Items de Pedido'

    def __str__(self):
        return f"{self.quantity}x {self.product.name} en pedido #{self.order.id}"

    @property
    def subtotal(self):
        """Calculate subtotal for this item"""
        return self.price * self.quantity


class Quotation(models.Model):
    """Customer quotation (cotización)"""

    CLIENT_KIND_CHOICES = [
        ('existing', 'Cliente existente'),
        ('natural', 'Persona natural'),
        ('empresa', 'Empresa'),
    ]

    QUOTATION_STATUS_CHOICES = [
        ('generada', 'Generada'),
        ('enviada', 'Enviada'),
        ('cerrada', 'Cerrada'),
        ('vencida', 'Vencida'),
        ('cancelada', 'Cancelada'),
    ]

    ORDER_STATUS_CHOICES = [
        ('sin_respuesta', 'Sin respuesta'),
        ('aceptado', 'Aceptado'),
        ('esperando_pago', 'Esperando pago'),
        ('pago_parcial', 'Pago parcial'),
        ('saldo_perdido', 'Saldo perdido'),
        ('pago_recibido', 'Pago recibido'),
        ('enviado', 'Enviado'),
        ('recibido', 'Recibido'),
        ('rechazado', 'Rechazado'),
        ('modificado_y_enviado', 'Modificado y enviado'),
    ]

    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_quotations',
        verbose_name='Creado por',
    )
    existing_client = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quotations',
        verbose_name='Cliente existente',
    )
    client_kind = models.CharField(max_length=20, choices=CLIENT_KIND_CHOICES, default='existing', verbose_name='Tipo de cliente')

    client_name = models.CharField(max_length=200, blank=True, verbose_name='Nombre/Razón social')
    client_email = models.EmailField(blank=True, verbose_name='Correo')
    client_phone = models.CharField(
        max_length=64,
        blank=True,
        verbose_name='Teléfono o usuario WhatsApp',
        help_text='Celular o usuario de WhatsApp (ej. 3001234567 o @usuario).',
    )
    client_document = models.CharField(
        max_length=30,
        blank=True,
        default='',
        verbose_name='Número de cédula / documento',
    )
    client_departamento = models.CharField(max_length=100, blank=True, verbose_name='Departamento')
    client_city = models.CharField(max_length=100, blank=True, verbose_name='Ciudad')

    notes = models.TextField(blank=True, verbose_name='Notas')
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'), verbose_name='Total')

    quotation_status = models.CharField(
        max_length=20,
        choices=QUOTATION_STATUS_CHOICES,
        default='generada',
        verbose_name='Estado de la cotización',
    )
    order_status = models.CharField(
        max_length=30,
        choices=ORDER_STATUS_CHOICES,
        default='sin_respuesta',
        verbose_name='Estado del pedido',
    )
    payment_proof = models.ImageField(
        upload_to='quotations/payment_proofs/',
        blank=True,
        null=True,
        verbose_name='Referencia de pago',
    )
    partial_payment_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.01'))],
        verbose_name='Monto de pago parcial',
        help_text='Abono registrado cuando el estado es pago parcial.',
    )
    stock_deducted = models.BooleanField(
        default=False,
        verbose_name='Stock descontado',
        help_text='Indica si el inventario de esta cotización ya fue restado.',
    )
    written_off_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        db_default=Decimal('0.00'),
        verbose_name='Saldo perdido',
        help_text='Saldo que no se va a cobrar (cliente no pagó). No cuenta como ingreso.',
    )
    written_off_reason = models.CharField(
        max_length=255,
        blank=True,
        default='',
        db_default='',
        verbose_name='Motivo del saldo perdido',
    )
    written_off_at = models.DateTimeField(null=True, blank=True, verbose_name='Fecha saldo perdido')
    written_off_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quotations_written_off',
        verbose_name='Saldo perdido por',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Cotización'
        verbose_name_plural = 'Cotizaciones'
        ordering = ['-created_at']

    def __str__(self):
        return f'Cotización #{self.id}'

    def save(self, *args, **kwargs):
        if self.written_off_amount is None:
            self.written_off_amount = Decimal('0.00')
        if self.written_off_reason is None:
            self.written_off_reason = ''
        super().save(*args, **kwargs)

    @property
    def has_rental_items(self) -> bool:
        return self.items.filter(product__product_type='rental').exists()

    @property
    def amount_paid(self) -> Decimal:
        """Monto abonado: suma de pagos registrados, o total si ya está pagado completo."""
        if self.order_status in ('pago_recibido', 'enviado', 'recibido', 'modificado_y_enviado'):
            return Decimal(str(self.total or 0))
        payments_total = Decimal('0.00')
        try:
            for pay in self.payments.all():
                payments_total += Decimal(str(pay.amount or 0))
        except Exception:
            payments_total = Decimal('0.00')
        if payments_total > 0:
            return payments_total
        if self.partial_payment_amount is not None:
            return Decimal(str(self.partial_payment_amount))
        return Decimal('0.00')

    def sync_payment_totals(self, *, save: bool = True) -> Decimal:
        """Recalcula partial_payment_amount como suma de abonos y actualiza estado si corresponde."""
        total = Decimal(str(self.total or 0))
        paid = Decimal('0.00')
        for pay in self.payments.all():
            paid += Decimal(str(pay.amount or 0))

        update_fields = ['partial_payment_amount', 'order_status', 'updated_at']
        if total > 0 and paid >= total:
            self.order_status = 'pago_recibido'
            self.partial_payment_amount = None
            if self.quotation_status != 'cerrada':
                self.quotation_status = 'cerrada'
                update_fields.append('quotation_status')
        elif paid > 0:
            written = Decimal(str(self.written_off_amount or 0))
            if written > 0 and (paid + written) >= total:
                self.order_status = 'saldo_perdido'
            else:
                self.order_status = 'pago_parcial'
            self.partial_payment_amount = paid
        else:
            self.partial_payment_amount = None
            if Decimal(str(self.written_off_amount or 0)) > 0 and Decimal(str(self.written_off_amount or 0)) >= total:
                self.order_status = 'saldo_perdido'

        if save:
            self.save(update_fields=list(dict.fromkeys(update_fields)))
        return paid

    @property
    def remaining_balance(self) -> Decimal:
        """Saldo pendiente por pagar, descontando lo marcado como perdido."""
        total = Decimal(str(self.total or 0))
        paid = self.amount_paid
        written = Decimal(str(self.written_off_amount or 0))
        remaining = total - paid - written
        return remaining if remaining > 0 else Decimal('0.00')

    def mark_balance_lost(self, *, amount=None, reason='', user=None):
        """Da por perdido el saldo pendiente (no suma a lo cobrado)."""
        remaining = self.remaining_balance
        if remaining <= 0:
            return Decimal('0.00')
        write_amount = remaining if amount is None else Decimal(str(amount))
        if write_amount <= 0:
            return Decimal('0.00')
        if write_amount > remaining:
            write_amount = remaining
        current = Decimal(str(self.written_off_amount or 0))
        self.written_off_amount = current + write_amount
        self.written_off_reason = (reason or '').strip()[:255]
        self.written_off_at = timezone.now()
        self.written_off_by = user
        if self.remaining_balance <= 0:
            self.order_status = 'saldo_perdido'
            if self.quotation_status != 'cerrada':
                self.quotation_status = 'cerrada'
        self.save(update_fields=[
            'written_off_amount', 'written_off_reason', 'written_off_at', 'written_off_by',
            'order_status', 'quotation_status', 'updated_at',
        ])
        return write_amount

    def clear_balance_lost(self):
        """Revierte el saldo marcado como perdido."""
        paid = Decimal('0.00')
        try:
            for pay in self.payments.all():
                paid += Decimal(str(pay.amount or 0))
        except Exception:
            paid = Decimal('0.00')
        if paid <= 0 and self.partial_payment_amount:
            paid = Decimal(str(self.partial_payment_amount))
        self.written_off_amount = Decimal('0.00')
        self.written_off_reason = ''
        self.written_off_at = None
        self.written_off_by = None
        if paid > 0:
            self.order_status = 'pago_parcial'
            self.partial_payment_amount = paid
        elif self.order_status == 'saldo_perdido':
            self.order_status = 'esperando_pago'
        if self.quotation_status == 'cerrada' and self.order_status not in (
            'pago_recibido', 'enviado', 'recibido', 'modificado_y_enviado',
        ):
            self.quotation_status = 'enviada'
        self.save(update_fields=[
            'written_off_amount', 'written_off_reason', 'written_off_at', 'written_off_by',
            'order_status', 'quotation_status', 'partial_payment_amount', 'updated_at',
        ])

    def _linked_client_profile(self):
        """Perfil del cliente existente vinculado, si existe."""
        if not self.existing_client_id:
            return None
        try:
            return self.existing_client.profile
        except Exception:
            return None

    def sync_client_snapshot_from_profile(self, *, save: bool = True) -> bool:
        """
        Sincroniza datos del cliente existente vinculado.
        Nombre/correo/teléfono se toman siempre del usuario/perfil actual.
        Departamento/ciudad se rellenan si la cotización los tiene vacíos.
        """
        if not self.existing_client_id:
            return False

        client = self.existing_client
        profile = self._linked_client_profile()
        changed_fields = []

        live_name = (client.get_full_name() or client.username or '').strip()
        if live_name and (self.client_name or '').strip() != live_name:
            self.client_name = live_name
            changed_fields.append('client_name')

        live_email = (client.email or '').strip()
        if live_email and (self.client_email or '').strip() != live_email:
            self.client_email = live_email
            changed_fields.append('client_email')

        if profile:
            profile_type = (getattr(profile, 'client_type', '') or '').strip()
            if self.client_kind in ('', 'existing') and profile_type in ('natural', 'empresa'):
                self.client_kind = profile_type
                changed_fields.append('client_kind')

            live_phone = (getattr(profile, 'phone', '') or '').strip()
            if live_phone and (self.client_phone or '').strip() != live_phone:
                self.client_phone = live_phone
                changed_fields.append('client_phone')

            live_document = (getattr(profile, 'document_number', '') or '').strip()
            if live_document and (self.client_document or '').strip() != live_document:
                self.client_document = live_document
                changed_fields.append('client_document')

            profile_depto = (getattr(profile, 'departamento', '') or '').strip()
            profile_city = (getattr(profile, 'city', '') or '').strip()
            if (not profile_depto or not profile_city) and getattr(profile, 'default_shipping_address_id', None):
                addr = profile.default_shipping_address
                if addr:
                    profile_depto = profile_depto or (addr.departamento or '').strip()
                    profile_city = profile_city or (addr.city or '').strip()

            if profile_depto and (self.client_departamento or '').strip() != profile_depto:
                self.client_departamento = profile_depto
                changed_fields.append('client_departamento')
            if profile_city and (self.client_city or '').strip() != profile_city:
                self.client_city = profile_city
                changed_fields.append('client_city')

        if changed_fields and save:
            changed_fields.append('updated_at')
            self.save(update_fields=list(dict.fromkeys(changed_fields)))
        return bool(changed_fields)

    @property
    def display_client_name(self) -> str:
        """Nombre actual del cliente vinculado, o el guardado en la cotización."""
        if self.existing_client_id:
            try:
                name = (self.existing_client.get_full_name() or self.existing_client.username or '').strip()
                if name:
                    return name
            except Exception:
                pass
        return (self.client_name or '').strip()

    @property
    def display_client_email(self) -> str:
        if self.existing_client_id:
            try:
                email = (self.existing_client.email or '').strip()
                if email:
                    return email
            except Exception:
                pass
        return (self.client_email or '').strip()

    @property
    def display_client_phone(self) -> str:
        profile = self._linked_client_profile()
        if profile and (profile.phone or '').strip():
            return profile.phone.strip()
        return (self.client_phone or '').strip()

    @property
    def display_client_document(self) -> str:
        profile = self._linked_client_profile()
        if profile and (getattr(profile, 'document_number', '') or '').strip():
            return profile.document_number.strip()
        return (self.client_document or '').strip()

    @property
    def display_client_kind(self) -> str:
        """Etiqueta amigable del tipo de cliente (Persona natural / Empresa)."""
        kind = (self.client_kind or '').strip()
        if kind in ('natural', 'empresa'):
            return dict(self.CLIENT_KIND_CHOICES).get(kind, kind)
        profile = self._linked_client_profile()
        if profile and (profile.client_type or '') in ('natural', 'empresa'):
            return profile.get_client_type_display()
        return self.get_client_kind_display()

    @property
    def is_empresa_client(self) -> bool:
        """True si el cliente es empresa (NIT / persona jurídica)."""
        kind = (self.client_kind or '').strip()
        if kind == 'empresa':
            return True
        if kind == 'natural':
            return False
        profile = self._linked_client_profile()
        return bool(profile and (profile.client_type or '') == 'empresa')

    @property
    def is_natural_client(self) -> bool:
        kind = (self.client_kind or '').strip()
        if kind == 'natural':
            return True
        if kind == 'empresa':
            return False
        profile = self._linked_client_profile()
        return not (profile and (profile.client_type or '') == 'empresa')

    @property
    def display_client_departamento(self) -> str:
        profile = self._linked_client_profile()
        if profile and (profile.departamento or '').strip():
            return profile.departamento.strip()
        return (self.client_departamento or '').strip()

    @property
    def display_client_city(self) -> str:
        profile = self._linked_client_profile()
        if profile and (profile.city or '').strip():
            return profile.city.strip()
        return (self.client_city or '').strip()

    @property
    def display_client_address(self) -> str:
        profile = self._linked_client_profile()
        if profile:
            addr = (getattr(profile, 'address', '') or '').strip()
            if addr:
                return addr
            if profile.default_shipping_address_id:
                try:
                    ship = profile.default_shipping_address
                    if ship:
                        parts = [
                            (ship.address or '').strip(),
                            (ship.city or '').strip(),
                            (ship.departamento or '').strip(),
                        ]
                        joined = ', '.join(p for p in parts if p)
                        if joined:
                            return joined
                except Exception:
                    pass
        parts = [
            (self.client_departamento or '').strip(),
            (self.client_city or '').strip(),
        ]
        return ', '.join(p for p in parts if p)


class QuotationItem(models.Model):
    """Line items for a quotation"""

    quotation = models.ForeignKey(Quotation, on_delete=models.CASCADE, related_name='items', verbose_name='Cotización')
    product = models.ForeignKey(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quotation_items',
        verbose_name='Producto',
        help_text='Vacío si es un extra / línea personalizada, o si el producto se eliminó del inventario.',
    )
    custom_name = models.CharField(
        max_length=200,
        blank=True,
        default='',
        verbose_name='Nombre personalizado',
        help_text='Para extras o el paquete combo sin producto de inventario.',
    )
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)], verbose_name='Cantidad')
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, verbose_name='Precio unitario')
    list_unit_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Precio lista unitario',
        help_text='Precio de catálogo/tarifa antes del descuento de la línea.',
    )
    rental_price = models.ForeignKey(
        'ProductRentalPrice',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quotation_items',
        verbose_name='Tarifa de alquiler',
    )
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, verbose_name='Subtotal')

    class Meta:
        verbose_name = 'Item de Cotización'
        verbose_name_plural = 'Items de Cotización'

    def __str__(self):
        return f'{self.quantity}x {self.display_name} (Cotización #{self.quotation_id})'

    @property
    def display_name(self) -> str:
        if self.product_id:
            name = self.product.name
            if self.rental_price_id:
                try:
                    name = f'{name} ({self.rental_price.get_period_type_display()})'
                except Exception:
                    pass
            return name
        return (self.custom_name or '').strip() or 'Ítem'

    def save(self, *args, **kwargs):
        self.subtotal = (self.unit_price or Decimal('0.00')) * (self.quantity or 1)
        super().save(*args, **kwargs)


class QuotationItemImage(models.Model):
    """Fotos adjuntas a una línea de cotización (producto de catálogo o extra)."""

    item = models.ForeignKey(
        QuotationItem,
        on_delete=models.CASCADE,
        related_name='line_images',
        verbose_name='Ítem',
    )
    image = models.ImageField(
        upload_to='quotations/line_images/',
        verbose_name='Imagen',
    )
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')

    class Meta:
        verbose_name = 'Imagen de ítem de cotización'
        verbose_name_plural = 'Imágenes de ítems de cotización'
        ordering = ['sort_order', 'id']

    def __str__(self):
        return f'Imagen ítem #{self.item_id}'


class QuotationPayment(models.Model):
    """Abono / pago registrado sobre una cotización (permite varios pagos parciales)."""

    PAYMENT_TYPE_CHOICES = [
        ('parcial', 'Parcial'),
        ('total', 'Total'),
    ]
    METHOD_CHOICES = [
        ('transferencia', 'Transferencia / comprobante'),
        ('efectivo', 'Efectivo'),
    ]

    quotation = models.ForeignKey(
        Quotation,
        on_delete=models.CASCADE,
        related_name='payments',
        verbose_name='Cotización',
    )
    payment_type = models.CharField(
        max_length=20,
        choices=PAYMENT_TYPE_CHOICES,
        default='parcial',
        verbose_name='Tipo de pago',
    )
    method = models.CharField(
        max_length=20,
        choices=METHOD_CHOICES,
        default='transferencia',
        verbose_name='Medio de pago',
    )
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
        verbose_name='Monto',
    )
    proof = models.ImageField(
        upload_to='quotations/payment_proofs/',
        blank=True,
        null=True,
        verbose_name='Comprobante',
        help_text='Obligatorio para transferencia. No aplica en efectivo.',
    )
    notes = models.CharField(max_length=255, blank=True, default='', verbose_name='Notas')
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quotation_payments',
        verbose_name='Registrado por',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Pago de cotización'
        verbose_name_plural = 'Pagos de cotización'
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'Pago COT-{self.quotation_id}: {self.amount}'

    @property
    def is_cash(self) -> bool:
        return self.method == 'efectivo'


class FieldOperator(models.Model):
    """Persona que atiende eventos en campo."""

    name = models.CharField(max_length=120, verbose_name='Nombre')
    phone = models.CharField(max_length=40, blank=True, default='', verbose_name='Teléfono')
    is_active = models.BooleanField(default=True, verbose_name='Activo')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Operario'
        verbose_name_plural = 'Operarios'
        ordering = ['name', 'id']

    def __str__(self):
        return self.name


class ComboBooking(models.Model):
    """Agenda de un combo para un cliente (registrado o sin registro) con ubicación en mapa."""

    STATUS_CHOICES = [
        ('agendado', 'Agendado'),
        ('confirmado', 'Confirmado'),
        ('cancelado', 'Cancelado'),
    ]
    CLIENT_KIND_CHOICES = [
        ('existing', 'Cliente existente'),
        ('natural', 'Persona natural'),
        ('empresa', 'Empresa'),
    ]

    combo = models.ForeignKey(
        RentalCombo,
        on_delete=models.PROTECT,
        related_name='bookings',
        verbose_name='Combo',
    )
    quotation = models.OneToOneField(
        Quotation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_booking',
        verbose_name='Cotización generada',
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_bookings_created',
        verbose_name='Agendado por',
    )
    existing_client = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_bookings',
        verbose_name='Cliente existente',
    )
    client_kind = models.CharField(
        max_length=20,
        choices=CLIENT_KIND_CHOICES,
        default='natural',
        verbose_name='Tipo de cliente',
    )
    client_name = models.CharField(max_length=200, blank=True, default='', verbose_name='Nombre / razón social')
    client_email = models.EmailField(blank=True, default='', verbose_name='Correo')
    client_phone = models.CharField(
        max_length=64,
        blank=True,
        default='',
        verbose_name='Teléfono o usuario WhatsApp',
    )
    client_document = models.CharField(max_length=30, blank=True, default='', verbose_name='Documento')
    client_departamento = models.CharField(max_length=100, blank=True, default='', verbose_name='Departamento')
    client_city = models.CharField(max_length=100, blank=True, default='', verbose_name='Ciudad')

    event_date = models.DateField(verbose_name='Fecha del evento')
    event_end_date = models.DateField(
        null=True,
        blank=True,
        verbose_name='Fecha final del evento',
        help_text='Vacío si el evento es de un solo día.',
    )
    event_time = models.TimeField(null=True, blank=True, verbose_name='Hora del evento')
    location_text = models.CharField(
        max_length=500,
        blank=True,
        default='',
        verbose_name='Dirección / ubicación',
    )
    maps_url = models.URLField(max_length=500, blank=True, default='', verbose_name='Enlace Google Maps')
    latitude = models.DecimalField(
        max_digits=10, decimal_places=7, null=True, blank=True, verbose_name='Latitud',
    )
    longitude = models.DecimalField(
        max_digits=10, decimal_places=7, null=True, blank=True, verbose_name='Longitud',
    )

    package_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Precio del paquete cobrado',
    )
    notes = models.TextField(blank=True, default='', verbose_name='Notas')
    operator = models.ForeignKey(
        'FieldOperator',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bookings',
        verbose_name='Operario',
    )
    operator_arrival = models.TimeField(
        null=True,
        blank=True,
        verbose_name='Hora de llegada del operario',
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='agendado',
        verbose_name='Estado',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Agenda de combo'
        verbose_name_plural = 'Agendas de combos'
        ordering = ['-event_date', '-created_at']

    def __str__(self):
        return f'{self.combo.name} · {self.client_name or "Cliente"} · {self.event_date}'

    def save(self, *args, **kwargs):
        if self.event_date and self.event_end_date and self.event_end_date <= self.event_date:
            self.event_end_date = None
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = list(update_fields) + (
                    ['event_end_date'] if 'event_end_date' not in update_fields else []
                )
        super().save(*args, **kwargs)

    @property
    def last_event_date(self):
        if self.event_date and self.event_end_date and self.event_end_date > self.event_date:
            return self.event_end_date
        return self.event_date

    @property
    def spans_multiple_days(self) -> bool:
        last = self.last_event_date
        return bool(self.event_date and last and last > self.event_date)

    @property
    def event_day_count(self) -> int:
        if not self.event_date or not self.last_event_date:
            return 0
        return (self.last_event_date - self.event_date).days + 1

    def covers_date(self, day) -> bool:
        if not day or not self.event_date or not self.last_event_date:
            return False
        return self.event_date <= day <= self.last_event_date

    def iter_event_dates(self, start=None, end=None):
        from datetime import timedelta

        first = self.event_date
        last = self.last_event_date
        if not first or not last:
            return
        if start and first < start:
            first = start
        if end and last > end:
            last = end
        if first > last:
            return
        day = first
        while day <= last:
            yield day
            day += timedelta(days=1)

    def event_date_label(self) -> str:
        if not self.event_date:
            return ''
        if self.spans_multiple_days:
            return (
                f'{self.event_date.strftime("%d/%m/%Y")} – '
                f'{self.last_event_date.strftime("%d/%m/%Y")}'
            )
        return self.event_date.strftime('%d/%m/%Y')

    def span_label_for(self, day) -> str:
        if not self.spans_multiple_days or not day or not self.covers_date(day):
            return ''
        index = (day - self.event_date).days + 1
        return f'Día {index}/{self.event_day_count}'

    @property
    def extras_total(self) -> Decimal:
        total = Decimal('0.00')
        for extra in self.extras.all():
            total += extra.line_total
        return total

    @property
    def grand_total(self) -> Decimal:
        return Decimal(str(self.package_price or 0)) + self.extras_total

    @property
    def display_client_name(self) -> str:
        if self.existing_client_id:
            try:
                name = (self.existing_client.get_full_name() or self.existing_client.username or '').strip()
                if name:
                    return name
            except Exception:
                pass
        return (self.client_name or '').strip() or '—'


class EventLandingLead(models.Model):
    """Lead capturado desde la landing pública de combos para eventos."""

    EVENT_TYPE_CHOICES = [
        ('boda', 'Boda'),
        ('cumpleanos', 'Cumpleaños'),
        ('corporativo', 'Evento corporativo'),
        ('graduacion', 'Graduación'),
        ('quince', 'Quinceaños'),
        ('baby_shower', 'Baby shower'),
        ('feria', 'Feria / activación'),
        ('otro', 'Otro'),
    ]

    STATUS_CHOICES = [
        ('nuevo', 'Nuevo'),
        ('contactado', 'Contactado'),
        ('cotizado', 'Cotizado'),
        ('ganado', 'Ganado'),
        ('perdido', 'Perdido'),
    ]

    combo = models.ForeignKey(
        RentalCombo,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='landing_leads',
        verbose_name='Combo',
    )
    quotation = models.ForeignKey(
        'Quotation',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='event_landing_leads',
        verbose_name='Cotización (si el asesor la creó)',
        help_text='Opcional. Se vincula después, cuando el asesor arma la cotización.',
    )
    organizer_name = models.CharField(max_length=200, verbose_name='Nombre del organizador')
    event_type = models.CharField(
        max_length=40,
        choices=EVENT_TYPE_CHOICES,
        verbose_name='Tipo de evento',
    )
    event_date = models.DateField(verbose_name='Fecha del evento')
    guests_count = models.PositiveIntegerField(verbose_name='Número de invitados')
    phone = models.CharField(max_length=40, verbose_name='WhatsApp / teléfono')
    email = models.EmailField(blank=True, default='', verbose_name='Correo')
    city = models.CharField(max_length=100, default='Cartagena', verbose_name='Ciudad')
    event_place = models.CharField(
        max_length=255,
        default='',
        verbose_name='Lugar del evento',
        help_text='Salón, dirección o sitio donde se realizará el evento.',
    )
    notes = models.TextField(blank=True, default='', verbose_name='Notas del cliente')
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='nuevo',
        verbose_name='Estado del lead',
    )
    staff_notes = models.TextField(
        blank=True,
        default='',
        verbose_name='Notas internas del asesor',
    )
    source = models.CharField(
        max_length=80,
        blank=True,
        default='landing_eventos',
        verbose_name='Origen',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Lead de evento'
        verbose_name_plural = 'Leads de eventos'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.organizer_name} · {self.get_event_type_display()} · {self.event_date}'


class ComboBookingExtra(models.Model):
    """Variante / complemento agregado al combo en una agenda concreta."""

    booking = models.ForeignKey(
        ComboBooking,
        on_delete=models.CASCADE,
        related_name='extras',
        verbose_name='Agenda',
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_booking_extras',
        verbose_name='Producto',
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_booking_extras',
        verbose_name='Categoría',
    )
    custom_name = models.CharField(max_length=200, blank=True, default='', verbose_name='Nombre del extra')
    quantity = models.PositiveIntegerField(default=1, verbose_name='Cantidad')
    unit_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Precio unitario',
    )
    notes = models.CharField(max_length=255, blank=True, default='', verbose_name='Notas')
    order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Extra de agenda'
        verbose_name_plural = 'Extras de agenda'
        ordering = ['order', 'id']

    def __str__(self):
        return f'{self.display_name} × {self.quantity}'

    @property
    def display_name(self) -> str:
        if self.product_id:
            return self.product.name
        if self.category_id:
            return f'Categoría: {self.category.name}'
        return (self.custom_name or '').strip() or 'Extra'

    @property
    def line_total(self) -> Decimal:
        return Decimal(str(self.unit_price or 0)) * Decimal(self.quantity or 0)


class ComboBookingMachine(models.Model):
    """Máquina de granizados incluida en un evento. Un evento puede llevar varias."""

    booking = models.ForeignKey(
        ComboBooking,
        on_delete=models.CASCADE,
        related_name='machines',
        verbose_name='Evento',
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='combo_booking_machines',
        verbose_name='Tipo de máquina',
    )
    name = models.CharField(max_length=200, verbose_name='Nombre')
    quantity = models.PositiveIntegerField(default=1, verbose_name='Cantidad')
    order = models.PositiveIntegerField(default=0, verbose_name='Orden')

    class Meta:
        verbose_name = 'Máquina del evento'
        verbose_name_plural = 'Máquinas del evento'
        ordering = ['order', 'id']

    def __str__(self):
        return f'{self.quantity} × {self.name}'


class MachineCityStock(models.Model):
    """Cuántas máquinas de evento hay en un departamento."""

    department = models.CharField(max_length=120, verbose_name='Departamento')
    department_key = models.CharField(max_length=120, unique=True, verbose_name='Departamento normalizado')
    quantity = models.PositiveIntegerField(default=0, verbose_name='Máquinas')
    notes = models.CharField(max_length=255, blank=True, default='', verbose_name='Notas')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Inventario de máquinas por departamento'
        verbose_name_plural = 'Inventario de máquinas por departamento'
        ordering = ['department', 'id']

    def __str__(self):
        return f'{self.department}: {self.quantity}'


class RentalContractRequirements(models.Model):
    """Requisitos previos al contrato: firmas digitales, fotos de cédula y onboarding del cliente."""

    quotation = models.OneToOneField(
        Quotation,
        on_delete=models.CASCADE,
        related_name='rental_requirements',
        verbose_name='Cotización',
    )
    representative_name = models.CharField(max_length=200, blank=True, default='', verbose_name='Nombre representante')
    representative_signature = models.ImageField(
        upload_to='quotations/rental_requirements/signatures/',
        blank=True,
        null=True,
        verbose_name='Firma del representante',
    )
    tenant_name = models.CharField(max_length=200, blank=True, default='', verbose_name='Nombre arrendatario')
    tenant_signature = models.ImageField(
        upload_to='quotations/rental_requirements/signatures/',
        blank=True,
        null=True,
        verbose_name='Firma del arrendatario',
    )
    id_front = models.ImageField(
        upload_to='quotations/rental_requirements/ids/',
        blank=True,
        null=True,
        verbose_name='Cédula (frente)',
    )
    id_back = models.ImageField(
        upload_to='quotations/rental_requirements/ids/',
        blank=True,
        null=True,
        verbose_name='Cédula (reverso)',
    )
    selfie_with_id = models.ImageField(
        upload_to='quotations/rental_requirements/ids/',
        blank=True,
        null=True,
        verbose_name='Selfie con cédula al lado del rostro',
    )
    location_text = models.CharField(
        max_length=500,
        blank=True,
        default='',
        verbose_name='Ubicación manual / dirección',
    )
    maps_url = models.URLField(
        max_length=500,
        blank=True,
        default='',
        verbose_name='Enlace Google Maps',
    )
    latitude = models.DecimalField(
        max_digits=10,
        decimal_places=7,
        null=True,
        blank=True,
        verbose_name='Latitud',
    )
    longitude = models.DecimalField(
        max_digits=10,
        decimal_places=7,
        null=True,
        blank=True,
        verbose_name='Longitud',
    )
    codeudor_required = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name='Requiere codeudor',
        help_text='Si está activo, el cliente debe registrar datos del codeudor en el formulario móvil.',
    )
    codeudor_name = models.CharField(
        max_length=200,
        blank=True,
        default='',
        verbose_name='Nombre completo del codeudor',
    )
    codeudor_document = models.CharField(
        max_length=30,
        blank=True,
        default='',
        verbose_name='Cédula / documento del codeudor',
    )
    codeudor_id_front = models.ImageField(
        upload_to='quotations/rental_requirements/ids/',
        blank=True,
        null=True,
        verbose_name='Cédula del codeudor (frente)',
    )
    codeudor_id_back = models.ImageField(
        upload_to='quotations/rental_requirements/ids/',
        blank=True,
        null=True,
        verbose_name='Cédula del codeudor (reverso)',
    )
    access_token = models.UUIDField(
        null=True,
        blank=True,
        unique=True,
        db_index=True,
        verbose_name='Token de acceso cliente',
    )
    access_password_hash = models.CharField(
        max_length=128,
        blank=True,
        default='',
        verbose_name='Hash de contraseña de acceso',
    )
    access_password = models.CharField(
        max_length=32,
        blank=True,
        default='',
        verbose_name='Contraseña de acceso (texto claro para staff)',
        help_text='Se muestra al staff para reenviar al cliente. El hash se usa para validar.',
    )
    link_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Enlace expira en',
    )
    client_submitted_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Cliente envió datos en',
    )
    notes = models.TextField(blank=True, default='', verbose_name='Notas')
    company_nit = models.CharField(
        max_length=30,
        blank=True,
        null=True,
        default='',
        db_default='',
        verbose_name='NIT de la empresa',
    )
    company_legal_rep_name = models.CharField(
        max_length=200,
        blank=True,
        null=True,
        default='',
        db_default='',
        verbose_name='Representante legal (empresa)',
    )
    company_legal_rep_document = models.CharField(
        max_length=30,
        blank=True,
        null=True,
        default='',
        db_default='',
        verbose_name='Cédula del representante legal',
    )
    conditions_signer_name = models.CharField(
        max_length=200,
        blank=True,
        null=True,
        default='',
        db_default='',
        verbose_name='Nombre quien acepta condiciones',
    )
    conditions_signer_document = models.CharField(
        max_length=30,
        blank=True,
        null=True,
        default='',
        db_default='',
        verbose_name='Documento quien acepta condiciones',
    )
    conditions_signature = models.ImageField(
        upload_to='quotations/rental_requirements/signatures/',
        blank=True,
        null=True,
        verbose_name='Firma de aceptación de condiciones',
    )
    conditions_accepted_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name='Condiciones aceptadas en',
    )
    damage_terms_acknowledged = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name='Aceptó tabla de daños y pérdidas',
    )
    completed_at = models.DateTimeField(blank=True, null=True, verbose_name='Completado en')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Requisitos de contrato de alquiler'
        verbose_name_plural = 'Requisitos de contratos de alquiler'

    def __str__(self):
        return f'Requisitos COT-{self.quotation_id}'

    @property
    def is_complete(self) -> bool:
        return bool(
            self.representative_signature
            and self.tenant_signature
            and self.id_front
            and self.id_back
            and self.quotation.display_client_document
            and self.quotation.display_client_email
            and self.quotation.display_client_phone
        )

    @property
    def client_onboarding_complete(self) -> bool:
        """Datos mínimos que el cliente remite desde el celular."""
        base_ok = bool(
            (self.tenant_name or '').strip()
            and self.id_front
            and self.id_back
            and self.selfie_with_id
            and ((self.location_text or '').strip() or (self.maps_url or '').strip())
        )
        if not base_ok:
            return False
        if self.codeudor_required:
            return bool(
                (self.codeudor_name or '').strip()
                and (self.codeudor_document or '').strip()
                and self.codeudor_id_front
                and self.codeudor_id_back
            )
        return True

    @property
    def link_is_active(self) -> bool:
        if not self.access_token or not self.access_password_hash:
            return False
        if self.link_expires_at and timezone.now() > self.link_expires_at:
            return False
        return True


class QuotationServiceReview(models.Model):
    """Reseña pública post-servicio: operario, sabores y recomendación (1–10)."""

    quotation = models.OneToOneField(
        Quotation,
        on_delete=models.CASCADE,
        related_name='service_review',
        verbose_name='Cotización',
    )
    access_token = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        verbose_name='Token de acceso',
    )
    access_code = models.CharField(
        max_length=16,
        blank=True,
        default='',
        verbose_name='Código (plano, solo para staff)',
        help_text='Se muestra al staff para reenviar; el cliente valida contra el hash.',
    )
    access_code_hash = models.CharField(
        max_length=128,
        blank=True,
        default='',
        verbose_name='Hash del código',
    )
    link_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Enlace expira en',
    )
    score_operator = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        verbose_name='Servicio del operario (1–10)',
    )
    score_flavors = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        verbose_name='Sabores (1–10)',
    )
    score_recommend = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        verbose_name='Recomendación (1–10)',
    )
    reason = models.TextField(
        blank=True,
        default='',
        verbose_name='Motivo de las respuestas',
    )
    submitted_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Reseña enviada en',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Reseña de servicio'
        verbose_name_plural = 'Reseñas de servicio'

    def __str__(self):
        return f'Reseña COT-{self.quotation_id}'

    @property
    def is_submitted(self) -> bool:
        return bool(self.submitted_at)

    @property
    def link_is_active(self) -> bool:
        if not self.access_token or not self.access_code_hash:
            return False
        if self.link_expires_at and timezone.now() > self.link_expires_at:
            return False
        return True


class ServiceBonusCoupon(models.Model):
    """Cupón % por reseña: para un evento futuro (cliente/familiar/amigo), un solo uso."""

    STATUS_CHOICES = [
        ('active', 'Activo'),
        ('redeemed', 'Canjeado'),
        ('expired', 'Expirado'),
    ]

    code = models.CharField(max_length=24, unique=True, db_index=True, verbose_name='Código')
    discount_percent = models.PositiveIntegerField(
        default=15,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
        verbose_name='% descuento',
    )
    valid_until = models.DateTimeField(verbose_name='Válido hasta')
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default='active',
        db_index=True,
        verbose_name='Estado',
    )
    source_review = models.OneToOneField(
        QuotationServiceReview,
        on_delete=models.CASCADE,
        related_name='bonus_coupon',
        verbose_name='Reseña origen',
    )
    source_quotation = models.ForeignKey(
        Quotation,
        on_delete=models.CASCADE,
        related_name='issued_bonus_coupons',
        verbose_name='Cotización origen',
    )
    created_for_name = models.CharField(max_length=200, blank=True, default='')
    created_for_phone = models.CharField(max_length=40, blank=True, default='')
    redeemed_at = models.DateTimeField(null=True, blank=True)
    redeemed_on_quotation = models.ForeignKey(
        Quotation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='redeemed_bonus_coupons',
        verbose_name='Canjeado en cotización',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Cupón bono reseña'
        verbose_name_plural = 'Cupones bono reseña'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.code} ({self.discount_percent}%)'

    @property
    def is_redeemable(self) -> bool:
        if self.status != 'active':
            return False
        if self.valid_until and timezone.now() > self.valid_until:
            return False
        return True

    def mark_expired_if_needed(self) -> bool:
        if self.status == 'active' and self.valid_until and timezone.now() > self.valid_until:
            self.status = 'expired'
            self.save(update_fields=['status'])
            return True
        return False


class RentalMachinePart(models.Model):
    """Partes de una máquina de alquiler y costo de reposición por daño o pérdida."""

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='machine_parts',
        verbose_name='Máquina / producto',
        help_text='Producto de alquiler al que pertenece esta pieza.',
    )
    name = models.CharField(max_length=200, verbose_name='Parte / componente')
    replacement_cost = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Costo de reposición',
        help_text='Valor que debe pagar el arrendatario en caso de pérdida o daño irreparable.',
    )
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    is_active = models.BooleanField(default=True, verbose_name='Activo')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Parte de máquina'
        verbose_name_plural = 'Partes de máquinas'
        ordering = ['product_id', 'sort_order', 'name']

    def __str__(self):
        return f'{self.product.name} · {self.name}'


class RentalDeliveryActa(models.Model):
    """Acta de recepción/entrega del equipo con firmas y fotos del estado."""

    quotation = models.OneToOneField(
        Quotation,
        on_delete=models.CASCADE,
        related_name='delivery_acta',
        verbose_name='Cotización',
    )
    representative_name = models.CharField(max_length=200, blank=True, default='', verbose_name='Nombre representante')
    representative_signature = models.ImageField(
        upload_to='quotations/delivery_acta/signatures/',
        blank=True,
        null=True,
        verbose_name='Firma del representante',
    )
    tenant_name = models.CharField(max_length=200, blank=True, default='', verbose_name='Nombre arrendatario')
    tenant_signature = models.ImageField(
        upload_to='quotations/delivery_acta/signatures/',
        blank=True,
        null=True,
        verbose_name='Firma del arrendatario',
    )
    photo_covers = models.ImageField(
        upload_to='quotations/delivery_acta/photos/',
        blank=True,
        null=True,
        verbose_name='Tapas y plásticos',
    )
    photo_lighting = models.ImageField(
        upload_to='quotations/delivery_acta/photos/',
        blank=True,
        null=True,
        verbose_name='Iluminación',
    )
    photo_buttons = models.ImageField(
        upload_to='quotations/delivery_acta/photos/',
        blank=True,
        null=True,
        verbose_name='Botones',
    )
    photo_radiator = models.ImageField(
        upload_to='quotations/delivery_acta/photos/',
        blank=True,
        null=True,
        verbose_name='Radiador',
    )
    photo_rear = models.ImageField(
        upload_to='quotations/delivery_acta/photos/',
        blank=True,
        null=True,
        verbose_name='Parte trasera',
    )
    photo_front = models.ImageField(
        upload_to='quotations/delivery_acta/photos/',
        blank=True,
        null=True,
        verbose_name='Parte delantera',
    )
    reception_location = models.CharField(
        max_length=500,
        blank=True,
        default='',
        verbose_name='Dirección de recepción',
        help_text='Dirección escrita del lugar donde se entrega/recibe el equipo.',
    )
    reception_maps_url = models.URLField(
        max_length=500,
        blank=True,
        default='',
        verbose_name='Ubicación GPS (Google Maps)',
        help_text='Opcional. Enlace de Google Maps con la ubicación GPS.',
    )
    reception_latitude = models.DecimalField(
        max_digits=10,
        decimal_places=6,
        blank=True,
        null=True,
        verbose_name='Latitud',
    )
    reception_longitude = models.DecimalField(
        max_digits=10,
        decimal_places=6,
        blank=True,
        null=True,
        verbose_name='Longitud',
    )
    delivery_video = models.FileField(
        upload_to='quotations/delivery_acta/videos/',
        blank=True,
        null=True,
        verbose_name='Video de recepción',
    )
    delivery_notes = models.TextField(blank=True, default='', verbose_name='Observaciones de entrega')
    delivered_at = models.DateTimeField(blank=True, null=True, verbose_name='Fecha de entrega')
    completed_at = models.DateTimeField(blank=True, null=True, verbose_name='Completado en')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Acta de recepción de alquiler'
        verbose_name_plural = 'Actas de recepción de alquiler'

    def __str__(self):
        return f'Acta recepción COT-{self.quotation_id}'

    @property
    def is_complete(self) -> bool:
        return bool(
            (self.representative_name or '').strip()
            and self.representative_signature
            and (self.tenant_name or '').strip()
            and self.tenant_signature
            and (self.reception_location or '').strip()
            and self.delivery_video
            and self.photo_covers
            and self.photo_lighting
            and self.photo_buttons
            and self.photo_radiator
            and self.photo_rear
            and self.photo_front
        )

    def photo_items(self):
        """Lista de fotos etiquetadas para formularios/PDF."""
        return [
            ('photo_covers', 'Tapas y plásticos', self.photo_covers),
            ('photo_lighting', 'Iluminación', self.photo_lighting),
            ('photo_buttons', 'Botones', self.photo_buttons),
            ('photo_radiator', 'Radiador', self.photo_radiator),
            ('photo_rear', 'Parte trasera', self.photo_rear),
            ('photo_front', 'Parte delantera', self.photo_front),
        ]


class FavoriteProduct(models.Model):
    """Productos guardados en favoritos por usuario."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='favorite_products', verbose_name='Usuario')
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='favorited_by', verbose_name='Producto')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Favorito'
        verbose_name_plural = 'Favoritos'
        unique_together = [['user', 'product']]
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} ❤️ {self.product.name}"


class DilutionBaseProduct(models.Model):
    """Producto base para la calculadora de dilución con agua (ML)."""

    name = models.CharField(max_length=200, verbose_name='Nombre')
    slug = models.SlugField(
        max_length=220,
        unique=True,
        blank=True,
        verbose_name='Enlace para compartir',
        help_text='Se genera automáticamente. Ej: base-granizado → /calculadora/#base-granizado',
    )
    description = models.TextField(
        blank=True,
        verbose_name='Descripción / instrucciones',
        help_text='Opcional: notas de preparación para mostrar en la calculadora.',
    )
    water_ml_per_base_ml = models.DecimalField(
        max_digits=10,
        decimal_places=3,
        validators=[MinValueValidator(Decimal('0'))],
        verbose_name='ML de agua por cada 1 ML de producto base',
        help_text='Ejemplo: proporción 1:4 → ingresa 4 (por cada 1 ml de base, 4 ml de agua).',
    )
    is_active = models.BooleanField(default=True, verbose_name='Activo')
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Producto base (calculadora)'
        verbose_name_plural = 'Productos base (calculadora)'
        ordering = ['sort_order', 'name']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self._generate_unique_slug()
        super().save(*args, **kwargs)

    def _generate_unique_slug(self) -> str:
        base = slugify(self.name) or 'producto'
        slug = base
        counter = 1
        qs = DilutionBaseProduct.objects.all()
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        while qs.filter(slug=slug).exists():
            slug = f'{base}-{counter}'
            counter += 1
        return slug

    @property
    def ratio_display(self) -> str:
        w = self.water_ml_per_base_ml
        if w == w.to_integral_value():
            return f'1 : {int(w)}'
        return f'1 : {w}'

    def calculate_water_ml(self, base_ml: Decimal) -> Decimal:
        base = base_ml if isinstance(base_ml, Decimal) else Decimal(str(base_ml))
        return (base * self.water_ml_per_base_ml).quantize(Decimal('0.01'))

    def calculate_total_ml(self, base_ml: Decimal) -> Decimal:
        base = base_ml if isinstance(base_ml, Decimal) else Decimal(str(base_ml))
        return (base + self.calculate_water_ml(base)).quantize(Decimal('0.01'))


class SiteSettings(models.Model):
    """Configuración global del sitio (singleton): contacto, redes y banner."""

    contact_email = models.EmailField(
        default='juandam594@gmail.com',
        verbose_name='Correo de contacto',
    )
    contact_phone = models.CharField(
        max_length=30,
        default='3128104046',
        verbose_name='Teléfono (visualización)',
    )
    whatsapp_number = models.CharField(
        max_length=64,
        default='573128104046',
        verbose_name='WhatsApp (celular o usuario)',
        help_text='Celular con código de país (573045379501) o usuario (@usuario). Se usa en el botón flotante y wa.me.',
    )
    transporter_name = models.CharField(
        max_length=120,
        blank=True,
        default='',
        verbose_name='Nombre del transportista',
        help_text='Se usa al enviar la ruta del día por WhatsApp.',
    )
    transporter_whatsapp = models.CharField(
        max_length=64,
        blank=True,
        default='',
        verbose_name='WhatsApp del transportista',
        help_text='Celular con código de país (573001112233) o usuario (@usuario).',
    )
    wa_n8n_webhook_url = models.URLField(
        blank=True,
        default='https://automations-n8n.8rktet.easypanel.host/webhook/730e80df-f9fd-4b26-bbbe-8d380d45a14c',
        verbose_name='Webhook n8n (WhatsApp)',
        help_text='URL de producción del webhook n8n que envía mensajes a WhatsApp.',
    )
    wa_n8n_api_key = models.CharField(
        max_length=200,
        blank=True,
        default='',
        verbose_name='Clave API n8n',
        help_text='Se envía en el encabezado x-api-key de cada solicitud al webhook.',
    )
    wa_n8n_phone = models.CharField(
        max_length=80,
        blank=True,
        default='',
        verbose_name='Teléfono o Group ID (n8n)',
        help_text='Número de WhatsApp o ID de grupo que recibe las notificaciones automatizadas.',
    )
    wa_n8n_enabled = models.BooleanField(
        default=True,
        verbose_name='Activar notificaciones WhatsApp (n8n)',
    )
    address_city = models.CharField(
        max_length=100,
        default='Cartagena',
        verbose_name='Ciudad',
    )
    address_country = models.CharField(
        max_length=100,
        default='Colombia',
        verbose_name='País',
    )
    instagram_url = models.URLField(
        blank=True,
        default='https://www.instagram.com/mixlab_co',
        verbose_name='URL de Instagram',
    )
    tiktok_url = models.URLField(
        blank=True,
        default='https://www.tiktok.com/@mixlab_co',
        verbose_name='URL de TikTok',
    )
    facebook_url = models.URLField(blank=True, verbose_name='URL de Facebook')
    # Datos legales para contratos de alquiler (Registro Mercantil)
    company_legal_name = models.CharField(
        max_length=200,
        blank=True,
        default='MIXLAB',
        verbose_name='Razón social (arrendador)',
    )
    company_nit = models.CharField(
        max_length=40,
        blank=True,
        default='902031074-1',
        verbose_name='NIT del arrendador',
    )
    company_address = models.CharField(
        max_length=255,
        blank=True,
        default='Barrio Ciudad Bicentenario, Conjunto Residencial Parques de Bolívar 2',
        verbose_name='Dirección del arrendador',
    )
    company_department = models.CharField(
        max_length=100,
        blank=True,
        default='Bolívar',
        verbose_name='Departamento',
    )
    company_matricula = models.CharField(
        max_length=40,
        blank=True,
        default='10006865',
        verbose_name='Matrícula mercantil',
        help_text='Número de matrícula en Cámara de Comercio.',
    )
    company_rep_name = models.CharField(
        max_length=200,
        blank=True,
        default='',
        verbose_name='Representante legal',
    )
    company_tax_regime = models.CharField(
        max_length=80,
        blank=True,
        default='Régimen común',
        verbose_name='Régimen tributario',
        help_text='Ej: Régimen común, Régimen simple de tributación.',
    )
    company_is_grand_contributor = models.BooleanField(
        default=False,
        verbose_name='¿Es Gran Contribuyente?',
        help_text='Desmarcado: MIXLAB no es Gran Contribuyente (caso habitual). Afecta textos y retención de IVA en cuenta de cobro.',
    )
    dian_invoice_resolution = models.CharField(
        max_length=120,
        blank=True,
        default='',
        verbose_name='Resolución facturación electrónica DIAN',
        help_text='Número de resolución autorizada por la DIAN para factura electrónica.',
    )
    cuenta_cobro_payment_days = models.PositiveSmallIntegerField(
        default=0,
        verbose_name='Plazo cuenta de cobro (días)',
        help_text='0 = contado. Ej: 15 o 30 días para fecha máxima de pago.',
    )
    cuenta_cobro_ica_per_mille = models.DecimalField(
        max_digits=8,
        decimal_places=4,
        default=Decimal('9.6600'),
        verbose_name='ICA cuenta de cobro (‰)',
        help_text='Tarifa de retención de ICA por mil sobre la base (referencia municipal).',
    )
    jurisdiction_city = models.CharField(
        max_length=100,
        blank=True,
        default='Cartagena',
        verbose_name='Ciudad de jurisdicción',
        help_text='Ciudad cuyos jueces conocerán controversias del contrato.',
    )
    promo_banner_text = models.CharField(
        max_length=300,
        blank=True,
        default='',
        verbose_name='Texto del banner promocional',
    )
    review_bonus_percent = models.PositiveIntegerField(
        default=15,
        verbose_name='Bono reseña (% descuento)',
        help_text='Porcentaje de descuento del cupón que se genera al completar la reseña.',
    )
    review_bonus_days = models.PositiveIntegerField(
        default=60,
        verbose_name='Vigencia del bono (días)',
        help_text='Días de validez del cupón desde que el cliente envía la reseña.',
    )
    review_link_days = models.PositiveIntegerField(
        default=30,
        verbose_name='Vigencia del enlace de reseña (días)',
        help_text='Días para que el cliente pueda abrir el enlace y responder.',
    )
    portfolio_title = models.CharField(
        max_length=200,
        blank=True,
        default='Portafolio MixLab Eventos',
        verbose_name='Título del portafolio',
    )
    portfolio_pdf = models.FileField(
        upload_to='portfolio/',
        blank=True,
        null=True,
        validators=[FileExtensionValidator(allowed_extensions=['pdf'])],
        verbose_name='Portafolio PDF (archivo interno)',
        help_text='Archivo opcional solo para administración; no se muestra en la web pública.',
    )
    portfolio_cover = models.ImageField(
        upload_to='portfolio/covers/',
        blank=True,
        null=True,
        verbose_name='Miniatura al compartir',
        help_text='Imagen de vista previa (WhatsApp, redes). Ideal 1200×630 px, JPG o PNG.',
    )
    portfolio_hero_image = models.ImageField(
        upload_to='portfolio/hero/',
        blank=True,
        null=True,
        verbose_name='Imagen hero',
        help_text='Poster / fallback si no hay video o en móviles con ahorro de datos.',
    )
    portfolio_hero_video = models.FileField(
        upload_to='portfolio/hero/',
        blank=True,
        null=True,
        validators=[FileExtensionValidator(allowed_extensions=['mp4', 'webm', 'mov'])],
        verbose_name='Video hero (fondo)',
        help_text='MP4/WEBM corto y liviano. Se reproduce muteado en loop.',
    )
    portfolio_hero_kicker = models.CharField(
        max_length=120,
        blank=True,
        default='MixLab Events',
        verbose_name='Kicker del hero',
    )
    portfolio_hero_title = models.CharField(
        max_length=220,
        blank=True,
        default='Experiencias de granizado y mixología para tu evento',
        verbose_name='Título del hero',
    )
    portfolio_hero_subtitle = models.TextField(
        blank=True,
        default=(
            'Diseñamos estaciones elegantes con máquina, insumos, operario y presentación '
            'para bodas, corporativos y celebraciones en Cartagena.'
        ),
        verbose_name='Subtítulo del hero',
    )
    portfolio_about_image = models.ImageField(
        upload_to='portfolio/about/',
        blank=True,
        null=True,
        verbose_name='Imagen experiencia',
    )
    portfolio_about_title = models.CharField(
        max_length=200,
        blank=True,
        default='La experiencia MixLab',
        verbose_name='Título experiencia',
    )
    portfolio_about_text = models.TextField(
        blank=True,
        default=(
            'Llevamos sabor, servicio y presencia visual a tu celebración. '
            'Cada detalle —desde la puesta en escena hasta el despacho— está pensado '
            'para que tus invitados vivan un momento memorable.'
        ),
        verbose_name='Texto experiencia',
    )
    portfolio_cta_label = models.CharField(
        max_length=80,
        blank=True,
        default='Ver paquetes',
        verbose_name='Texto del botón principal',
    )
    portfolio_cta_message = models.TextField(
        blank=True,
        default='Hola MixLab, quiero cotizar un servicio para mi evento.',
        verbose_name='Mensaje WhatsApp (prefill)',
    )
    portfolio_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Portafolio actualizado en',
    )
    # —— Página Preparación del evento ——
    prep_title = models.CharField(
        max_length=200,
        blank=True,
        default='Preparación del evento',
        verbose_name='Título preparación',
    )
    prep_hero_kicker = models.CharField(
        max_length=120,
        blank=True,
        default='Premium Night',
        verbose_name='Kicker preparación',
    )
    prep_hero_title = models.CharField(
        max_length=220,
        blank=True,
        default='Así preparamos tu celebración',
        verbose_name='Título hero preparación',
    )
    prep_hero_subtitle = models.TextField(
        blank=True,
        default=(
            'Elegancia, exclusividad y coctelería. Un proceso claro y coordinado '
            'para eventos nocturnos: desde la definición del servicio hasta el montaje.'
        ),
        verbose_name='Subtítulo preparación',
    )
    prep_hero_image = models.ImageField(
        upload_to='portfolio/prep/',
        blank=True,
        null=True,
        verbose_name='Imagen hero preparación',
        help_text='Poster / fallback si no hay video.',
    )
    prep_hero_video = models.FileField(
        upload_to='portfolio/prep/',
        blank=True,
        null=True,
        validators=[FileExtensionValidator(allowed_extensions=['mp4', 'webm', 'mov'])],
        verbose_name='Video hero preparación',
        help_text='MP4/WEBM corto. Se reproduce muteado en loop.',
    )
    prep_watch_video = models.FileField(
        upload_to='portfolio/prep/',
        blank=True,
        null=True,
        validators=[FileExtensionValidator(allowed_extensions=['mp4', 'webm', 'mov'])],
        verbose_name='Video “Ver preparación”',
        help_text='Video que se abre al pulsar el botón de play (con audio).',
    )
    prep_product_title = models.CharField(
        max_length=200,
        blank=True,
        default='Presentación del producto',
        verbose_name='Título presentación producto',
    )
    prep_product_text = models.TextField(
        blank=True,
        default=(
            'Mostramos la estación lista para servir: máquina, vasos, toppings y '
            'detalles de marca que convierten el granizado en un momento memorable.'
        ),
        verbose_name='Texto presentación producto',
    )
    prep_product_image = models.ImageField(
        upload_to='portfolio/prep/',
        blank=True,
        null=True,
        verbose_name='Imagen presentación producto',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Configuración del sitio'
        verbose_name_plural = 'Configuración del sitio'

    def __str__(self):
        return 'Configuración del sitio'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def display_address(self) -> str:
        return f'{self.address_city}, {self.address_country}'

    @property
    def whatsapp_url(self) -> str:
        from .whatsapp import wa_me_url
        return wa_me_url(self.whatsapp_number or '')

    @property
    def social_links(self) -> list:
        links = []
        if self.instagram_url:
            links.append(self.instagram_url)
        if self.tiktok_url:
            links.append(self.tiktok_url)
        if self.facebook_url:
            links.append(self.facebook_url)
        return links


class FinanceRecord(models.Model):
    """Registro de gastos y pagos (caja) con notificación opcional a WhatsApp."""

    TYPE_CHOICES = [
        ('gasto', 'Gasto'),
        ('pago', 'Pago'),
    ]
    CATEGORY_CHOICES = [
        ('operacion', 'Operación'),
        ('inventario', 'Inventario / insumos'),
        ('alquiler', 'Alquiler / local'),
        ('nomina', 'Nómina'),
        ('servicios', 'Servicios'),
        ('cliente', 'Pago de cliente'),
        ('proveedor', 'Pago a proveedor'),
        ('otro', 'Otro'),
    ]
    METHOD_CHOICES = [
        ('efectivo', 'Efectivo'),
        ('transferencia', 'Transferencia'),
        ('nequi', 'Nequi'),
        ('daviplata', 'Daviplata'),
    ]

    record_type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES,
        verbose_name='Tipo',
    )
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
        verbose_name='Monto',
    )
    description = models.CharField(max_length=255, verbose_name='Descripción')
    category = models.CharField(
        max_length=30,
        choices=CATEGORY_CHOICES,
        default='otro',
        verbose_name='Categoría',
    )
    payee = models.CharField(
        max_length=160,
        blank=True,
        default='',
        verbose_name='Beneficiario',
        help_text='A quién se le pagó. Obligatorio en nómina.',
    )
    payment_method = models.CharField(
        max_length=20,
        choices=METHOD_CHOICES,
        blank=True,
        default='',
        verbose_name='Medio de pago',
    )
    notes = models.TextField(blank=True, default='', verbose_name='Notas')
    receipt = models.ImageField(
        upload_to='finance/receipts/',
        blank=True,
        null=True,
        verbose_name='Comprobante',
    )
    related_quotation = models.ForeignKey(
        Quotation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='finance_records',
        verbose_name='Cotización relacionada',
    )
    accounting_book = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name='Libro de contabilidad',
        help_text='Movimiento creado en Contabilidad Mixlab, separado de cotizaciones.',
    )
    recorded_at = models.DateField(verbose_name='Fecha del movimiento')
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='finance_records',
        verbose_name='Registrado por',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Gasto / Pago'
        verbose_name_plural = 'Gastos y pagos'
        ordering = ['-recorded_at', '-created_at']

    def __str__(self):
        return f'{self.get_record_type_display()} · {self.amount} · {self.description}'


class PaymentMethod(models.Model):
    """Métodos de pago configurables (bancos / cuentas) para cotizaciones y sitio."""

    ACCOUNT_TYPE_CHOICES = [
        ('ahorros', 'Ahorros'),
        ('corriente', 'Corriente'),
        ('nequi', 'Nequi'),
        ('daviplata', 'Daviplata'),
        ('otro', 'Otro'),
    ]

    DOCUMENT_TYPE_CHOICES = [
        ('cc', 'C.C.'),
        ('nit', 'NIT'),
        ('ce', 'C.E.'),
        ('otro', 'Otro'),
    ]

    account_type = models.CharField(
        max_length=20,
        choices=ACCOUNT_TYPE_CHOICES,
        default='ahorros',
        verbose_name='Tipo de cuenta',
    )
    bank_name = models.CharField(
        max_length=120,
        blank=True,
        default='',
        verbose_name='Banco / entidad',
        help_text='Ej: Bancolombia S.A.',
    )
    bank_logo = models.ImageField(
        upload_to='payment_methods/',
        blank=True,
        null=True,
        verbose_name='Logo del banco',
    )
    holder_name = models.CharField(
        max_length=200,
        verbose_name='A nombre de',
    )
    document_type = models.CharField(
        max_length=10,
        choices=DOCUMENT_TYPE_CHOICES,
        default='cc',
        verbose_name='Tipo doc.',
    )
    document_number = models.CharField(
        max_length=40,
        verbose_name='NIT o C.C.',
    )
    account_number = models.CharField(
        max_length=60,
        verbose_name='Número de cuenta',
    )
    breb_key = models.CharField(
        max_length=80,
        blank=True,
        default='',
        verbose_name='Llave BREB (opcional)',
    )
    is_active = models.BooleanField(default=True, verbose_name='Activo')
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Método de pago'
        verbose_name_plural = 'Métodos de pago'
        ordering = ['sort_order', 'id']

    def __str__(self):
        bank = self.bank_name or self.get_account_type_display()
        return f'{bank} · {self.account_number}'

    @property
    def document_display(self) -> str:
        return f'{self.get_document_type_display()} {self.document_number}'.strip()


class SidebarBanner(models.Model):
    """Publicidad en banner lateral del sitio (proporción 2:3)."""

    title = models.CharField(
        max_length=120,
        verbose_name='Título (interno)',
        help_text='Solo para identificarlo en el panel de administración.',
    )
    image = models.ImageField(
        upload_to='banners/sidebar/',
        verbose_name='Imagen',
        help_text='Proporción 2:3 (ancho:alto). Se guarda en Supabase (bucket Mixlaba).',
    )
    alt_text = models.CharField(
        max_length=200,
        blank=True,
        verbose_name='Texto alternativo',
        help_text='Descripción breve de la imagen para accesibilidad.',
    )
    link_url = models.URLField(
        blank=True,
        verbose_name='Enlace (opcional)',
        help_text='Si se indica, la imagen será clicable.',
    )
    open_in_new_tab = models.BooleanField(
        default=True,
        verbose_name='Abrir enlace en nueva pestaña',
    )
    is_active = models.BooleanField(default=True, verbose_name='Activo')
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Banner lateral'
        verbose_name_plural = 'Banners laterales'
        ordering = ['sort_order', '-created_at']

    def __str__(self):
        return self.title


class PromoBanner(models.Model):
    """Imágenes del banner promocional superior del sitio."""

    title = models.CharField(
        max_length=120,
        verbose_name='Título (interno)',
        help_text='Solo para identificarlo en el panel de administración.',
    )
    image = models.ImageField(
        upload_to='promo-banners/',
        verbose_name='Imagen',
        help_text='Banner ancho superior. Se guarda en Supabase (bucket Mixlaba).',
    )
    alt_text = models.CharField(
        max_length=200,
        blank=True,
        verbose_name='Texto alternativo',
    )
    link_url = models.URLField(
        blank=True,
        verbose_name='Enlace (opcional)',
    )
    open_in_new_tab = models.BooleanField(
        default=True,
        verbose_name='Abrir enlace en nueva pestaña',
    )
    is_active = models.BooleanField(default=True, verbose_name='Activo')
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Banner promocional'
        verbose_name_plural = 'Banners promocionales'
        ordering = ['sort_order', '-created_at']

    def __str__(self):
        return self.title


class DrinzzContractConfig(models.Model):
    """
    Contrato marco de colaboración operativa Drinzz (singleton).
    Editable por admin: términos comerciales y cláusulas adicionales.
    """

    operator_brand = models.CharField(
        max_length=120,
        default='Drinzz',
        verbose_name='Marca del operador',
    )
    operator_legal_name = models.CharField(
        max_length=200,
        blank=True,
        default='MIXLAB',
        verbose_name='Razón social del operador',
        help_text='Operador del modelo Drinzz (persona natural / marca MixLab).',
    )
    operator_nit = models.CharField(
        max_length=40,
        blank=True,
        default='902031074-1',
        verbose_name='NIT del operador',
    )
    operator_address = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name='Dirección del operador',
    )
    operator_city = models.CharField(
        max_length=100,
        blank=True,
        default='Cartagena',
        verbose_name='Ciudad del operador',
    )
    operator_rep_name = models.CharField(
        max_length=200,
        blank=True,
        default='',
        verbose_name='Representante legal del operador',
    )
    associate_pct = models.PositiveIntegerField(
        default=30,
        verbose_name='% utilidades asociado (meta facturación)',
        help_text='Porcentaje del asociado cuando la facturación mensual supera el umbral.',
    )
    operator_pct = models.PositiveIntegerField(
        default=70,
        verbose_name='% utilidades operador (meta facturación)',
        help_text='Porcentaje del operador cuando la facturación mensual supera el umbral.',
    )
    associate_pct_month1 = models.PositiveIntegerField(
        default=20,
        verbose_name='% utilidades asociado (primer mes)',
    )
    operator_pct_month1 = models.PositiveIntegerField(
        default=80,
        verbose_name='% utilidades operador (primer mes)',
    )
    billing_threshold = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('6000000.00'),
        verbose_name='Umbral de facturación mensual (COP)',
        help_text='Facturación mensual a partir de la cual aplica el reparto 30/70.',
    )
    maintain_bonus_pct = models.PositiveIntegerField(
        default=10,
        verbose_name='% bonificación por mantener meta',
        help_text='Si se mantiene facturación sobre el umbral en meses siguientes, la liquidación del asociado sube este porcentaje.',
    )
    expenses_assumed = models.TextField(
        default='Luz (consumo eléctrico del punto), insumos (bases, vasos, tapas y consumibles) y alquiler conforme al esquema del punto.',
        verbose_name='Gastos asumidos por el operador',
    )
    provides_operators = models.BooleanField(
        default=True,
        verbose_name='El operador puede colocar personal operador',
    )
    estimated_income_min = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('500000.00'),
        verbose_name='Ingreso estimado mínimo asociado (COP)',
    )
    estimated_income_max = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('3500000.00'),
        verbose_name='Ingreso estimado máximo asociado (COP)',
    )
    contract_duration_months = models.PositiveIntegerField(
        default=12,
        verbose_name='Duración inicial (meses)',
    )
    renewal_auto = models.BooleanField(
        default=True,
        verbose_name='Renovación automática',
    )
    termination_notice_days = models.PositiveIntegerField(
        default=30,
        verbose_name='Días de preaviso para terminación',
    )
    settlement_days = models.PositiveIntegerField(
        default=10,
        verbose_name='Días hábiles para liquidación de utilidades',
        help_text='Plazo para liquidar y pagar utilidades del periodo.',
    )
    jurisdiction_city = models.CharField(
        max_length=100,
        default='Cartagena',
        verbose_name='Ciudad de jurisdicción',
    )
    object_clause = models.TextField(
        verbose_name='Cláusula de objeto',
        default=(
            'El presente contrato tiene por objeto establecer una colaboración operativa '
            'para la instalación, puesta en marcha y explotación de un punto de venta de '
            'granizados (bebidas congeladas) dentro de un local comercial del ASOCIADO, '
            'bajo la marca y modelo operativo Drinzz. El OPERADOR aporta la infraestructura, '
            'insumos y operación; el ASOCIADO aporta el espacio físico y el flujo de clientes '
            'del establecimiento.'
        ),
    )
    associate_obligations = models.TextField(
        verbose_name='Obligaciones del asociado',
        default=(
            '1) Facilitar un espacio adecuado, seguro y visible dentro del local para el punto.\n'
            '2) Permitir el acceso del OPERADOR y su personal para instalación, reposición, '
            'mantenimiento y operación.\n'
            '3) No interferir en la operación diaria ni en la calidad del producto.\n'
            '4) Informar de inmediato cualquier daño, hurto, falla o incidente.\n'
            '5) Abstenerse de comercializar productos competidores de granizados en el mismo '
            'espacio durante la vigencia, salvo autorización escrita del OPERADOR.'
        ),
    )
    operator_obligations = models.TextField(
        verbose_name='Obligaciones del operador',
        default=(
            '1) Instalar y mantener la infraestructura del punto de granizados.\n'
            '2) Asumir los gastos de luz, insumos y alquiler conforme al esquema pactado.\n'
            '3) Proveer operadores cuando se acuerde para la atención del punto.\n'
            '4) Reponer insumos y garantizar continuidad operativa razonable.\n'
            '5) Registrar compras, gastos y ventas del punto de forma automatizada en Biztra, '
            'garantizando transparencia total en la información operativa y financiera.\n'
            '6) Liquidar utilidades en los plazos acordados con base en los registros del sistema.'
        ),
    )
    transparency_clause = models.TextField(
        verbose_name='Cláusula de transparencia (Biztra)',
        default=(
            'Todas las compras, gastos y ventas del punto se registrarán de manera automatizada '
            'a través de la plataforma Biztra, con el fin de garantizar total transparencia '
            'frente al ASOCIADO. El ASOCIADO podrá conocer, conforme a los accesos y reportes '
            'habilitados, la información de ventas, costos y liquidaciones del punto. '
            'Las partes reconocen que Biztra es la fuente operativa de registro para efectos '
            'de control, seguimiento y liquidación de utilidades.'
        ),
        help_text='Se incluye en el contrato PDF y en la página de alianza.',
    )
    additional_clauses = models.TextField(
        blank=True,
        default='',
        verbose_name='Cláusulas adicionales (editables)',
        help_text='Texto libre que se insertará al final del contrato, antes de firmas. Una cláusula por párrafo.',
    )
    disclaimer_income = models.TextField(
        verbose_name='Aviso sobre ingresos estimados',
        default=(
            'Las cifras de ingreso estimado del ASOCIADO son referenciales, basadas en la '
            'experiencia de puntos en operación, y no constituyen garantía ni promesa de '
            'resultados. El rendimiento real depende de ubicación, flujo de clientes, '
            'horarios, temporada y demás factores del mercado.'
        ),
    )
    version_label = models.CharField(
        max_length=40,
        default='v1.0',
        verbose_name='Versión del contrato',
    )
    is_published = models.BooleanField(
        default=True,
        verbose_name='Publicar descarga en la página de alianza',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Contrato Drinzz'
        verbose_name_plural = 'Contrato Drinzz'

    def __str__(self):
        return f'Contrato Drinzz {self.version_label}'

    def save(self, *args, **kwargs):
        self.pk = 1
        if self.associate_pct is not None and (int(self.associate_pct) + int(self.operator_pct or 0)) != 100:
            self.operator_pct = max(0, 100 - int(self.associate_pct))
        if self.associate_pct_month1 is not None and (
            int(self.associate_pct_month1) + int(self.operator_pct_month1 or 0)
        ) != 100:
            self.operator_pct_month1 = max(0, 100 - int(self.associate_pct_month1))
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class PortfolioPackage(models.Model):
    """Paquete destacado en el portafolio web de eventos."""

    title = models.CharField(max_length=160, verbose_name='Título')
    description = models.TextField(blank=True, default='', verbose_name='Descripción')
    machine = models.ForeignKey(
        'Product',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='portfolio_packages',
        verbose_name='Tipo de máquina',
        help_text='Granizadora / máquina asociada al paquete.',
    )
    price_total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Precio total',
        help_text='Monto numérico COP del paquete (se usa en cotización).',
    )
    price_label = models.CharField(
        max_length=80,
        blank=True,
        default='',
        verbose_name='Etiqueta de precio',
        help_text='Ej: Desde $390.000 (texto visible en la landing).',
    )
    image = models.ImageField(
        upload_to='portfolio/packages/',
        blank=True,
        null=True,
        verbose_name='Imagen',
    )
    link_url = models.CharField(
        max_length=300,
        blank=True,
        default='',
        verbose_name='URL opcional',
        help_text='Ej: /eventos/ o enlace externo.',
    )
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    is_active = models.BooleanField(default=True, db_index=True, verbose_name='Activo')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Paquete de portafolio'
        verbose_name_plural = 'Paquetes de portafolio'
        ordering = ['sort_order', 'id']

    def __str__(self):
        return self.title


class PortfolioGalleryImage(models.Model):
    """Foto de la galería del portafolio web."""

    image = models.ImageField(upload_to='portfolio/gallery/', verbose_name='Imagen')
    caption = models.CharField(max_length=200, blank=True, default='', verbose_name='Pie')
    location = models.CharField(
        max_length=160,
        blank=True,
        default='',
        verbose_name='Ubicación',
        help_text='Ej: Cartagena, Hotel Santa Clara.',
    )
    event_date = models.DateField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Fecha del evento',
        help_text='Se usa para ordenar la galería (más recientes primero).',
    )
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    is_active = models.BooleanField(default=True, db_index=True, verbose_name='Activa')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Foto de galería'
        verbose_name_plural = 'Fotos de galería'
        ordering = ['-event_date', '-created_at', 'id']

    def __str__(self):
        return self.caption or self.location or f'Galería #{self.pk}'


class PortfolioAddon(models.Model):
    """Servicios adicionales del portafolio (stickers, alcohol, personalización, etc.)."""

    title = models.CharField(max_length=160, verbose_name='Título')
    description = models.TextField(blank=True, default='', verbose_name='Descripción')
    price_total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Precio total',
        help_text='Monto numérico COP del adicional (se usa en cotización).',
    )
    price_label = models.CharField(
        max_length=80,
        blank=True,
        default='',
        verbose_name='Etiqueta de precio',
        help_text='Ej: Desde $50.000 · Consultar (texto visible en la landing).',
    )
    image = models.ImageField(
        upload_to='portfolio/addons/',
        blank=True,
        null=True,
        verbose_name='Imagen',
    )
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    is_active = models.BooleanField(default=True, db_index=True, verbose_name='Activo')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Adicional de portafolio'
        verbose_name_plural = 'Adicionales de portafolio'
        ordering = ['sort_order', 'id']

    def __str__(self):
        return self.title


class AdvisorClientInvite(models.Model):
    """Enlace con tiempo límite para que el cliente complete paquete, adicionales y sabores."""

    token = models.CharField(max_length=48, unique=True, db_index=True, verbose_name='Token')
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='advisor_invites',
        verbose_name='Asesor',
    )
    label = models.CharField(max_length=160, blank=True, default='', verbose_name='Referencia')
    advisor_message = models.TextField(blank=True, default='', verbose_name='Mensaje para el cliente')
    expires_at = models.DateTimeField(verbose_name='Cierra el')
    flavor_limit = models.PositiveIntegerField(default=3, verbose_name='Sabores que puede elegir')
    package = models.ForeignKey(
        PortfolioPackage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='advisor_invites',
        verbose_name='Paquete elegido por el asesor',
    )
    advisor_addons = models.ManyToManyField(
        PortfolioAddon,
        blank=True,
        related_name='advisor_preset_invites',
        verbose_name='Adicionales elegidos por el asesor',
    )
    client_name = models.CharField(max_length=200, blank=True, default='', verbose_name='Nombre del cliente')
    client_phone = models.CharField(max_length=40, blank=True, default='', verbose_name='Teléfono')
    client_email = models.EmailField(blank=True, default='', verbose_name='Correo')
    event_date = models.DateField(null=True, blank=True, verbose_name='Fecha del evento')
    address = models.CharField(max_length=200, blank=True, default='', verbose_name='Dirección')
    city = models.CharField(max_length=120, blank=True, default='', verbose_name='Ciudad')
    client_note = models.TextField(blank=True, default='', verbose_name='Nota del cliente')
    chosen_package = models.ForeignKey(
        PortfolioPackage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='client_chosen_invites',
        verbose_name='Paquete elegido por el cliente',
    )
    chosen_addons = models.ManyToManyField(
        PortfolioAddon,
        blank=True,
        related_name='client_chosen_invites',
        verbose_name='Adicionales elegidos por el cliente',
    )
    chosen_flavors = models.ManyToManyField(
        'Product',
        blank=True,
        related_name='advisor_flavor_choices',
        verbose_name='Sabores elegidos',
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name='Enviado el')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Enlace del asesor'
        verbose_name_plural = 'Enlaces del asesor'
        ordering = ['-created_at']

    def __str__(self):
        return self.label or self.client_name or self.token

    @property
    def is_expired(self):
        return timezone.now() >= self.expires_at

    @property
    def is_open(self):
        return self.submitted_at is None and not self.is_expired


class PrepStage(models.Model):
    """Etapa del proceso de preparación del evento."""

    title = models.CharField(max_length=160, verbose_name='Título')
    description = models.TextField(blank=True, default='', verbose_name='Descripción')
    image = models.ImageField(
        upload_to='portfolio/prep/stages/',
        blank=True,
        null=True,
        verbose_name='Imagen',
    )
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    is_active = models.BooleanField(default=True, db_index=True, verbose_name='Activa')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Etapa de preparación'
        verbose_name_plural = 'Etapas de preparación'
        ordering = ['sort_order', 'id']

    def __str__(self):
        return self.title


class FlowDiagram(models.Model):
    """Diagrama de flujo (Mermaid) editable y publicable."""

    STATUS_DRAFT = 'draft'
    STATUS_PUBLISHED = 'published'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Borrador'),
        (STATUS_PUBLISHED, 'Publicado'),
    ]

    title = models.CharField(max_length=200, verbose_name='Título')
    slug = models.SlugField(max_length=220, unique=True, verbose_name='Slug')
    description = models.TextField(blank=True, default='', verbose_name='Descripción')
    category = models.CharField(
        max_length=80,
        blank=True,
        default='general',
        verbose_name='Categoría',
        help_text='Ej: conversacion, operaciones, ventas.',
    )
    mermaid_source = models.TextField(
        verbose_name='Código Mermaid',
        help_text='Diagrama en sintaxis Mermaid (flowchart, sequence, etc.).',
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_DRAFT,
        db_index=True,
        verbose_name='Estado',
    )
    sort_order = models.PositiveIntegerField(default=0, verbose_name='Orden')
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='flow_diagrams_created',
        verbose_name='Creado por',
    )
    published_at = models.DateTimeField(null=True, blank=True, verbose_name='Publicado en')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Diagrama de flujo'
        verbose_name_plural = 'Diagramas de flujo'
        ordering = ['sort_order', 'title']

    def __str__(self):
        return self.title

    @property
    def is_published(self) -> bool:
        return self.status == self.STATUS_PUBLISHED

    def publish(self, *, save: bool = True):
        self.status = self.STATUS_PUBLISHED
        self.published_at = timezone.now()
        if save:
            self.save(update_fields=['status', 'published_at', 'updated_at'])

    def unpublish(self, *, save: bool = True):
        self.status = self.STATUS_DRAFT
        if save:
            self.save(update_fields=['status', 'updated_at'])

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title) or 'diagrama'
            slug = base
            n = 2
            while FlowDiagram.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f'{base}-{n}'
                n += 1
            self.slug = slug
        super().save(*args, **kwargs)


# Facturación electrónica DIAN (modelos en subpaquete store.dian)
from store.dian.models import (  # noqa: E402, F401
    DianElectronicInvoice,
    DianHabilitacionBatch,
    DianHabilitacionDocument,
    DianInvoiceSequence,
    DianSubmissionLog,
)

# MixLab Managers — ejecución y productividad
from store.inbox_models import (  # noqa: E402, F401
    InboxAlert,
    InboxContactRegistration,
    InboxPreset,
    InboxPresetImage,
    N8nConversation,
    N8nConversationAnalysis,
    N8nCustomer,
    N8nMessage,
    N8nOpportunity,
)
from store.managers_models import (  # noqa: E402, F401
    ActivityCategory,
    ActivityInstance,
    ActivityTemplate,
    ManagerDecisionGoal,
    ManagerProfile,
    ManagerSettings,
    ManagerWeekSnapshot,
    PointLedger,
    SalesDecisionDef,
    SalesDecisionLog,
    SalesDecisionProgress,
    SalesMonthCell,
    SalesWheelBoard,
    SalesWheelCellMark,
)
