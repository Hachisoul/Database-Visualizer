"""Sample shop app with SQL embedded in Python code (test input for sql_parser.py)."""
from datetime import datetime
import sqlite3

SCHEMA = """
CREATE TABLE customers (
    customer_id INTEGER PRIMARY KEY,
    name        VARCHAR(100) NOT NULL,
    email       VARCHAR(255) UNIQUE
);

CREATE TABLE products (
    product_id  INTEGER PRIMARY KEY,
    title       VARCHAR(200),
    price       DECIMAL(10, 2)
);

CREATE TABLE orders (
    order_id    INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE order_items (
    order_id    INTEGER,
    product_id  INTEGER,
    quantity    INTEGER,
    PRIMARY KEY (order_id, product_id),
    CONSTRAINT fk_item_order FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

-- added later in a migration
ALTER TABLE order_items ADD CONSTRAINT fk_item_product
    FOREIGN KEY (product_id) REFERENCES products(product_id);
"""


def customer_orders(conn, customer_id):
    # Query split across several concatenated strings
    sql = ("SELECT c.name, o.order_id, p.title, oi.quantity "
           "FROM customers c "
           "INNER JOIN orders o ON o.customer_id = c.customer_id "
           "JOIN order_items AS oi ON oi.order_id = o.order_id "
           "LEFT JOIN products p ON p.product_id = oi.product_id "
           "WHERE c.customer_id = ?")
    return conn.execute(sql, (customer_id,)).fetchall()


def shipments_report(conn):
    # Old-style implicit join in WHERE, plus a table with no CREATE TABLE
    return conn.execute('''
        SELECT s.tracking_no, o.order_id, s.carrier
        FROM shipments s, orders o
        WHERE s.order_id = o.order_id
          AND s.shipped_at > ?
    ''', (datetime.now(),)).fetchall()


def add_review(conn, product_id, customer_id, stars):
    conn.execute("INSERT INTO reviews (product_id, customer_id, stars) VALUES (?, ?, ?)",
                 (product_id, customer_id, stars))


def top_reviewed(conn):
    return conn.execute("""
        WITH scores AS (
            SELECT r.product_id, AVG(r.stars) AS avg_stars
            FROM reviews r
            GROUP BY r.product_id
        )
        SELECT p.title, sc.avg_stars
        FROM products p
        JOIN scores sc ON sc.product_id = p.product_id
        ORDER BY sc.avg_stars DESC
    """).fetchall()
