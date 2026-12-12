"""Optional real PostgreSQL checks; use only a disposable database.

TEST_POSTGRES_URL=postgresql+psycopg://... python -m unittest discover -s tests -v
Each test creates and removes its own schema, never existing tables.
"""
import os
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

os.environ.update(ADMIN_TOKEN='test-admin-' + 'a' * 40, JWT_SECRET='test-jwt-' + 'b' * 40,
                  DATABASE_URL='sqlite://', FRONTEND_ORIGIN='https://shop.example',
                  PAYMENT_SYNC_INTERVAL='0', SMTP_HOST='', EMAIL_VERIFICATION_ENABLED='false')
from app.db import Base
from app.models import Category, Customer, Product, ProductVariant, PromoCode
from app.services import OrderService


@unittest.skipUnless(os.environ.get('TEST_POSTGRES_URL'), 'Requires disposable PostgreSQL')
class OrderConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'security_test_' + secrets.token_hex(8)
        self.root_engine = create_engine(os.environ['TEST_POSTGRES_URL'])
        with self.root_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA {self.schema}'))
        self.engine = create_engine(os.environ['TEST_POSTGRES_URL'], connect_args={'options': f'-csearch_path={self.schema} -clock_timeout=5000'})
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            category = Category(slug='test', name='Test')
            product = Product(slug='test', title='Test', short_description='', description='', image_url='', category=category)
            variant = ProductVariant(product=product, name='Test', sku='test', price=100, stock_quantity=2)
            customers = [Customer(email=f'{i}@example.com', bonus_balance=100) for i in range(2)]
            promo = PromoCode(code='ONCE', discount_type='fixed', discount_value=10, min_order_amount=0, usage_limit=1)
            db.add_all([variant, promo, *customers])
            db.commit()
            self.variant_id = variant.id
            self.customer_ids = [customer.id for customer in customers]

    def tearDown(self):
        self.engine.dispose()
        with self.root_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA {self.schema} CASCADE'))
        self.root_engine.dispose()

    def checkout_pair(self, same_customer=True, bonus=Decimal('0'), promo=None):
        barrier = Barrier(2)
        def checkout(index):
            with Session(self.engine, expire_on_commit=False) as db:
                customer = db.get(Customer, self.customer_ids[0 if same_customer else index])
                # Both sessions load the old balance before either can write.
                barrier.wait(timeout=5)
                try:
                    OrderService.create(db, customer, self.variant_id, promo_code=promo, bonus_amount=bonus)
                    return 'created'
                except ValueError as exc:
                    db.rollback()
                    return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(checkout, range(2)))

    def test_same_bonus_cannot_be_spent_twice(self):
        self.assertCountEqual(self.checkout_pair(bonus=Decimal('100')), ['created', 'bonus_balance_exceeded'])
        with Session(self.engine) as db:
            self.assertEqual(db.get(Customer, self.customer_ids[0]).bonus_balance, 0)
            self.assertEqual(db.get(ProductVariant, self.variant_id).stock_quantity, 1)

    def test_last_stock_cannot_be_sold_twice(self):
        with Session(self.engine) as db:
            db.get(ProductVariant, self.variant_id).stock_quantity = 1
            db.commit()
        self.assertCountEqual(self.checkout_pair(same_customer=False), ['created', 'out_of_stock'])

    def test_promo_usage_limit_cannot_be_exceeded(self):
        self.assertCountEqual(self.checkout_pair(same_customer=False, promo='ONCE'), ['created', 'promo_limit_reached'])

    def test_concurrent_cancellation_does_not_duplicate_refund(self):
        with Session(self.engine) as db:
            order = OrderService.create(db, db.get(Customer, self.customer_ids[0]), self.variant_id, bonus_amount=Decimal('100'))
            order_id = order.id
        barrier = Barrier(2)
        def cancel(_):
            from app.models import Order
            with Session(self.engine) as db:
                order = db.get(Order, order_id)
                order.customer  # Preload stale data in both sessions.
                barrier.wait(timeout=5)
                OrderService.set_status(db, order, 'cancelled')
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(cancel, range(2)))
        with Session(self.engine) as db:
            self.assertEqual(db.get(Customer, self.customer_ids[0]).bonus_balance, 100)
            self.assertEqual(db.get(ProductVariant, self.variant_id).stock_quantity, 2)
