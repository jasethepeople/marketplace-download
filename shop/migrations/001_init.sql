-- Marketplace schema v1: users, listings, orders, disputes, and the
-- append-only double-entry ledger (accounts, transactions, postings).

BEGIN;

CREATE TABLE users (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username      TEXT        NOT NULL UNIQUE,
    password_hash TEXT        NOT NULL,
    is_seller     BOOLEAN     NOT NULL DEFAULT FALSE,
    is_moderator  BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE sessions (
    token       TEXT        PRIMARY KEY,
    user_id     BIGINT      NOT NULL REFERENCES users(id),
    csrf_token  TEXT        NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL
);

CREATE TABLE seller_profiles (
    user_id      BIGINT PRIMARY KEY REFERENCES users(id),
    display_name TEXT        NOT NULL UNIQUE,
    bio          TEXT        NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE products (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    seller_id    BIGINT      NOT NULL REFERENCES users(id),
    title        TEXT        NOT NULL,
    description  TEXT        NOT NULL DEFAULT '',
    price_cents  BIGINT      NOT NULL CHECK (price_cents > 0),
    stock        INT         NOT NULL CHECK (stock >= 0),
    active       BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX products_active_idx ON products (created_at DESC) WHERE active;
CREATE INDEX products_seller_idx ON products (seller_id);

CREATE TABLE orders (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    buyer_id         BIGINT      NOT NULL REFERENCES users(id),
    seller_id        BIGINT      NOT NULL REFERENCES users(id),
    status           TEXT        NOT NULL
                     CHECK (status IN ('paid', 'shipped', 'completed',
                                       'finalized', 'refunded')),
    total_cents      BIGINT      NOT NULL CHECK (total_cents > 0),
    fee_bps          INT         NOT NULL CHECK (fee_bps BETWEEN 0 AND 10000),
    dispute_id       BIGINT,
    dispute_deadline TIMESTAMPTZ,
    ship_note        TEXT        NOT NULL DEFAULT '',
    shipped_at       TIMESTAMPTZ,
    completed_at     TIMESTAMPTZ,
    finalized_at     TIMESTAMPTZ,
    refunded_at      TIMESTAMPTZ,
    escrow_txn_id    BIGINT,
    settle_txn_id    BIGINT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX orders_buyer_idx ON orders (buyer_id, created_at DESC);
CREATE INDEX orders_seller_idx ON orders (seller_id, created_at DESC);
CREATE INDEX orders_status_idx ON orders (status);

CREATE TABLE order_items (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id         BIGINT NOT NULL REFERENCES orders(id),
    product_id       BIGINT NOT NULL REFERENCES products(id),
    qty              INT    NOT NULL CHECK (qty > 0),
    unit_price_cents BIGINT NOT NULL CHECK (unit_price_cents > 0)
);
CREATE INDEX order_items_order_idx ON order_items (order_id);

-- Ledger: insert-only money rows. Nothing here is ever UPDATEd or DELETEd.
CREATE TABLE accounts (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    type           TEXT        NOT NULL,
    owner_user_id  BIGINT      REFERENCES users(id),
    direction      TEXT        NOT NULL CHECK (direction IN ('debit', 'credit')),
    allow_negative BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX accounts_system_uidx
    ON accounts (type) WHERE owner_user_id IS NULL;
CREATE UNIQUE INDEX accounts_user_uidx
    ON accounts (type, owner_user_id) WHERE owner_user_id IS NOT NULL;

CREATE TABLE transactions (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    txn_type        TEXT        NOT NULL,
    description     TEXT        NOT NULL DEFAULT '',
    ref_type        TEXT,
    ref_id          BIGINT,
    idempotency_key TEXT        UNIQUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE postings (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transaction_id BIGINT      NOT NULL REFERENCES transactions(id),
    account_id     BIGINT      NOT NULL REFERENCES accounts(id),
    seq            INT         NOT NULL,
    debit_cents    BIGINT      NOT NULL DEFAULT 0 CHECK (debit_cents  >= 0),
    credit_cents   BIGINT      NOT NULL DEFAULT 0 CHECK (credit_cents >= 0),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (NOT (debit_cents > 0 AND credit_cents > 0)),
    CHECK (debit_cents > 0 OR credit_cents > 0)
);
CREATE INDEX postings_account_idx ON postings (account_id, transaction_id, seq)
    INCLUDE (debit_cents, credit_cents);
CREATE INDEX postings_txn_idx ON postings (transaction_id);

-- Database-level teeth: no unbalanced transaction can ever commit.
CREATE FUNCTION check_transaction_balanced() RETURNS trigger AS $$
DECLARE
    total_debit  BIGINT;
    total_credit BIGINT;
BEGIN
    SELECT COALESCE(SUM(debit_cents), 0), COALESCE(SUM(credit_cents), 0)
      INTO total_debit, total_credit
      FROM postings
     WHERE transaction_id = NEW.transaction_id;
    IF total_debit <> total_credit THEN
        RAISE EXCEPTION 'transaction % is unbalanced: debits % != credits %',
            NEW.transaction_id, total_debit, total_credit;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER postings_balanced
    AFTER INSERT ON postings
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_transaction_balanced();

CREATE TABLE disputes (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id       BIGINT      NOT NULL UNIQUE REFERENCES orders(id),
    opened_by      BIGINT      NOT NULL REFERENCES users(id),
    reason         TEXT        NOT NULL,
    status         TEXT        NOT NULL DEFAULT 'open'
                   CHECK (status IN ('open', 'resolved')),
    resolution     TEXT        CHECK (resolution IN ('release_seller',
                                                     'refund_buyer', 'split')),
    split_buyer_pct INT        CHECK (split_buyer_pct BETWEEN 0 AND 100),
    penalty_from_deposit_cents BIGINT NOT NULL DEFAULT 0
                   CHECK (penalty_from_deposit_cents >= 0),
    resolution_note TEXT       NOT NULL DEFAULT '',
    resolved_by    BIGINT      REFERENCES users(id),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at    TIMESTAMPTZ
);

ALTER TABLE orders
    ADD CONSTRAINT orders_dispute_fk FOREIGN KEY (dispute_id) REFERENCES disputes(id);

CREATE TABLE payments (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id           BIGINT      NOT NULL REFERENCES users(id),
    target_type       TEXT        NOT NULL,
    target_account_id BIGINT      NOT NULL REFERENCES accounts(id),
    currency          TEXT        NOT NULL,
    usd_cents         BIGINT      NOT NULL CHECK (usd_cents > 0),
    atomic_amount     BIGINT      NOT NULL CHECK (atomic_amount > 0),
    address           TEXT        NOT NULL,
    external_ref      TEXT        NOT NULL,
    adapter           TEXT        NOT NULL,
    status            TEXT        NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'confirmed', 'expired')),
    txid              TEXT,
    expires_at        TIMESTAMPTZ NOT NULL,
    confirmed_at      TIMESTAMPTZ,
    confirm_txn_id    BIGINT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX payments_user_idx ON payments (user_id, created_at DESC);
CREATE INDEX payments_pending_idx ON payments (status) WHERE status = 'pending';

CREATE TABLE payouts (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id           BIGINT      NOT NULL REFERENCES users(id),
    source_account_id BIGINT      NOT NULL REFERENCES accounts(id),
    currency          TEXT        NOT NULL,
    usd_cents         BIGINT      NOT NULL CHECK (usd_cents > 0),
    atomic_amount     BIGINT      NOT NULL CHECK (atomic_amount > 0),
    destination       TEXT        NOT NULL,
    adapter           TEXT        NOT NULL,
    status            TEXT        NOT NULL DEFAULT 'requested'
                      CHECK (status IN ('requested', 'sent', 'confirmed',
                                        'failed')),
    txid              TEXT,
    error             TEXT        NOT NULL DEFAULT '',
    request_txn_id    BIGINT,
    settle_txn_id     BIGINT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    confirmed_at      TIMESTAMPTZ
);
CREATE INDEX payouts_user_idx ON payouts (user_id, created_at DESC);
CREATE INDEX payouts_sent_idx ON payouts (status) WHERE status = 'sent';

CREATE TABLE rates (
    currency           TEXT           PRIMARY KEY,
    usd_cents_per_unit NUMERIC(24,10) NOT NULL CHECK (usd_cents_per_unit > 0),
    updated_at         TIMESTAMPTZ    NOT NULL DEFAULT NOW()
);

COMMIT;