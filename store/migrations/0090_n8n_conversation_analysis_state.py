from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0089_n8n_opportunity_state'),
    ]

    operations = [
        migrations.CreateModel(
            name='N8nConversationAnalysis',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('conversation_id', models.BigIntegerField()),
                ('opportunity_id', models.BigIntegerField(blank=True, null=True)),
                ('analysis_version', models.CharField(blank=True, max_length=50, null=True)),
                ('customer_intent', models.TextField(blank=True, null=True)),
                ('product_interest', models.TextField(blank=True, null=True)),
                ('needs_identified', models.BooleanField(blank=True, null=True)),
                ('information_delivered', models.BooleanField(blank=True, null=True)),
                ('availability_confirmed', models.BooleanField(blank=True, null=True)),
                ('portfolio_sent', models.BooleanField(blank=True, null=True)),
                ('quote_delivered', models.BooleanField(blank=True, null=True)),
                ('negotiation_detected', models.BooleanField(blank=True, null=True)),
                ('sale_confirmed', models.BooleanField(blank=True, null=True)),
                ('lost', models.BooleanField(blank=True, null=True)),
                ('current_stage', models.CharField(blank=True, max_length=100, null=True)),
                ('objections', models.JSONField(default=list)),
                ('missing_information', models.JSONField(default=list)),
                ('customer_questions', models.JSONField(default=list)),
                ('next_action', models.TextField(blank=True, null=True)),
                ('summary', models.TextField(blank=True, null=True)),
                ('evidence', models.JSONField(default=dict)),
                ('confidence', models.DecimalField(blank=True, decimal_places=4, max_digits=5, null=True)),
                ('raw_analysis', models.JSONField(default=dict)),
                ('analyzed_at', models.DateTimeField()),
            ],
            options={
                'db_table': 'n8n_conversation_analysis',
                'ordering': ['-analyzed_at', '-id'],
                'managed': False,
            },
        ),
    ]
