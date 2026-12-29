-- Migration: net sales (subtract failed deliveries / returned goods)
-- Date: 2026-12-29
-- Purpose: Salework report/product still counts orders in state "THẤT THU" and
--          goods customers send back. These tables hold what must be subtracted.
--            sales_lost_orders      orders isolated through getOrderReport
--            sales_return_receipts  warehouse return receipts (Nhập hàng hoàn)
--            sales_return_items     product lines to subtract (both sources)
--            sales_return_days      which days have been reconciled
-- Safe to run multiple times (idempotent). Does not touch existing tables.

CREATE TABLE IF NOT EXISTS sales_lost_orders (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    brand_key VARCHAR(32) NOT NULL,
    day_start_ms BIGINT NOT NULL,
    win_start_ms BIGINT NOT NULL,
    win_end_ms BIGINT NOT NULL,
    channel VARCHAR(64) NOT NULL,
    order_count INT NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_sales_lost_window (brand_key, channel, win_start_ms, win_end_ms),
    INDEX idx_sales_lost_day (brand_key, day_start_ms)
);

CREATE TABLE IF NOT EXISTS sales_return_receipts (
    brand_key VARCHAR(32) NOT NULL,
    receipt_code VARCHAR(64) NOT NULL,
    receipt_ms BIGINT NOT NULL,
    kind VARCHAR(16) NOT NULL,
    state VARCHAR(64) NOT NULL DEFAULT '',
    note VARCHAR(255) NULL,
    items_json TEXT NOT NULL,
    matched_lost_order_id BIGINT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (brand_key, receipt_code),
    INDEX idx_sales_receipt_time (brand_key, receipt_ms)
);

CREATE TABLE IF NOT EXISTS sales_return_items (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    brand_key VARCHAR(32) NOT NULL,
    source VARCHAR(16) NOT NULL,
    lost_order_id BIGINT NULL,
    receipt_code VARCHAR(64) NULL,
    event_ms BIGINT NOT NULL,
    channel VARCHAR(64) NOT NULL DEFAULT '',
    shop_id VARCHAR(128) NOT NULL DEFAULT '',
    code VARCHAR(128) NOT NULL,
    name VARCHAR(255) NULL,
    return_qty DECIMAL(18, 4) NOT NULL DEFAULT 0,
    return_revenue DECIMAL(18, 2) NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_sales_return_time (brand_key, event_ms, code),
    INDEX idx_sales_return_source (brand_key, source),
    CONSTRAINT fk_sales_return_lost
        FOREIGN KEY (lost_order_id) REFERENCES sales_lost_orders(id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_return_days (
    brand_key VARCHAR(32) NOT NULL,
    day_start_ms BIGINT NOT NULL,
    lost_orders INT NOT NULL DEFAULT 0,
    unresolved_orders INT NOT NULL DEFAULT 0,
    reconciled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (brand_key, day_start_ms)
);
