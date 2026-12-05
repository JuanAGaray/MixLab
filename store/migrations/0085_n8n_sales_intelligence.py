"""Tablas public.n8n_* para inteligencia comercial.

Solo crea objetos con prefijo n8n_. No toca tablas de MixLab.
No activa RLS: una política mal puesta bloquearía a n8n y al backend.
Si más adelante se quiere RLS, hay que definirla aparte y darle acceso
explícito al rol que usa n8n.

El downgrade borra únicamente estas 16 tablas, en orden inverso.
"""

from django.db import migrations


FORWARD = [
    """
    CREATE TABLE public.n8n_customers (
        id BIGSERIAL PRIMARY KEY,
        phone VARCHAR(50) NOT NULL,
        name VARCHAR(255) NULL,
        is_customer BOOLEAN NOT NULL DEFAULT FALSE,
        is_supplier BOOLEAN NOT NULL DEFAULT FALSE,
        is_team_member BOOLEAN NOT NULL DEFAULT FALSE,
        customer_type VARCHAR(30) NULL,
        contact_category VARCHAR(50) NULL,
        first_seen_at TIMESTAMPTZ NULL,
        last_seen_at TIMESTAMPTZ NULL,
        total_conversations INTEGER NOT NULL DEFAULT 0,
        total_opportunities INTEGER NOT NULL DEFAULT 0,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_customers_phone_key UNIQUE (phone)
    )
    """,
    """
    CREATE TABLE public.n8n_conversations (
        id BIGSERIAL PRIMARY KEY,
        external_id VARCHAR(255) NOT NULL,
        customer_id BIGINT NULL,
        channel VARCHAR(50) NOT NULL DEFAULT 'whatsapp',
        started_at TIMESTAMPTZ NULL,
        last_message_at TIMESTAMPTZ NULL,
        ended_at TIMESTAMPTZ NULL,
        status VARCHAR(50) NULL,
        assigned_agent VARCHAR(255) NULL,
        source VARCHAR(255) NULL,
        campaign VARCHAR(255) NULL,
        is_first_conversation BOOLEAN NOT NULL DEFAULT FALSE,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_conversations_external_id_key UNIQUE (external_id),
        CONSTRAINT n8n_conversations_customer_id_fkey
            FOREIGN KEY (customer_id) REFERENCES public.n8n_customers (id)
    )
    """,
    """
    CREATE TABLE public.n8n_messages (
        id BIGSERIAL PRIMARY KEY,
        external_id VARCHAR(255) NULL,
        conversation_id BIGINT NULL,
        customer_id BIGINT NULL,
        sender_type VARCHAR(30) NULL,
        sender_name VARCHAR(255) NULL,
        content TEXT NULL,
        message_type VARCHAR(50) NOT NULL DEFAULT 'text',
        is_incoming BOOLEAN NULL,
        is_automated BOOLEAN NOT NULL DEFAULT FALSE,
        timestamp TIMESTAMPTZ NULL,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_messages_external_id_key UNIQUE (external_id),
        CONSTRAINT n8n_messages_conversation_id_fkey
            FOREIGN KEY (conversation_id) REFERENCES public.n8n_conversations (id),
        CONSTRAINT n8n_messages_customer_id_fkey
            FOREIGN KEY (customer_id) REFERENCES public.n8n_customers (id)
    )
    """,
    """
    CREATE TABLE public.n8n_opportunities (
        id BIGSERIAL PRIMARY KEY,
        customer_id BIGINT NOT NULL,
        conversation_id BIGINT NULL,
        external_id VARCHAR(255) NULL,
        event_date DATE NULL,
        event_type VARCHAR(255) NULL,
        event_location TEXT NULL,
        city VARCHAR(255) NULL,
        guest_count INTEGER NULL,
        service_type VARCHAR(255) NULL,
        product_interest TEXT NULL,
        current_stage VARCHAR(100) NOT NULL DEFAULT 'new_lead',
        status VARCHAR(50) NOT NULL DEFAULT 'open',
        outcome VARCHAR(50) NULL,
        loss_reason TEXT NULL,
        estimated_amount NUMERIC(14,2) NULL,
        final_amount NUMERIC(14,2) NULL,
        currency VARCHAR(10) NOT NULL DEFAULT 'COP',
        discount_applied NUMERIC(14,2) NOT NULL DEFAULT 0,
        first_contact_at TIMESTAMPTZ NULL,
        qualified_at TIMESTAMPTZ NULL,
        availability_checked_at TIMESTAMPTZ NULL,
        quote_sent_at TIMESTAMPTZ NULL,
        won_at TIMESTAMPTZ NULL,
        lost_at TIMESTAMPTZ NULL,
        closed_at TIMESTAMPTZ NULL,
        next_action TEXT NULL,
        next_action_at TIMESTAMPTZ NULL,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_opportunities_external_id_key UNIQUE (external_id),
        CONSTRAINT n8n_opportunities_customer_id_fkey
            FOREIGN KEY (customer_id) REFERENCES public.n8n_customers (id),
        CONSTRAINT n8n_opportunities_conversation_id_fkey
            FOREIGN KEY (conversation_id) REFERENCES public.n8n_conversations (id)
    )
    """,
    """
    CREATE TABLE public.n8n_funnel_events (
        id BIGSERIAL PRIMARY KEY,
        opportunity_id BIGINT NOT NULL,
        conversation_id BIGINT NULL,
        previous_stage VARCHAR(100) NULL,
        new_stage VARCHAR(100) NOT NULL,
        change_source VARCHAR(50) NULL,
        reason TEXT NULL,
        confidence NUMERIC(5,4) NULL,
        evidence TEXT NULL,
        changed_by VARCHAR(255) NULL,
        changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_funnel_events_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id),
        CONSTRAINT n8n_funnel_events_conversation_id_fkey
            FOREIGN KEY (conversation_id) REFERENCES public.n8n_conversations (id)
    )
    """,
    """
    CREATE TABLE public.n8n_availability_checks (
        id BIGSERIAL PRIMARY KEY,
        opportunity_id BIGINT NOT NULL,
        requested_date DATE NULL,
        alternative_date DATE NULL,
        availability_status VARCHAR(50) NULL,
        machine_available BOOLEAN NULL,
        operator_available BOOLEAN NULL,
        logistics_available BOOLEAN NULL,
        alternative_offered BOOLEAN NOT NULL DEFAULT FALSE,
        alternative_accepted BOOLEAN NULL,
        reason TEXT NULL,
        checked_by VARCHAR(255) NULL,
        checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        CONSTRAINT n8n_availability_checks_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id)
    )
    """,
    """
    CREATE TABLE public.n8n_followups (
        id BIGSERIAL PRIMARY KEY,
        opportunity_id BIGINT NOT NULL,
        conversation_id BIGINT NULL,
        followup_type VARCHAR(100) NULL,
        followup_number INTEGER NULL,
        description TEXT NULL,
        trigger_reason TEXT NULL,
        priority VARCHAR(30) NOT NULL DEFAULT 'medium',
        status VARCHAR(30) NOT NULL DEFAULT 'pending',
        scheduled_at TIMESTAMPTZ NULL,
        sent_at TIMESTAMPTZ NULL,
        responded_at TIMESTAMPTZ NULL,
        completed_at TIMESTAMPTZ NULL,
        cancelled_at TIMESTAMPTZ NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        CONSTRAINT n8n_followups_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id),
        CONSTRAINT n8n_followups_conversation_id_fkey
            FOREIGN KEY (conversation_id) REFERENCES public.n8n_conversations (id)
    )
    """,
    """
    CREATE TABLE public.n8n_objections (
        id BIGSERIAL PRIMARY KEY,
        opportunity_id BIGINT NOT NULL,
        conversation_id BIGINT NULL,
        category VARCHAR(100) NULL,
        objection_text TEXT NULL,
        evidence TEXT NULL,
        recovery_possible BOOLEAN NULL,
        recovery_strategy TEXT NULL,
        resolved BOOLEAN NOT NULL DEFAULT FALSE,
        resolution TEXT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        resolved_at TIMESTAMPTZ NULL,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        CONSTRAINT n8n_objections_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id),
        CONSTRAINT n8n_objections_conversation_id_fkey
            FOREIGN KEY (conversation_id) REFERENCES public.n8n_conversations (id)
    )
    """,
    """
    CREATE TABLE public.n8n_discounts (
        id BIGSERIAL PRIMARY KEY,
        opportunity_id BIGINT NOT NULL,
        discount_type VARCHAR(50) NULL,
        discount_percentage NUMERIC(5,2) NULL,
        discount_amount NUMERIC(14,2) NULL,
        original_amount NUMERIC(14,2) NULL,
        final_amount NUMERIC(14,2) NULL,
        reason TEXT NULL,
        trigger_condition TEXT NULL,
        status VARCHAR(50) NULL,
        offered_at TIMESTAMPTZ NULL,
        accepted_at TIMESTAMPTZ NULL,
        rejected_at TIMESTAMPTZ NULL,
        approved_by VARCHAR(255) NULL,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_discounts_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id)
    )
    """,
    """
    CREATE TABLE public.n8n_quotes (
        id BIGSERIAL PRIMARY KEY,
        opportunity_id BIGINT NOT NULL,
        quote_number VARCHAR(100) NULL,
        version INTEGER NOT NULL DEFAULT 1,
        quote_type VARCHAR(50) NULL,
        original_amount NUMERIC(14,2) NULL,
        discount_amount NUMERIC(14,2) NOT NULL DEFAULT 0,
        total_amount NUMERIC(14,2) NULL,
        currency VARCHAR(10) NOT NULL DEFAULT 'COP',
        items JSONB NOT NULL DEFAULT '[]'::jsonb,
        terms TEXT NULL,
        status VARCHAR(50) NULL,
        sent_at TIMESTAMPTZ NULL,
        accepted_at TIMESTAMPTZ NULL,
        rejected_at TIMESTAMPTZ NULL,
        valid_until TIMESTAMPTZ NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        CONSTRAINT n8n_quotes_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id)
    )
    """,
    """
    CREATE TABLE public.n8n_payments (
        id BIGSERIAL PRIMARY KEY,
        opportunity_id BIGINT NOT NULL,
        quote_id BIGINT NULL,
        payment_type VARCHAR(50) NULL,
        amount NUMERIC(14,2) NOT NULL,
        currency VARCHAR(10) NOT NULL DEFAULT 'COP',
        payment_method VARCHAR(50) NULL,
        reference VARCHAR(255) NULL,
        status VARCHAR(50) NOT NULL DEFAULT 'pending',
        reported_at TIMESTAMPTZ NULL,
        verified_at TIMESTAMPTZ NULL,
        verified_by VARCHAR(255) NULL,
        due_date DATE NULL,
        notes TEXT NULL,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_payments_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id),
        CONSTRAINT n8n_payments_quote_id_fkey
            FOREIGN KEY (quote_id) REFERENCES public.n8n_quotes (id)
    )
    """,
    """
    CREATE TABLE public.n8n_services (
        id BIGSERIAL PRIMARY KEY,
        opportunity_id BIGINT NOT NULL,
        customer_id BIGINT NOT NULL,
        quote_id BIGINT NULL,
        event_date DATE NULL,
        event_type VARCHAR(255) NULL,
        address TEXT NULL,
        city VARCHAR(255) NULL,
        guest_count INTEGER NULL,
        package_name VARCHAR(255) NULL,
        service_details JSONB NOT NULL DEFAULT '{}'::jsonb,
        flavors JSONB NOT NULL DEFAULT '[]'::jsonb,
        machine_assigned VARCHAR(255) NULL,
        operator_assigned VARCHAR(255) NULL,
        start_time TIMESTAMPTZ NULL,
        end_time TIMESTAMPTZ NULL,
        service_status VARCHAR(50) NULL,
        confirmed_at TIMESTAMPTZ NULL,
        executed_at TIMESTAMPTZ NULL,
        completed_at TIMESTAMPTZ NULL,
        incident_notes TEXT NULL,
        customer_feedback TEXT NULL,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_services_opportunity_id_key UNIQUE (opportunity_id),
        CONSTRAINT n8n_services_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id),
        CONSTRAINT n8n_services_customer_id_fkey
            FOREIGN KEY (customer_id) REFERENCES public.n8n_customers (id),
        CONSTRAINT n8n_services_quote_id_fkey
            FOREIGN KEY (quote_id) REFERENCES public.n8n_quotes (id)
    )
    """,
    """
    CREATE TABLE public.n8n_service_changes (
        id BIGSERIAL PRIMARY KEY,
        service_id BIGINT NOT NULL,
        requested_by VARCHAR(255) NULL,
        change_type VARCHAR(100) NULL,
        description TEXT NULL,
        previous_value JSONB NULL,
        new_value JSONB NULL,
        impact_amount NUMERIC(14,2) NULL,
        status VARCHAR(50) NULL,
        requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        resolved_at TIMESTAMPTZ NULL,
        resolved_by VARCHAR(255) NULL,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        CONSTRAINT n8n_service_changes_service_id_fkey
            FOREIGN KEY (service_id) REFERENCES public.n8n_services (id)
    )
    """,
    """
    CREATE TABLE public.n8n_conversation_analysis (
        id BIGSERIAL PRIMARY KEY,
        conversation_id BIGINT NOT NULL,
        opportunity_id BIGINT NULL,
        analysis_version VARCHAR(50) NULL,
        customer_intent TEXT NULL,
        product_interest TEXT NULL,
        needs_identified BOOLEAN NULL,
        information_delivered BOOLEAN NULL,
        availability_confirmed BOOLEAN NULL,
        portfolio_sent BOOLEAN NULL,
        quote_delivered BOOLEAN NULL,
        negotiation_detected BOOLEAN NULL,
        sale_confirmed BOOLEAN NULL,
        lost BOOLEAN NULL,
        current_stage VARCHAR(100) NULL,
        objections JSONB NOT NULL DEFAULT '[]'::jsonb,
        missing_information JSONB NOT NULL DEFAULT '[]'::jsonb,
        customer_questions JSONB NOT NULL DEFAULT '[]'::jsonb,
        next_action TEXT NULL,
        summary TEXT NULL,
        evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
        confidence NUMERIC(5,4) NULL,
        raw_analysis JSONB NOT NULL DEFAULT '{}'::jsonb,
        analyzed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_conversation_analysis_conversation_id_fkey
            FOREIGN KEY (conversation_id) REFERENCES public.n8n_conversations (id),
        CONSTRAINT n8n_conversation_analysis_opportunity_id_fkey
            FOREIGN KEY (opportunity_id) REFERENCES public.n8n_opportunities (id)
    )
    """,
    """
    CREATE TABLE public.n8n_daily_metrics (
        id BIGSERIAL PRIMARY KEY,
        metric_date DATE NOT NULL,
        conversations_started INTEGER NOT NULL DEFAULT 0,
        opportunities_created INTEGER NOT NULL DEFAULT 0,
        new_customers INTEGER NOT NULL DEFAULT 0,
        returning_customers INTEGER NOT NULL DEFAULT 0,
        qualified_opportunities INTEGER NOT NULL DEFAULT 0,
        availability_checks INTEGER NOT NULL DEFAULT 0,
        unavailable_opportunities INTEGER NOT NULL DEFAULT 0,
        portfolios_sent INTEGER NOT NULL DEFAULT 0,
        followups_sent INTEGER NOT NULL DEFAULT 0,
        followup_recoveries INTEGER NOT NULL DEFAULT 0,
        quotes_sent INTEGER NOT NULL DEFAULT 0,
        negotiations INTEGER NOT NULL DEFAULT 0,
        discounts_offered INTEGER NOT NULL DEFAULT 0,
        discounts_accepted INTEGER NOT NULL DEFAULT 0,
        deposits_verified INTEGER NOT NULL DEFAULT 0,
        sales INTEGER NOT NULL DEFAULT 0,
        lost INTEGER NOT NULL DEFAULT 0,
        completed_services INTEGER NOT NULL DEFAULT 0,
        revenue NUMERIC(14,2) NOT NULL DEFAULT 0,
        average_first_response_seconds NUMERIC(12,2) NULL,
        average_quote_amount NUMERIC(14,2) NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT n8n_daily_metrics_metric_date_key UNIQUE (metric_date)
    )
    """,
    """
    CREATE TABLE public.n8n_strategy_reports (
        id BIGSERIAL PRIMARY KEY,
        report_type VARCHAR(50) NULL,
        period_start DATE NULL,
        period_end DATE NULL,
        summary TEXT NULL,
        diagnosis JSONB NOT NULL DEFAULT '{}'::jsonb,
        recommendations JSONB NOT NULL DEFAULT '[]'::jsonb,
        metrics_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX idx_n8n_customers_last_seen_at ON public.n8n_customers (last_seen_at)",
    "CREATE INDEX idx_n8n_customers_is_customer ON public.n8n_customers (is_customer)",
    "CREATE INDEX idx_n8n_customers_is_supplier ON public.n8n_customers (is_supplier)",
    "CREATE INDEX idx_n8n_customers_is_team_member ON public.n8n_customers (is_team_member)",
    "CREATE INDEX idx_n8n_conversations_customer_id ON public.n8n_conversations (customer_id)",
    "CREATE INDEX idx_n8n_conversations_started_at ON public.n8n_conversations (started_at)",
    "CREATE INDEX idx_n8n_conversations_status ON public.n8n_conversations (status)",
    "CREATE INDEX idx_n8n_conversations_assigned_agent ON public.n8n_conversations (assigned_agent)",
    "CREATE INDEX idx_n8n_messages_conversation_id ON public.n8n_messages (conversation_id)",
    "CREATE INDEX idx_n8n_messages_customer_id ON public.n8n_messages (customer_id)",
    "CREATE INDEX idx_n8n_messages_timestamp ON public.n8n_messages (timestamp)",
    "CREATE INDEX idx_n8n_opportunities_customer_id ON public.n8n_opportunities (customer_id)",
    "CREATE INDEX idx_n8n_opportunities_conversation_id ON public.n8n_opportunities (conversation_id)",
    "CREATE INDEX idx_n8n_opportunities_event_date ON public.n8n_opportunities (event_date)",
    "CREATE INDEX idx_n8n_opportunities_current_stage ON public.n8n_opportunities (current_stage)",
    "CREATE INDEX idx_n8n_opportunities_status ON public.n8n_opportunities (status)",
    "CREATE INDEX idx_n8n_opportunities_created_at ON public.n8n_opportunities (created_at)",
    "CREATE INDEX idx_n8n_opportunities_city ON public.n8n_opportunities (city)",
    "CREATE INDEX idx_n8n_funnel_events_opportunity_id ON public.n8n_funnel_events (opportunity_id)",
    "CREATE INDEX idx_n8n_funnel_events_changed_at ON public.n8n_funnel_events (changed_at)",
    "CREATE INDEX idx_n8n_funnel_events_new_stage ON public.n8n_funnel_events (new_stage)",
    "CREATE INDEX idx_n8n_availability_checks_opportunity_id ON public.n8n_availability_checks (opportunity_id)",
    "CREATE INDEX idx_n8n_availability_checks_requested_date ON public.n8n_availability_checks (requested_date)",
    "CREATE INDEX idx_n8n_availability_checks_checked_at ON public.n8n_availability_checks (checked_at)",
    "CREATE INDEX idx_n8n_followups_opportunity_id ON public.n8n_followups (opportunity_id)",
    "CREATE INDEX idx_n8n_followups_status ON public.n8n_followups (status)",
    "CREATE INDEX idx_n8n_followups_scheduled_at ON public.n8n_followups (scheduled_at)",
    "CREATE INDEX idx_n8n_followups_followup_type ON public.n8n_followups (followup_type)",
    "CREATE INDEX idx_n8n_objections_opportunity_id ON public.n8n_objections (opportunity_id)",
    "CREATE INDEX idx_n8n_objections_category ON public.n8n_objections (category)",
    "CREATE INDEX idx_n8n_objections_created_at ON public.n8n_objections (created_at)",
    "CREATE INDEX idx_n8n_discounts_opportunity_id ON public.n8n_discounts (opportunity_id)",
    "CREATE INDEX idx_n8n_discounts_status ON public.n8n_discounts (status)",
    "CREATE INDEX idx_n8n_discounts_offered_at ON public.n8n_discounts (offered_at)",
    "CREATE INDEX idx_n8n_quotes_opportunity_id ON public.n8n_quotes (opportunity_id)",
    "CREATE INDEX idx_n8n_quotes_status ON public.n8n_quotes (status)",
    "CREATE INDEX idx_n8n_quotes_sent_at ON public.n8n_quotes (sent_at)",
    "CREATE INDEX idx_n8n_payments_opportunity_id ON public.n8n_payments (opportunity_id)",
    "CREATE INDEX idx_n8n_payments_quote_id ON public.n8n_payments (quote_id)",
    "CREATE INDEX idx_n8n_payments_status ON public.n8n_payments (status)",
    "CREATE INDEX idx_n8n_payments_verified_at ON public.n8n_payments (verified_at)",
    "CREATE INDEX idx_n8n_services_event_date ON public.n8n_services (event_date)",
    "CREATE INDEX idx_n8n_services_service_status ON public.n8n_services (service_status)",
    "CREATE INDEX idx_n8n_services_city ON public.n8n_services (city)",
    "CREATE INDEX idx_n8n_service_changes_service_id ON public.n8n_service_changes (service_id)",
    "CREATE INDEX idx_n8n_service_changes_requested_at ON public.n8n_service_changes (requested_at)",
    "CREATE INDEX idx_n8n_service_changes_status ON public.n8n_service_changes (status)",
    "CREATE INDEX idx_n8n_conversation_analysis_conversation_id ON public.n8n_conversation_analysis (conversation_id)",
    "CREATE INDEX idx_n8n_conversation_analysis_opportunity_id ON public.n8n_conversation_analysis (opportunity_id)",
    "CREATE INDEX idx_n8n_conversation_analysis_analyzed_at ON public.n8n_conversation_analysis (analyzed_at)",
    "CREATE INDEX idx_n8n_strategy_reports_period_start ON public.n8n_strategy_reports (period_start)",
    "CREATE INDEX idx_n8n_strategy_reports_period_end ON public.n8n_strategy_reports (period_end)",
    "CREATE INDEX idx_n8n_strategy_reports_report_type ON public.n8n_strategy_reports (report_type)",
]

REVERSE = [
    "DROP TABLE IF EXISTS public.n8n_strategy_reports",
    "DROP TABLE IF EXISTS public.n8n_daily_metrics",
    "DROP TABLE IF EXISTS public.n8n_conversation_analysis",
    "DROP TABLE IF EXISTS public.n8n_service_changes",
    "DROP TABLE IF EXISTS public.n8n_services",
    "DROP TABLE IF EXISTS public.n8n_payments",
    "DROP TABLE IF EXISTS public.n8n_quotes",
    "DROP TABLE IF EXISTS public.n8n_discounts",
    "DROP TABLE IF EXISTS public.n8n_objections",
    "DROP TABLE IF EXISTS public.n8n_followups",
    "DROP TABLE IF EXISTS public.n8n_availability_checks",
    "DROP TABLE IF EXISTS public.n8n_funnel_events",
    "DROP TABLE IF EXISTS public.n8n_opportunities",
    "DROP TABLE IF EXISTS public.n8n_messages",
    "DROP TABLE IF EXISTS public.n8n_conversations",
    "DROP TABLE IF EXISTS public.n8n_customers",
]


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0084_wa_n8n_api_key'),
    ]

    operations = [
        migrations.RunSQL(sql=FORWARD, reverse_sql=REVERSE),
    ]
