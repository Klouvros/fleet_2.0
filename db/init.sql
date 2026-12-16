-- Fleet 2.0 Phase 0 PostgreSQL Initialization Script
-- Local development credentials below match .env and .env.example verbatim.
-- In production, roles and credentials must be provisioned securely outside this script.
-- pos_mirror tables align with SQL Server POS views (V_MEDALLIONS, V_DRIVER_EXPORT, V_DRIVER_PRESET),
-- intentionally excluding SSN, debit card numbers, provider credentials, and GPS columns.

-- 1. Create least-privilege database roles (no superuser, no CREATEDB, no CREATEROLE)
CREATE ROLE sync_writer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    PASSWORD 'fleet_local_syncwriter_pass';

CREATE ROLE web_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    PASSWORD 'fleet_local_webapp_pass';

-- 2. Configure default search paths per role
ALTER ROLE web_app SET search_path TO ops, pos_mirror;
ALTER ROLE sync_writer SET search_path TO pos_mirror;

-- ============================================================================
-- Initialize primary development database: fleet_2_0
-- ============================================================================
GRANT CONNECT ON DATABASE fleet_2_0 TO web_app, sync_writer;

REVOKE ALL ON SCHEMA public FROM PUBLIC;

CREATE SCHEMA pos_mirror AUTHORIZATION sync_writer;
CREATE SCHEMA ops AUTHORIZATION web_app;

-- Enforce strict two-schema isolation
REVOKE ALL ON SCHEMA ops FROM PUBLIC, sync_writer;
REVOKE ALL ON SCHEMA pos_mirror FROM PUBLIC, web_app;

GRANT USAGE ON SCHEMA pos_mirror TO web_app;

ALTER DEFAULT PRIVILEGES FOR ROLE sync_writer IN SCHEMA pos_mirror
    GRANT SELECT ON TABLES TO web_app;

-- Create pos_mirror tables owned by sync_writer
SET ROLE sync_writer;

CREATE TABLE pos_mirror.pos_owners (
    owner_id INTEGER PRIMARY KEY,
    owner_name VARCHAR(50) NOT NULL,
    officer_name VARCHAR(30),
    status_id INTEGER,
    status VARCHAR(15) NOT NULL,
    tco INTEGER DEFAULT 0,
    corp_email VARCHAR(150),
    cell_phone VARCHAR(15),
    phone VARCHAR(15),
    address VARCHAR(50),
    city VARCHAR(25),
    state VARCHAR(2),
    zip VARCHAR(5),
    a_num VARCHAR(8),
    sms_enabled BOOLEAN DEFAULT FALSE,
    date_hire TIMESTAMP,
    pos_exp_date TIMESTAMP,
    pos_note TEXT,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE pos_mirror.pos_medallions (
    taxi_id INTEGER PRIMARY KEY,
    medallion_no VARCHAR(20) NOT NULL,
    plate VARCHAR(20),
    vin VARCHAR(50),
    make_year VARCHAR(4),
    maker VARCHAR(10),
    model VARCHAR(15),
    wav_accessible BOOLEAN DEFAULT FALSE,
    ezpass_num VARCHAR(20),
    status_id INTEGER NOT NULL,
    status VARCHAR(15) NOT NULL,
    owner_id INTEGER NOT NULL,
    owner_name VARCHAR(50) NOT NULL,
    company_name VARCHAR(30),
    owner_email VARCHAR(50),
    address VARCHAR(50),
    city VARCHAR(25),
    state VARCHAR(2),
    zip VARCHAR(5),
    mail_address VARCHAR(50),
    mail_city VARCHAR(20),
    mail_state VARCHAR(2),
    mail_zip VARCHAR(5),
    dr_manager_id INTEGER DEFAULT 0,
    dr_manager_lease NUMERIC(12, 2) DEFAULT 0,
    man_driver VARCHAR(61) DEFAULT '',
    current_driver_id INTEGER DEFAULT 0,
    date_checkout TIMESTAMP,
    tlc_inspection_due TIMESTAMP,
    milerun_due TIMESTAMP,
    state_insp_due TIMESTAMP,
    registr_exp TIMESTAMP,
    ins_company VARCHAR(50),
    ins_policy VARCHAR(30),
    ins_policy_to TIMESTAMP,
    wcomp_company VARCHAR(50),
    wcomp_policy VARCHAR(30),
    wcomp_policy_to TIMESTAMP,
    pos_note VARCHAR(2000),
    tlc_inspection TIMESTAMPTZ,
    mile_run DATE,
    state_inspection DATE,
    tlc_inspection_date DATE,
    mile_run_date DATE,
    state_inspection_date DATE,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pos_medallions_medallion_no
    ON pos_mirror.pos_medallions (medallion_no);

CREATE TABLE pos_mirror.pos_drivers (
    driver_id INTEGER PRIMARY KEY,
    first_name VARCHAR(20),
    last_name VARCHAR(25),
    middle_initial VARCHAR(1),
    nickname VARCHAR(20),
    cell_phone VARCHAR(15),
    home_phone VARCHAR(15),
    email VARCHAR(500),
    hack_license VARCHAR(12),
    tlc_exp TIMESTAMP,
    dmv_license VARCHAR(25),
    dmv_state VARCHAR(2),
    dmv_exp TIMESTAMP,
    date_hire TIMESTAMP,
    status_id INTEGER NOT NULL,
    balance NUMERIC(12, 2) DEFAULT 0,
    medallion_no VARCHAR(20),
    plate VARCHAR(20),
    lease_type_id INTEGER DEFAULT 0,
    lease_type_txt VARCHAR(50),
    driver_rate INTEGER DEFAULT 0,
    deposit VARCHAR(50),
    compliance NUMERIC(10, 2),
    pause INTEGER,
    alert BOOLEAN DEFAULT FALSE,
    alert_message TEXT,
    pos_note TEXT,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE pos_mirror.pos_driver_presets (
    driver_preset_id INTEGER PRIMARY KEY,
    driver_id INTEGER NOT NULL,
    expense_type_id INTEGER NOT NULL,
    expense_type VARCHAR(50) NOT NULL,
    amount NUMERIC(12, 2) DEFAULT 0,
    su_amount NUMERIC(12, 2),
    date_from TIMESTAMP,
    date_to TIMESTAMP,
    period INTEGER DEFAULT 0,
    day_of_period INTEGER DEFAULT 0,
    per_type VARCHAR(50) NOT NULL,
    total_amount NUMERIC(12, 2) DEFAULT 0,
    amount_left NUMERIC(12, 2) DEFAULT 0,
    pause BOOLEAN DEFAULT FALSE,
    deleted BOOLEAN DEFAULT FALSE,
    note VARCHAR(50),
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE pos_mirror.pos_savings_transactions (
    id BIGSERIAL PRIMARY KEY,
    driver_id INTEGER NOT NULL,
    transaction_date TIMESTAMP NOT NULL,
    amount NUMERIC(12, 2) NOT NULL,
    receipt_id VARCHAR(50),
    driver_name VARCHAR(100),
    hack_license VARCHAR(20),
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_hack_license
    ON pos_mirror.pos_savings_transactions (hack_license);
CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_driver_id
    ON pos_mirror.pos_savings_transactions (driver_id);
CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_transaction_date
    ON pos_mirror.pos_savings_transactions (transaction_date);

CREATE TABLE pos_mirror.pos_driver_balances (
    id BIGSERIAL PRIMARY KEY,
    balance_date DATE NOT NULL,
    medallion_no VARCHAR(20),
    driver_name VARCHAR(150),
    hack_license VARCHAR(40),
    balance NUMERIC(12, 2) NOT NULL,
    lease_type VARCHAR(30),
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pos_driver_balances_hack_license
    ON pos_mirror.pos_driver_balances (hack_license);
CREATE INDEX IF NOT EXISTS idx_pos_driver_balances_medallion_no
    ON pos_mirror.pos_driver_balances (medallion_no);

CREATE TABLE pos_mirror.pos_driver_live_metrics (
    hack_license VARCHAR(40) PRIMARY KEY,
    medallion_no VARCHAR(20),
    cc_unsettled_7d NUMERIC(12, 2) NOT NULL DEFAULT 0,
    installments_remaining NUMERIC(12, 2) NOT NULL DEFAULT 0,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE pos_mirror.pos_driver_lease_cards (
    id BIGSERIAL PRIMARY KEY,
    medallion_no VARCHAR(30) NOT NULL,
    hack_license VARCHAR(50) NOT NULL,
    driver_name VARCHAR(150),
    dr_lic VARCHAR(60),
    card_dated TIMESTAMP,
    status_id INTEGER,
    synced_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_pos_driver_lease_cards_med_hack UNIQUE (medallion_no, hack_license)
);

CREATE INDEX IF NOT EXISTS idx_pos_driver_lease_cards_medallion_no
    ON pos_mirror.pos_driver_lease_cards (medallion_no);
CREATE INDEX IF NOT EXISTS idx_pos_driver_lease_cards_hack_license
    ON pos_mirror.pos_driver_lease_cards (hack_license);

CREATE TABLE pos_mirror.pos_sync_heartbeat (
    id SERIAL PRIMARY KEY,
    job_name VARCHAR(100) NOT NULL UNIQUE,
    last_success_at TIMESTAMPTZ,
    rows_synced INTEGER NOT NULL DEFAULT 0,
    status VARCHAR(50) NOT NULL,
    error_message TEXT
);

RESET ROLE;

GRANT SELECT ON ALL TABLES IN SCHEMA pos_mirror TO web_app;

-- ============================================================================
-- Pre-create isolated test database: test_fleet_2_0 (identical security boundary)
-- Keeps web_app strictly without CREATEDB while enabling real Postgres pytest runs.
-- ============================================================================
CREATE DATABASE test_fleet_2_0;
GRANT CONNECT ON DATABASE test_fleet_2_0 TO web_app, sync_writer;

\connect test_fleet_2_0

REVOKE ALL ON SCHEMA public FROM PUBLIC;

CREATE SCHEMA pos_mirror AUTHORIZATION sync_writer;
CREATE SCHEMA ops AUTHORIZATION web_app;

REVOKE ALL ON SCHEMA ops FROM PUBLIC, sync_writer;
REVOKE ALL ON SCHEMA pos_mirror FROM PUBLIC, web_app;

GRANT USAGE ON SCHEMA pos_mirror TO web_app;

ALTER DEFAULT PRIVILEGES FOR ROLE sync_writer IN SCHEMA pos_mirror
    GRANT SELECT ON TABLES TO web_app;

SET ROLE sync_writer;

CREATE TABLE pos_mirror.pos_owners (
    owner_id INTEGER PRIMARY KEY,
    owner_name VARCHAR(50) NOT NULL,
    officer_name VARCHAR(30),
    status_id INTEGER,
    status VARCHAR(15) NOT NULL,
    tco INTEGER DEFAULT 0,
    corp_email VARCHAR(150),
    cell_phone VARCHAR(15),
    phone VARCHAR(15),
    address VARCHAR(50),
    city VARCHAR(25),
    state VARCHAR(2),
    zip VARCHAR(5),
    a_num VARCHAR(8),
    sms_enabled BOOLEAN DEFAULT FALSE,
    date_hire TIMESTAMP,
    pos_exp_date TIMESTAMP,
    pos_note TEXT,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE pos_mirror.pos_medallions (
    taxi_id INTEGER PRIMARY KEY,
    medallion_no VARCHAR(20) NOT NULL,
    plate VARCHAR(20),
    vin VARCHAR(50),
    make_year VARCHAR(4),
    maker VARCHAR(10),
    model VARCHAR(15),
    wav_accessible BOOLEAN DEFAULT FALSE,
    ezpass_num VARCHAR(20),
    status_id INTEGER NOT NULL,
    status VARCHAR(15) NOT NULL,
    owner_id INTEGER NOT NULL,
    owner_name VARCHAR(50) NOT NULL,
    company_name VARCHAR(30),
    owner_email VARCHAR(50),
    address VARCHAR(50),
    city VARCHAR(25),
    state VARCHAR(2),
    zip VARCHAR(5),
    mail_address VARCHAR(50),
    mail_city VARCHAR(20),
    mail_state VARCHAR(2),
    mail_zip VARCHAR(5),
    dr_manager_id INTEGER DEFAULT 0,
    dr_manager_lease NUMERIC(12, 2) DEFAULT 0,
    man_driver VARCHAR(61) DEFAULT '',
    current_driver_id INTEGER DEFAULT 0,
    date_checkout TIMESTAMP,
    tlc_inspection_due TIMESTAMP,
    milerun_due TIMESTAMP,
    state_insp_due TIMESTAMP,
    registr_exp TIMESTAMP,
    ins_company VARCHAR(50),
    ins_policy VARCHAR(30),
    ins_policy_to TIMESTAMP,
    wcomp_company VARCHAR(50),
    wcomp_policy VARCHAR(30),
    wcomp_policy_to TIMESTAMP,
    pos_note VARCHAR(2000),
    tlc_inspection TIMESTAMPTZ,
    mile_run DATE,
    state_inspection DATE,
    tlc_inspection_date DATE,
    mile_run_date DATE,
    state_inspection_date DATE,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pos_medallions_medallion_no
    ON pos_mirror.pos_medallions (medallion_no);

CREATE TABLE pos_mirror.pos_drivers (
    driver_id INTEGER PRIMARY KEY,
    first_name VARCHAR(20),
    last_name VARCHAR(25),
    middle_initial VARCHAR(1),
    nickname VARCHAR(20),
    cell_phone VARCHAR(15),
    home_phone VARCHAR(15),
    email VARCHAR(500),
    hack_license VARCHAR(12),
    tlc_exp TIMESTAMP,
    dmv_license VARCHAR(25),
    dmv_state VARCHAR(2),
    dmv_exp TIMESTAMP,
    date_hire TIMESTAMP,
    status_id INTEGER NOT NULL,
    balance NUMERIC(12, 2) DEFAULT 0,
    medallion_no VARCHAR(20),
    plate VARCHAR(20),
    lease_type_id INTEGER DEFAULT 0,
    lease_type_txt VARCHAR(50),
    driver_rate INTEGER DEFAULT 0,
    deposit VARCHAR(50),
    compliance NUMERIC(10, 2),
    pause INTEGER,
    alert BOOLEAN DEFAULT FALSE,
    alert_message TEXT,
    pos_note TEXT,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE pos_mirror.pos_driver_presets (
    driver_preset_id INTEGER PRIMARY KEY,
    driver_id INTEGER NOT NULL,
    expense_type_id INTEGER NOT NULL,
    expense_type VARCHAR(50) NOT NULL,
    amount NUMERIC(12, 2) DEFAULT 0,
    su_amount NUMERIC(12, 2),
    date_from TIMESTAMP,
    date_to TIMESTAMP,
    period INTEGER DEFAULT 0,
    day_of_period INTEGER DEFAULT 0,
    per_type VARCHAR(50) NOT NULL,
    total_amount NUMERIC(12, 2) DEFAULT 0,
    amount_left NUMERIC(12, 2) DEFAULT 0,
    pause BOOLEAN DEFAULT FALSE,
    deleted BOOLEAN DEFAULT FALSE,
    note VARCHAR(50),
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE pos_mirror.pos_savings_transactions (
    id BIGSERIAL PRIMARY KEY,
    driver_id INTEGER NOT NULL,
    transaction_date TIMESTAMP NOT NULL,
    amount NUMERIC(12, 2) NOT NULL,
    receipt_id VARCHAR(50),
    driver_name VARCHAR(100),
    hack_license VARCHAR(20),
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_hack_license
    ON pos_mirror.pos_savings_transactions (hack_license);
CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_driver_id
    ON pos_mirror.pos_savings_transactions (driver_id);
CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_transaction_date
    ON pos_mirror.pos_savings_transactions (transaction_date);

CREATE TABLE pos_mirror.pos_driver_balances (
    id BIGSERIAL PRIMARY KEY,
    balance_date DATE NOT NULL,
    medallion_no VARCHAR(20),
    driver_name VARCHAR(150),
    hack_license VARCHAR(40),
    balance NUMERIC(12, 2) NOT NULL,
    lease_type VARCHAR(30),
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pos_driver_balances_hack_license
    ON pos_mirror.pos_driver_balances (hack_license);
CREATE INDEX IF NOT EXISTS idx_pos_driver_balances_medallion_no
    ON pos_mirror.pos_driver_balances (medallion_no);

CREATE TABLE pos_mirror.pos_driver_live_metrics (
    hack_license VARCHAR(40) PRIMARY KEY,
    medallion_no VARCHAR(20),
    cc_unsettled_7d NUMERIC(12, 2) NOT NULL DEFAULT 0,
    installments_remaining NUMERIC(12, 2) NOT NULL DEFAULT 0,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE pos_mirror.pos_driver_lease_cards (
    id BIGSERIAL PRIMARY KEY,
    medallion_no VARCHAR(30) NOT NULL,
    hack_license VARCHAR(50) NOT NULL,
    driver_name VARCHAR(150),
    dr_lic VARCHAR(60),
    card_dated TIMESTAMP,
    status_id INTEGER,
    synced_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_pos_driver_lease_cards_med_hack UNIQUE (medallion_no, hack_license)
);

CREATE INDEX IF NOT EXISTS idx_pos_driver_lease_cards_medallion_no
    ON pos_mirror.pos_driver_lease_cards (medallion_no);
CREATE INDEX IF NOT EXISTS idx_pos_driver_lease_cards_hack_license
    ON pos_mirror.pos_driver_lease_cards (hack_license);

CREATE TABLE pos_mirror.pos_sync_heartbeat (
    id SERIAL PRIMARY KEY,
    job_name VARCHAR(100) NOT NULL UNIQUE,
    last_success_at TIMESTAMPTZ,
    rows_synced INTEGER NOT NULL DEFAULT 0,
    status VARCHAR(50) NOT NULL,
    error_message TEXT
);

RESET ROLE;

GRANT SELECT ON ALL TABLES IN SCHEMA pos_mirror TO web_app;
