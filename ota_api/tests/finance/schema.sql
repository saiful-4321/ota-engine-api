-- The finance tables as the back office migrations create them (structure only), for SQLite.
-- fin_* tables are complete; other tables have only the columns the finance code reads.
-- A migration that changes one of these tables must change it here too.

CREATE TABLE "fin_accounts" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "code" TEXT NOT NULL,
    "name" TEXT NOT NULL,
    "type" TEXT NOT NULL,
    "normal_side" TEXT NOT NULL,
    "subledger" TEXT,
    "currency_code" TEXT NOT NULL DEFAULT 'BDT',
    "is_active" INTEGER NOT NULL DEFAULT '1',
    "description" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("code")
);

CREATE TABLE "fin_wallets" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "payable_type" TEXT NOT NULL,
    "payable_id" INTEGER NOT NULL,
    "balance" NUMERIC NOT NULL DEFAULT '0.0000',
    "balance_on_hold" NUMERIC NOT NULL DEFAULT '0.0000',
    "credit_limit" NUMERIC NOT NULL DEFAULT '0.0000',
    "currency_code" TEXT NOT NULL DEFAULT 'BDT',
    "is_frozen" INTEGER NOT NULL DEFAULT '0',
    "created_at" TEXT,
    "updated_at" TEXT,
    "deleted_at" TEXT
);

CREATE TABLE "fin_journal_entries" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "entry_no" TEXT NOT NULL,
    "ledger" TEXT NOT NULL DEFAULT 'platform',
    "ledger_agency_id" INTEGER,
    "event_type" TEXT NOT NULL,
    "idempotency_key" TEXT NOT NULL,
    "accounting_date" TEXT NOT NULL,
    "booking_id" INTEGER,
    "ticket_id" INTEGER,
    "source_type" TEXT,
    "source_id" INTEGER,
    "reversal_of_id" INTEGER,
    "description" TEXT,
    "total" NUMERIC NOT NULL DEFAULT '0.0000',
    "actor_id" INTEGER,
    "acting_agency_id" INTEGER,
    "channel" TEXT,
    "request_id" TEXT,
    "policy_version" TEXT,
    "meta" TEXT,
    "hash" TEXT,
    "prev_hash" TEXT,
    "created_at" TEXT NOT NULL,
    UNIQUE ("entry_no"),
    UNIQUE ("idempotency_key"),
    UNIQUE ("uuid")
);

CREATE TABLE "fin_journal_lines" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "entry_id" INTEGER NOT NULL,
    "line_no" INTEGER NOT NULL,
    "account_id" INTEGER NOT NULL,
    "debit" NUMERIC NOT NULL DEFAULT '0.0000',
    "credit" NUMERIC NOT NULL DEFAULT '0.0000',
    "currency_code" TEXT NOT NULL DEFAULT 'BDT',
    "original_amount" NUMERIC,
    "original_currency" TEXT,
    "fx_rate" NUMERIC,
    "agency_id" INTEGER,
    "wallet_id" INTEGER,
    "supplier_id" INTEGER,
    "supplier_account_id" INTEGER,
    "bank_account_id" INTEGER,
    "booking_id" INTEGER,
    "ticket_id" INTEGER,
    "passenger_id" INTEGER,
    "component" TEXT,
    "tax_code" TEXT,
    "memo" TEXT,
    "created_at" TEXT NOT NULL,
    UNIQUE ("entry_id", "line_no")
);

CREATE TABLE "fin_documents" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "doc_type" TEXT NOT NULL,
    "doc_no" TEXT NOT NULL,
    "fiscal_year" INTEGER NOT NULL,
    "entry_id" INTEGER,
    "agency_id" INTEGER,
    "booking_id" INTEGER,
    "ticket_id" INTEGER,
    "currency_code" TEXT NOT NULL DEFAULT 'BDT',
    "total" NUMERIC NOT NULL DEFAULT '0.0000',
    "status" TEXT NOT NULL DEFAULT 'issued',
    "lines" TEXT,
    "issued_at" TEXT NOT NULL,
    UNIQUE ("doc_no"),
    UNIQUE ("uuid")
);

CREATE TABLE "fin_document_sequences" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "doc_type" TEXT NOT NULL,
    "fiscal_year" INTEGER NOT NULL,
    "next_no" INTEGER NOT NULL DEFAULT '1',
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("doc_type", "fiscal_year")
);

CREATE TABLE "fin_periods" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "period" TEXT NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'open',
    "totals" TEXT,
    "closed_by" INTEGER,
    "closed_at" TEXT,
    "reopened_by" INTEGER,
    "reopened_at" TEXT,
    "reopen_reason" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("period")
);

CREATE TABLE "fin_transactions" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "wallet_id" INTEGER NOT NULL,
    "type" TEXT NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'approved',
    "amount" NUMERIC NOT NULL,
    "balance_after" NUMERIC NOT NULL,
    "maker_id" INTEGER,
    "checker_id" INTEGER,
    "checked_at" TEXT,
    "reference_type" TEXT,
    "reference_id" TEXT,
    "description" TEXT,
    "rejection_reason" TEXT,
    "meta" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT,
    "deleted_at" TEXT,
    UNIQUE ("uuid")
);

CREATE TABLE "fin_ledger_entries" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "wallet_id" INTEGER NOT NULL,
    "debit" NUMERIC NOT NULL DEFAULT '0.0000',
    "credit" NUMERIC NOT NULL DEFAULT '0.0000',
    "balance_after" NUMERIC NOT NULL,
    "type" TEXT NOT NULL,
    "reference_type" TEXT,
    "reference_id" INTEGER,
    "description" TEXT,
    "meta" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("uuid")
);

CREATE TABLE "fin_wallet_holds" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "wallet_id" INTEGER NOT NULL,
    "amount" NUMERIC NOT NULL,
    "reference_type" TEXT,
    "reference_id" TEXT,
    "reason" TEXT,
    "expires_at" TEXT,
    "cleared_at" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT
);

CREATE TABLE "fin_booking_wallet_entries" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "booking_id" INTEGER,
    "reservation_key" TEXT,
    "agency_id" INTEGER NOT NULL,
    "wallet_id" INTEGER NOT NULL,
    "tier" TEXT NOT NULL,
    "action" TEXT NOT NULL,
    "amount" NUMERIC NOT NULL,
    "wallet_currency" TEXT NOT NULL,
    "fare_amount" NUMERIC,
    "fare_currency" TEXT,
    "exchange_rate" NUMERIC NOT NULL DEFAULT '1.00000000',
    "wallet_hold_id" INTEGER,
    "transaction_id" INTEGER,
    "ticket_id" INTEGER,
    "journal_entry_id" INTEGER,
    "event" TEXT NOT NULL,
    "note" TEXT,
    "created_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT
);

CREATE TABLE "fin_supplier_accounts" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "supplier_id" INTEGER NOT NULL,
    "name" TEXT NOT NULL,
    "pcc" TEXT,
    "settlement_type" TEXT NOT NULL,
    "currency_code" TEXT NOT NULL DEFAULT 'BDT',
    "balance" NUMERIC NOT NULL DEFAULT '0.0000',
    "credit_limit" NUMERIC NOT NULL DEFAULT '0.0000',
    "low_balance_threshold" NUMERIC NOT NULL DEFAULT '0.0000',
    "billing_cycle" TEXT,
    "is_default" INTEGER NOT NULL DEFAULT '0',
    "is_active" INTEGER NOT NULL DEFAULT '1',
    "notes" TEXT,
    "created_by" INTEGER,
    "updated_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    "deleted_at" TEXT,
    UNIQUE ("supplier_id", "pcc"),
    UNIQUE ("uuid")
);

CREATE TABLE "fin_fee_schedules" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "name" TEXT NOT NULL,
    "event" TEXT NOT NULL,
    "agency_id" INTEGER,
    "route_type" TEXT,
    "fee_type" TEXT NOT NULL DEFAULT 'flat',
    "value" NUMERIC NOT NULL DEFAULT '0.0000',
    "basis" TEXT NOT NULL DEFAULT 'per_ticket',
    "min_amount" NUMERIC NOT NULL DEFAULT '0.0000',
    "max_amount" NUMERIC,
    "valid_from" TEXT,
    "valid_to" TEXT,
    "version" INTEGER NOT NULL DEFAULT '1',
    "is_active" INTEGER NOT NULL DEFAULT '1',
    "created_by" INTEGER,
    "updated_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    "deleted_at" TEXT,
    UNIQUE ("uuid")
);

CREATE TABLE "fin_offline_entries" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "kind" TEXT NOT NULL,
    "agency_id" INTEGER,
    "supplier_id" INTEGER,
    "booking_id" INTEGER,
    "pnr" TEXT,
    "reference" TEXT,
    "data" TEXT NOT NULL,
    "note" TEXT,
    "result" TEXT,
    "posted_at" TEXT,
    "created_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("uuid")
);

CREATE TABLE "fin_manual_journals" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "description" TEXT NOT NULL,
    "reference" TEXT,
    "lines" TEXT NOT NULL,
    "reverses_id" INTEGER,
    "journal_entry_id" INTEGER,
    "created_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("uuid")
);

CREATE TABLE "fin_memos" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "memo_type" TEXT NOT NULL,
    "memo_no" TEXT NOT NULL,
    "supplier_account_id" INTEGER NOT NULL,
    "booking_id" INTEGER,
    "ticket_number" TEXT,
    "agency_id" INTEGER,
    "amount" NUMERIC NOT NULL,
    "reason" TEXT NOT NULL,
    "dispute_deadline" TEXT,
    "status" TEXT NOT NULL DEFAULT 'recorded',
    "journal_entry_id" INTEGER,
    "settlement_entry_id" INTEGER,
    "created_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("supplier_account_id", "memo_no"),
    UNIQUE ("uuid")
);

CREATE TABLE "fin_pay_later" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "booking_id" INTEGER NOT NULL,
    "agency_id" INTEGER NOT NULL,
    "mode" TEXT NOT NULL,
    "price" NUMERIC NOT NULL,
    "upfront" NUMERIC NOT NULL DEFAULT '0.0000',
    "outstanding" NUMERIC NOT NULL DEFAULT '0.0000',
    "deadline_at" TEXT,
    "departure_at" TEXT,
    "status" TEXT NOT NULL DEFAULT 'open',
    "extensions" INTEGER NOT NULL DEFAULT '0',
    "last_error" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("booking_id")
);

CREATE TABLE "fin_posting_queue" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "event_type" TEXT NOT NULL,
    "idempotency_key" TEXT NOT NULL,
    "payload" TEXT NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'pending',
    "attempts" INTEGER NOT NULL DEFAULT '0',
    "last_error" TEXT,
    "next_attempt_at" TEXT,
    "booking_id" INTEGER,
    "posted_entry_id" INTEGER,
    "resolved_by" INTEGER,
    "resolution_note" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("idempotency_key"),
    UNIQUE ("uuid")
);

CREATE TABLE "fin_limit_requests" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "number" TEXT NOT NULL,
    "agency_id" INTEGER NOT NULL,
    "wallet_id" INTEGER NOT NULL,
    "type" TEXT NOT NULL,
    "requested_amount" NUMERIC NOT NULL,
    "approved_amount" NUMERIC,
    "fee_amount" NUMERIC NOT NULL DEFAULT '0.0000',
    "outstanding" NUMERIC NOT NULL DEFAULT '0.0000',
    "tenure_days" INTEGER,
    "due_date" TEXT,
    "method" TEXT,
    "bank_account" TEXT,
    "reference" TEXT,
    "deposit_date" TEXT,
    "depositor" TEXT,
    "evidence_path" TEXT,
    "evidence_hash" TEXT,
    "purpose" TEXT,
    "status" TEXT NOT NULL DEFAULT 'submitted',
    "approval_request_id" INTEGER,
    "journal_entry_id" INTEGER,
    "requested_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("number"),
    UNIQUE ("uuid")
);

CREATE TABLE "fin_limit_request_events" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "limit_request_id" INTEGER NOT NULL,
    "from_status" TEXT,
    "to_status" TEXT NOT NULL,
    "amount" NUMERIC,
    "actor_id" INTEGER,
    "remark" TEXT,
    "created_at" TEXT NOT NULL
);

CREATE TABLE "fin_credit_tiers" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "agency_tier_id" INTEGER,
    "name" TEXT NOT NULL,
    "loan_enabled" INTEGER NOT NULL DEFAULT '0',
    "max_loan_amount" NUMERIC NOT NULL DEFAULT '0.0000',
    "max_loan_outstanding" NUMERIC NOT NULL DEFAULT '0.0000',
    "loan_tenures" TEXT,
    "loan_fee_percent" NUMERIC NOT NULL DEFAULT '0.0000',
    "loan_requires_kyc" INTEGER NOT NULL DEFAULT '1',
    "loan_min_account_days" INTEGER NOT NULL DEFAULT '90',
    "clearing_percent_transfer" NUMERIC NOT NULL DEFAULT '100.0000',
    "clearing_percent_cheque" NUMERIC NOT NULL DEFAULT '80.0000',
    "clearing_percent_cash" NUMERIC NOT NULL DEFAULT '100.0000',
    "bounce_fee" NUMERIC NOT NULL DEFAULT '0.0000',
    "bounce_block_days" INTEGER NOT NULL DEFAULT '90',
    "pay_later_enabled" INTEGER NOT NULL DEFAULT '0',
    "pay_later_void_mode" INTEGER NOT NULL DEFAULT '1',
    "pay_later_refund_mode" INTEGER NOT NULL DEFAULT '0',
    "pay_later_limit" NUMERIC NOT NULL DEFAULT '0.0000',
    "pay_later_min_days_before_departure" INTEGER NOT NULL DEFAULT '3',
    "pay_later_void_buffer_hours" INTEGER NOT NULL DEFAULT '3',
    "pay_later_refund_deadline_days" INTEGER NOT NULL DEFAULT '7',
    "pay_later_min_upfront_percent" NUMERIC NOT NULL DEFAULT '0.0000',
    "pay_later_refund_upfront_percent" NUMERIC NOT NULL DEFAULT '25.0000',
    "pay_later_upfront_buffer_percent" NUMERIC NOT NULL DEFAULT '10.0000',
    "pay_later_max_defaults" INTEGER NOT NULL DEFAULT '3',
    "exposure_cap" NUMERIC NOT NULL DEFAULT '0.0000',
    "updated_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("agency_tier_id")
);

CREATE TABLE "fin_reissue_residuals" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "booking_id" INTEGER NOT NULL,
    "agency_id" INTEGER,
    "supplier_account_id" INTEGER,
    "old_ticket_number" TEXT NOT NULL,
    "new_ticket_number" TEXT,
    "quote_id" TEXT NOT NULL,
    "amount" NUMERIC NOT NULL,
    "currency_code" TEXT NOT NULL DEFAULT 'BDT',
    "exchange_rate" NUMERIC NOT NULL DEFAULT '1.000000000000',
    "amount_base" NUMERIC NOT NULL,
    "refundable" INTEGER NOT NULL DEFAULT '1',
    "status" TEXT NOT NULL DEFAULT 'held',
    "agent_amount" NUMERIC,
    "company_amount" NUMERIC,
    "journal_entry_id" INTEGER,
    "settlement_journal_entry_id" INTEGER,
    "approval_request_id" INTEGER,
    "decided_by" INTEGER,
    "decided_at" TEXT,
    "reason" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("quote_id", "old_ticket_number")
);

CREATE TABLE "fin_settings" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "key" TEXT NOT NULL,
    "value" TEXT,
    "updated_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    UNIQUE ("key")
);

CREATE TABLE "sub_agency_pricing_rules" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "parent_agency_id" INTEGER,
    "sub_agency_id" INTEGER,
    "adjustment" TEXT,
    "amount_type" TEXT,
    "value" NUMERIC DEFAULT '0.0000',
    "flat_basis" TEXT DEFAULT 'per_passenger',
    "is_active" INTEGER DEFAULT '1'
);

CREATE TABLE "agency_selling_prices" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "agency_id" INTEGER UNIQUE,
    "domestic_type" TEXT,
    "domestic_value" NUMERIC DEFAULT '0.00',
    "international_type" TEXT,
    "international_value" NUMERIC DEFAULT '0.00',
    "charge_infants" INTEGER DEFAULT '0',
    "updated_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT
);

CREATE TABLE "agencies" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "name" TEXT,
    "agency_tier_id" INTEGER,
    "parent_agency_id" INTEGER,
    "is_house" INTEGER DEFAULT '0',
    "status" TEXT DEFAULT 'Active',
    "deleted_at" TEXT
);

CREATE TABLE "agency_tiers" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "name" TEXT
);

CREATE TABLE "currencies" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "code" TEXT,
    "exchange_rate" NUMERIC DEFAULT '1.000000',
    "status" TEXT DEFAULT 'Active'
);

CREATE TABLE "suppliers" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "name" TEXT,
    "code" TEXT,
    "deleted_at" TEXT
);

CREATE TABLE "approval_requests" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "action" TEXT,
    "status" TEXT DEFAULT 'pending',
    "approved_model_type" TEXT,
    "approved_model_id" INTEGER
);

CREATE TABLE "roles" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "name" TEXT
);

CREATE TABLE "model_has_roles" (
    "role_id" INTEGER,
    "model_type" TEXT,
    "model_id" INTEGER
);

CREATE TABLE "at_bookings" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT,
    "code" TEXT,
    "booking_reference" TEXT,
    "pnr" TEXT,
    "airline_code" TEXT,
    "status" TEXT,
    "booking_status" TEXT,
    "currency" TEXT,
    "total_amount" NUMERIC DEFAULT '0.00',
    "booking_date" TEXT,
    "issued_at" TEXT,
    "created_by" INTEGER,
    "created_at" TEXT,
    "updated_at" TEXT,
    "supplier_id" INTEGER,
    "is_domestic" INTEGER DEFAULT '0',
    "booking_expiry" TEXT,
    "pnr_code" TEXT,
    "gds_source" TEXT,
    "pcc" TEXT,
    "ticketing_time_limit" TEXT,
    "agency_id" INTEGER,
    "customer_price" NUMERIC
);

CREATE TABLE "at_booking_passengers" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT,
    "booking_id" INTEGER,
    "passenger_type" TEXT,
    "first_name" TEXT,
    "last_name" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT
);

CREATE TABLE "at_booking_segments" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "booking_id" INTEGER,
    "departure_datetime" TEXT,
    "airline_code" TEXT,
    "flight_number" TEXT,
    "origin" TEXT,
    "destination" TEXT,
    "segment_status" TEXT
);

CREATE TABLE "airports" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "iata_code" TEXT,
    "country_id" INTEGER
);

CREATE TABLE "countries" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "iso2" TEXT
);

CREATE TABLE "at_flight_tickets" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "booking_id" INTEGER,
    "passenger_id" INTEGER,
    "ticket_number" TEXT,
    "status" TEXT,
    "total_amount" NUMERIC DEFAULT '0.0000',
    "voided_at" TEXT,
    "original_ticket_id" INTEGER,
    "uuid" TEXT,
    "pnr" TEXT,
    "validating_carrier" TEXT,
    "ticket_status" TEXT DEFAULT 'issued',
    "base_fare" NUMERIC DEFAULT '0.0000',
    "tax_amount" NUMERIC DEFAULT '0.0000',
    "issue_date" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT
);

CREATE TABLE "at_flight_reissues" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "new_ticket_id" INTEGER,
    "service_fee" NUMERIC DEFAULT '0.0000'
);

CREATE TABLE "at_pricing_snapshots" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT,
    "created_at" TEXT,
    "booking_id" INTEGER,
    "snapshot_type" TEXT,
    "metadata" TEXT
);

CREATE TABLE "activity_log" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "log_name" TEXT,
    "description" TEXT NOT NULL,
    "subject_type" TEXT,
    "event" TEXT,
    "subject_id" INTEGER,
    "causer_type" TEXT,
    "causer_id" INTEGER,
    "properties" TEXT,
    "batch_uuid" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT
);

CREATE TABLE "fin_bank_accounts" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "name" TEXT NOT NULL,
    "type" TEXT NOT NULL,
    "bank_name" TEXT,
    "account_name" TEXT,
    "account_number" TEXT,
    "routing_number" TEXT,
    "notes" TEXT,
    "is_active" INTEGER NOT NULL DEFAULT '1',
    "show_to_agencies" INTEGER NOT NULL DEFAULT '0'
);

CREATE TABLE "company_settings" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "phone" TEXT,
    "support_phone" TEXT,
    "support_whatsapp" TEXT,
    "support_email" TEXT,
    "support_hours" TEXT
);

CREATE TABLE "at_flight_pending_outcomes" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT,
    "uuid" TEXT NOT NULL,
    "operation" TEXT NOT NULL,
    "pnr" TEXT NOT NULL,
    "booking_id" INTEGER,
    "agency_id" INTEGER,
    "supplier_code" TEXT,
    "supplier_id" INTEGER,
    "quote_id" TEXT,
    "payload" TEXT NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'unknown',
    "attempts" INTEGER NOT NULL DEFAULT '0',
    "last_error" TEXT,
    "resolution" TEXT,
    "resolved_at" TEXT,
    "created_at" TEXT,
    "updated_at" TEXT
);

CREATE TABLE "at_refunds" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT, "uuid" TEXT, "booking_id" INTEGER, "type" TEXT, "refund_type" TEXT,
    "status" TEXT, "supplier_reference" TEXT, "reason" TEXT, "remarks" TEXT, "actioned_by" INTEGER,
    "processed_at" TEXT, "created_at" TEXT, "updated_at" TEXT
);

CREATE TABLE "at_refund_items" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT, "refund_id" INTEGER, "ticket_id" INTEGER, "refund_amount" NUMERIC,
    "penalty_amount" NUMERIC, "tax_refund_amount" NUMERIC, "created_at" TEXT
);

CREATE TABLE "at_booking_status_history" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT, "booking_id" INTEGER, "old_status" TEXT, "new_status" TEXT,
    "remarks" TEXT, "created_at" TEXT
);

CREATE TABLE "at_audit_events" (
    "id" INTEGER PRIMARY KEY AUTOINCREMENT, "booking_id" INTEGER, "event_type" TEXT, "old_value" TEXT,
    "new_value" TEXT, "details" TEXT, "actor_type" TEXT, "actor_id" TEXT, "created_at" TEXT
);
