"""Contactos y conversaciones de WhatsApp (tablas n8n_, no administradas por Django)."""

from django.db import models


class N8nCustomer(models.Model):
    phone = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255, blank=True, null=True)
    is_customer = models.BooleanField(default=False)
    is_supplier = models.BooleanField(default=False)
    is_team_member = models.BooleanField(default=False)
    customer_type = models.CharField(max_length=30, blank=True, null=True)
    contact_category = models.CharField(max_length=50, blank=True, null=True)
    first_seen_at = models.DateTimeField(blank=True, null=True)
    last_seen_at = models.DateTimeField(blank=True, null=True)
    total_conversations = models.IntegerField(default=0)
    total_opportunities = models.IntegerField(default=0)
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = 'n8n_customers'

    def __str__(self):
        return (self.name or '').strip() or self.phone

    @property
    def role_labels(self):
        labels = []
        if self.is_customer:
            labels.append('Cliente')
        if self.is_supplier:
            labels.append('Proveedor')
        if self.is_team_member:
            labels.append('Equipo')
        return labels


class N8nConversation(models.Model):
    external_id = models.CharField(max_length=255, unique=True)
    customer = models.ForeignKey(
        N8nCustomer,
        models.DO_NOTHING,
        db_column='customer_id',
        blank=True,
        null=True,
        related_name='conversations',
    )
    channel = models.CharField(max_length=50, default='whatsapp')
    started_at = models.DateTimeField(blank=True, null=True)
    last_message_at = models.DateTimeField(blank=True, null=True)
    ended_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(max_length=50, blank=True, null=True)
    assigned_agent = models.CharField(max_length=255, blank=True, null=True)
    source = models.CharField(max_length=255, blank=True, null=True)
    campaign = models.CharField(max_length=255, blank=True, null=True)
    is_first_conversation = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = 'n8n_conversations'
        ordering = ['-last_message_at', '-id']

    def __str__(self):
        return self.external_id


class N8nOpportunity(models.Model):
    """Oportunidad comercial de WF02. Solo lectura desde el inbox."""

    conversation_id = models.BigIntegerField(blank=True, null=True)
    external_id = models.CharField(max_length=255, blank=True, null=True)
    current_stage = models.CharField(max_length=100)
    status = models.CharField(max_length=50)
    first_contact_at = models.DateTimeField(blank=True, null=True)
    metadata = models.JSONField(default=dict)
    updated_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = 'n8n_opportunities'

    def __str__(self):
        return self.external_id or str(self.pk)


class N8nConversationAnalysis(models.Model):
    """Último análisis de la IA. Solo lectura desde el inbox."""

    conversation_id = models.BigIntegerField()
    opportunity_id = models.BigIntegerField(blank=True, null=True)
    analysis_version = models.CharField(max_length=50, blank=True, null=True)
    customer_intent = models.TextField(blank=True, null=True)
    product_interest = models.TextField(blank=True, null=True)
    needs_identified = models.BooleanField(blank=True, null=True)
    information_delivered = models.BooleanField(blank=True, null=True)
    availability_confirmed = models.BooleanField(blank=True, null=True)
    portfolio_sent = models.BooleanField(blank=True, null=True)
    quote_delivered = models.BooleanField(blank=True, null=True)
    negotiation_detected = models.BooleanField(blank=True, null=True)
    sale_confirmed = models.BooleanField(blank=True, null=True)
    lost = models.BooleanField(blank=True, null=True)
    current_stage = models.CharField(max_length=100, blank=True, null=True)
    objections = models.JSONField(default=list)
    missing_information = models.JSONField(default=list)
    customer_questions = models.JSONField(default=list)
    next_action = models.TextField(blank=True, null=True)
    summary = models.TextField(blank=True, null=True)
    evidence = models.JSONField(default=dict)
    confidence = models.DecimalField(max_digits=5, decimal_places=4, blank=True, null=True)
    raw_analysis = models.JSONField(default=dict)
    analyzed_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = 'n8n_conversation_analysis'
        ordering = ['-analyzed_at', '-id']

    def __str__(self):
        return str(self.conversation_id)


class InboxAlert(models.Model):
    """Aviso de no leído. No vive en n8n_*: n8n reescribe esas filas."""

    conversation_id = models.BigIntegerField(unique=True)
    last_message_id = models.BigIntegerField(default=0)
    last_read_message_id = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'inbox_alerts'

    @property
    def is_unread(self):
        return self.last_message_id > self.last_read_message_id


class N8nMessage(models.Model):
    external_id = models.CharField(max_length=255, blank=True, null=True, unique=True)
    conversation = models.ForeignKey(
        N8nConversation,
        models.DO_NOTHING,
        db_column='conversation_id',
        blank=True,
        null=True,
        related_name='messages',
    )
    customer = models.ForeignKey(
        N8nCustomer,
        models.DO_NOTHING,
        db_column='customer_id',
        blank=True,
        null=True,
        related_name='messages',
    )
    sender_type = models.CharField(max_length=30, blank=True, null=True)
    sender_name = models.CharField(max_length=255, blank=True, null=True)
    content = models.TextField(blank=True, null=True)
    message_type = models.CharField(max_length=50, default='text')
    is_incoming = models.BooleanField(blank=True, null=True)
    is_automated = models.BooleanField(default=False)
    timestamp = models.DateTimeField(blank=True, null=True)
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = 'n8n_messages'
        ordering = ['timestamp', 'id']

    def __str__(self):
        return self.external_id or str(self.pk)
