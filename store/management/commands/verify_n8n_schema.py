"""Inspecciona las tablas public.n8n_* sin insertar ni modificar datos."""

from django.core.management.base import BaseCommand
from django.db import connection


EXPECTED_TABLES = (
    'n8n_customers',
    'n8n_conversations',
    'n8n_messages',
    'n8n_opportunities',
    'n8n_funnel_events',
    'n8n_availability_checks',
    'n8n_followups',
    'n8n_objections',
    'n8n_discounts',
    'n8n_quotes',
    'n8n_payments',
    'n8n_services',
    'n8n_service_changes',
    'n8n_conversation_analysis',
    'n8n_daily_metrics',
    'n8n_strategy_reports',
)

EXPECTED_UNIQUE = {
    'n8n_customers_phone_key',
    'n8n_conversations_external_id_key',
    'n8n_messages_external_id_key',
    'n8n_opportunities_external_id_key',
    'n8n_services_opportunity_id_key',
    'n8n_daily_metrics_metric_date_key',
}

EXPECTED_FKS = {
    'n8n_conversations_customer_id_fkey',
    'n8n_messages_conversation_id_fkey',
    'n8n_messages_customer_id_fkey',
    'n8n_opportunities_customer_id_fkey',
    'n8n_opportunities_conversation_id_fkey',
    'n8n_funnel_events_opportunity_id_fkey',
    'n8n_funnel_events_conversation_id_fkey',
    'n8n_availability_checks_opportunity_id_fkey',
    'n8n_followups_opportunity_id_fkey',
    'n8n_followups_conversation_id_fkey',
    'n8n_objections_opportunity_id_fkey',
    'n8n_objections_conversation_id_fkey',
    'n8n_discounts_opportunity_id_fkey',
    'n8n_quotes_opportunity_id_fkey',
    'n8n_payments_opportunity_id_fkey',
    'n8n_payments_quote_id_fkey',
    'n8n_services_opportunity_id_fkey',
    'n8n_services_customer_id_fkey',
    'n8n_services_quote_id_fkey',
    'n8n_service_changes_service_id_fkey',
    'n8n_conversation_analysis_conversation_id_fkey',
    'n8n_conversation_analysis_opportunity_id_fkey',
}

EXPECTED_INDEXES = {
    'n8n_customers_phone_key',
    'idx_n8n_customers_last_seen_at',
    'idx_n8n_customers_is_customer',
    'idx_n8n_customers_is_supplier',
    'idx_n8n_customers_is_team_member',
    'n8n_conversations_external_id_key',
    'idx_n8n_conversations_customer_id',
    'idx_n8n_conversations_started_at',
    'idx_n8n_conversations_status',
    'idx_n8n_conversations_assigned_agent',
    'n8n_messages_external_id_key',
    'idx_n8n_messages_conversation_id',
    'idx_n8n_messages_customer_id',
    'idx_n8n_messages_timestamp',
    'n8n_opportunities_external_id_key',
    'idx_n8n_opportunities_customer_id',
    'idx_n8n_opportunities_conversation_id',
    'idx_n8n_opportunities_event_date',
    'idx_n8n_opportunities_current_stage',
    'idx_n8n_opportunities_status',
    'idx_n8n_opportunities_created_at',
    'idx_n8n_opportunities_city',
    'idx_n8n_funnel_events_opportunity_id',
    'idx_n8n_funnel_events_changed_at',
    'idx_n8n_funnel_events_new_stage',
    'idx_n8n_availability_checks_opportunity_id',
    'idx_n8n_availability_checks_requested_date',
    'idx_n8n_availability_checks_checked_at',
    'idx_n8n_followups_opportunity_id',
    'idx_n8n_followups_status',
    'idx_n8n_followups_scheduled_at',
    'idx_n8n_followups_followup_type',
    'idx_n8n_objections_opportunity_id',
    'idx_n8n_objections_category',
    'idx_n8n_objections_created_at',
    'idx_n8n_discounts_opportunity_id',
    'idx_n8n_discounts_status',
    'idx_n8n_discounts_offered_at',
    'idx_n8n_quotes_opportunity_id',
    'idx_n8n_quotes_status',
    'idx_n8n_quotes_sent_at',
    'idx_n8n_payments_opportunity_id',
    'idx_n8n_payments_quote_id',
    'idx_n8n_payments_status',
    'idx_n8n_payments_verified_at',
    'n8n_services_opportunity_id_key',
    'idx_n8n_services_event_date',
    'idx_n8n_services_service_status',
    'idx_n8n_services_city',
    'idx_n8n_service_changes_service_id',
    'idx_n8n_service_changes_requested_at',
    'idx_n8n_service_changes_status',
    'idx_n8n_conversation_analysis_conversation_id',
    'idx_n8n_conversation_analysis_opportunity_id',
    'idx_n8n_conversation_analysis_analyzed_at',
    'n8n_daily_metrics_metric_date_key',
    'idx_n8n_strategy_reports_period_start',
    'idx_n8n_strategy_reports_period_end',
    'idx_n8n_strategy_reports_report_type',
}

EXPECTED_JSONB = {
    ('n8n_customers', 'metadata'),
    ('n8n_conversations', 'metadata'),
    ('n8n_messages', 'metadata'),
    ('n8n_opportunities', 'metadata'),
    ('n8n_availability_checks', 'metadata'),
    ('n8n_followups', 'metadata'),
    ('n8n_objections', 'metadata'),
    ('n8n_discounts', 'metadata'),
    ('n8n_quotes', 'items'),
    ('n8n_quotes', 'metadata'),
    ('n8n_payments', 'metadata'),
    ('n8n_services', 'service_details'),
    ('n8n_services', 'flavors'),
    ('n8n_services', 'metadata'),
    ('n8n_service_changes', 'previous_value'),
    ('n8n_service_changes', 'new_value'),
    ('n8n_service_changes', 'metadata'),
    ('n8n_conversation_analysis', 'objections'),
    ('n8n_conversation_analysis', 'missing_information'),
    ('n8n_conversation_analysis', 'customer_questions'),
    ('n8n_conversation_analysis', 'evidence'),
    ('n8n_conversation_analysis', 'raw_analysis'),
    ('n8n_strategy_reports', 'diagnosis'),
    ('n8n_strategy_reports', 'recommendations'),
    ('n8n_strategy_reports', 'metrics_snapshot'),
}


class Command(BaseCommand):
    help = 'Revisa la estructura public.n8n_* sin escribir en la base.'

    def handle(self, *args, **options):
        vendor = connection.vendor
        self.stdout.write(f'Motor: {vendor}')
        if vendor != 'postgresql':
            self.stderr.write(self.style.ERROR(
                'Esta revisión es para PostgreSQL. La conexión actual no lo es.'
            ))
            return

        with connection.cursor() as cursor:
            cursor.execute('SELECT current_schema()')
            schema = cursor.fetchone()[0]
            self.stdout.write(f'Esquema de sesión: {schema}')

            cursor.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = ANY(%s)
                """,
                [list(EXPECTED_TABLES)],
            )
            found_tables = {row[0] for row in cursor.fetchall()}

            cursor.execute(
                """
                SELECT c.relname
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_index i ON i.indexrelid = c.oid
                WHERE n.nspname = 'public'
                  AND c.relname = ANY(%s)
                """,
                [list(EXPECTED_INDEXES)],
            )
            found_indexes = {row[0] for row in cursor.fetchall()}

            cursor.execute(
                """
                SELECT con.conname, con.contype
                FROM pg_constraint con
                JOIN pg_namespace n ON n.oid = con.connamespace
                WHERE n.nspname = 'public'
                  AND con.conname = ANY(%s)
                """,
                [list(EXPECTED_UNIQUE | EXPECTED_FKS)],
            )
            constraints = {row[0]: row[1] for row in cursor.fetchall()}

            cursor.execute(
                """
                SELECT table_name, column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND udt_name = 'jsonb'
                  AND table_name = ANY(%s)
                """,
                [list(EXPECTED_TABLES)],
            )
            found_jsonb = {(row[0], row[1]) for row in cursor.fetchall()}

            cursor.execute(
                """
                SELECT table_name
                FROM information_schema.table_constraints
                WHERE table_schema = 'public'
                  AND constraint_type = 'PRIMARY KEY'
                  AND table_name = ANY(%s)
                """,
                [list(EXPECTED_TABLES)],
            )
            found_pk = {row[0] for row in cursor.fetchall()}

            cursor.execute(
                """
                SELECT name, applied
                FROM django_migrations
                WHERE app = 'store' AND name = '0085_n8n_sales_intelligence'
                """
            )
            registered = cursor.fetchone()

        missing_tables = [name for name in EXPECTED_TABLES if name not in found_tables]
        missing_pk = [name for name in EXPECTED_TABLES if name not in found_pk]
        missing_unique = sorted(name for name in EXPECTED_UNIQUE if constraints.get(name) != 'u')
        missing_fks = sorted(name for name in EXPECTED_FKS if constraints.get(name) != 'f')
        missing_indexes = sorted(EXPECTED_INDEXES - found_indexes)
        missing_jsonb = sorted(EXPECTED_JSONB - found_jsonb)

        self.stdout.write(f'Tablas: {len(found_tables)}/{len(EXPECTED_TABLES)}')
        self.stdout.write(f'Claves primarias: {len(found_pk)}/{len(EXPECTED_TABLES)}')
        self.stdout.write(f'UNIQUE: {len(EXPECTED_UNIQUE) - len(missing_unique)}/{len(EXPECTED_UNIQUE)}')
        self.stdout.write(f'FOREIGN KEY: {len(EXPECTED_FKS) - len(missing_fks)}/{len(EXPECTED_FKS)}')
        self.stdout.write(f'Índices: {len(EXPECTED_INDEXES) - len(missing_indexes)}/{len(EXPECTED_INDEXES)}')
        self.stdout.write(f'JSONB: {len(EXPECTED_JSONB) - len(missing_jsonb)}/{len(EXPECTED_JSONB)}')
        if registered:
            self.stdout.write(f'Migración registrada: sí ({registered[1]})')
        else:
            self.stdout.write('Migración registrada: no')

        problems = []
        if missing_tables:
            problems.append('Tablas faltantes: ' + ', '.join(missing_tables))
        if missing_pk:
            problems.append('Sin PRIMARY KEY: ' + ', '.join(missing_pk))
        if missing_unique:
            problems.append('UNIQUE faltantes: ' + ', '.join(missing_unique))
        if missing_fks:
            problems.append('FOREIGN KEY faltantes: ' + ', '.join(missing_fks))
        if missing_indexes:
            problems.append('Índices faltantes: ' + ', '.join(missing_indexes))
        if missing_jsonb:
            problems.append(
                'JSONB faltantes: ' + ', '.join(f'{t}.{c}' for t, c in missing_jsonb)
            )
        if not registered:
            problems.append('django_migrations no tiene 0085_n8n_sales_intelligence')

        if problems:
            for line in problems:
                self.stderr.write(self.style.ERROR(line))
            raise SystemExit(1)

        self.stdout.write(self.style.SUCCESS('Estructura n8n_ completa.'))
