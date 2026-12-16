"""Run from backend: python -m unittest discover -s tests -v."""
import os
import logging
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

# Never use the developer's or production database/secrets in tests.
os.environ.update(ADMIN_TOKEN='test-admin-' + 'a' * 40, JWT_SECRET='test-jwt-' + 'b' * 40,
                  DATABASE_URL='sqlite://', FRONTEND_ORIGIN='https://shop.example',
                  PAYMENT_SYNC_INTERVAL='0', SMTP_HOST='', EMAIL_VERIFICATION_ENABLED='false')

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from app.config import Settings, settings
from app.db import Base, get_db
from app.http_security import RateLimiter
from app.main import app
from app.models import BonusTransaction, Category, Customer, Product, ProductVariant
from app.routers.auth import _award_registration_bonus, _code_hash, _now
from app.routers.admin import ADMIN_COOKIE, admin_signing_key
from app.security import create_access_token, hash_password, verify_password
from app.services import OrderService
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
logging.getLogger('httpx').setLevel(logging.WARNING)


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        self.customer = Customer(email='customer@example.com', full_name='Customer', bonus_balance=100,
                                 password_hash=hash_password('original-password'))
        category = Category(slug='test', name='Test')
        product = Product(slug='test', title='Test', short_description='', description='', image_url='', category=category)
        self.variant = ProductVariant(product=product, name='Test', sku='test', price=100, stock_quantity=2)
        self.db.add_all([self.customer, self.variant])
        self.db.commit()
        app.dependency_overrides[get_db] = lambda: self.db
        app.middleware_stack = None  # Fresh rate limits for each scenario.
        self.client = TestClient(app, base_url='https://shop.example')
        self.origin = {'Origin': 'https://shop.example'}

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def login(self):
        return self.client.post('/api/admin/session', json={'token': settings.admin_token}, headers=self.origin)

    def test_admin_requires_session_and_rejects_legacy_header(self):
        for headers in ({}, {'X-Admin-Token': settings.admin_token}, {'Authorization': 'Bearer ' + create_access_token(self.customer.id)}):
            self.assertEqual(self.client.get('/api/admin/summary', headers=headers).status_code, 401)

    def test_admin_login_sets_private_cookie_and_allows_data(self):
        response = self.login()
        self.assertEqual(response.status_code, 204)
        cookie = response.headers['set-cookie']
        for value in ('HttpOnly', 'Secure', 'SameSite=strict', 'Path=/api/admin', 'Max-Age=3600'):
            self.assertIn(value, cookie)
        self.assertNotIn(settings.admin_token, cookie)
        response = self.client.get('/api/admin/users')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_wrong_and_unicode_admin_tokens_rejected(self):
        for token in ('wrong', 'неверный-токен'):
            self.assertEqual(self.client.post('/api/admin/session', json={'token': token}, headers=self.origin).status_code, 401)

    def test_login_rejects_foreign_or_missing_origin(self):
        for headers in ({}, {'Origin': 'https://evil.example'}):
            self.assertEqual(self.client.post('/api/admin/session', json={'token': settings.admin_token}, headers=headers).status_code, 403)

    def test_cookie_does_not_authorize_cross_origin_mutation(self):
        self.login()
        response = self.client.patch('/api/admin/orders/missing', json={'status': 'paid'}, headers={'Origin': 'https://evil.example'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.patch('/api/admin/orders/missing', json={'status': 'paid'}, headers=self.origin).status_code, 404)

    def test_logout_clears_session(self):
        self.login()
        self.assertEqual(self.client.delete('/api/admin/session', headers=self.origin).status_code, 204)
        self.assertEqual(self.client.get('/api/admin/summary').status_code, 401)

    def test_expired_and_customer_jwt_cannot_be_admin_session(self):
        now = datetime.now(timezone.utc)
        expired = jwt.encode({'sub': 'admin', 'aud': 'workkit-admin', 'iat': now - timedelta(hours=2),
                              'exp': now - timedelta(hours=1)}, admin_signing_key(), algorithm='HS256')
        for token in (expired, create_access_token(self.customer.id), 'broken'):
            self.client.cookies.set(ADMIN_COOKIE, token, domain='shop.example', path='/api/admin')
            self.assertEqual(self.client.get('/api/admin/summary').status_code, 401)

    def test_secret_rotation_invalidates_session(self):
        self.login()
        with patch.object(settings, 'admin_token', 'rotated-' + 'c' * 40):
            self.assertEqual(self.client.get('/api/admin/summary').status_code, 401)

    def test_admin_bruteforce_is_limited(self):
        for _ in range(30):
            self.assertEqual(self.client.get('/api/admin/summary').status_code, 401)
        response = self.client.get('/api/admin/summary')
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers['retry-after']), 0)

    def test_admin_login_is_limited(self):
        for _ in range(10):
            self.assertEqual(self.client.post('/api/admin/session', json={'token': 'wrong'}, headers=self.origin).status_code, 401)
        self.assertEqual(self.login().status_code, 429)

    def test_registration_is_limited(self):
        for _ in range(5):
            self.assertEqual(self.client.post('/api/auth/register', json={}).status_code, 422)
        self.assertEqual(self.client.post('/api/auth/register', json={}).status_code, 429)

    def test_customer_login_is_limited(self):
        for _ in range(20):
            self.assertEqual(self.client.post('/api/auth/login', json={'email': 'nobody@example.com', 'password': 'wrong'}).status_code, 401)
        self.assertEqual(self.client.post('/api/auth/login', json={}).status_code, 429)

    def test_long_password_rejected_before_hashing(self):
        self.assertEqual(self.client.post('/api/auth/login', json={'email': self.customer.email, 'password': 'x' * 129}).status_code, 422)

    def test_nonfinite_inputs_return_422_without_echoing_input(self):
        for value in ('NaN', 'Infinity', '-Infinity', '1e9999'):
            for field in ('bonus_amount', 'variant_id', 'quantity'):
                response = self.client.post('/api/orders/quote', content='{"variant_id":1,"' + field + '":' + value + '}',
                                            headers={'Content-Type': 'application/json'})
                self.assertEqual(response.status_code, 422)
                self.assertNotIn('input', response.json()['detail'][0])
                self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_validation_errors_do_not_echo_passwords(self):
        password = 'private-password-' + 'x' * 128
        response = self.client.post('/api/auth/login', json={'email': 'bad', 'password': password})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(password, response.text)

    def test_quote_limit_is_shared_between_cart_and_single_item(self):
        for i in range(60):
            route = '/api/orders/quote' if i % 2 else '/api/orders/gift-cart/quote'
            self.assertEqual(self.client.post(route, json={}).status_code, 422)
        self.assertEqual(self.client.post('/api/orders/quote', json={}).status_code, 429)
        self.assertEqual(self.client.post('/api/orders/gift-cart/quote', json={}).status_code, 429)

    def test_order_and_payment_creation_are_limited(self):
        for route in ('/api/orders', '/api/payments/orders/missing'):
            for _ in range(10):
                self.assertEqual(self.client.post(route, json={}).status_code, 401)
            self.assertEqual(self.client.post(route, json={}).status_code, 429)

    def test_forged_forwarded_ip_does_not_bypass_quote_limit(self):
        # nginx appends the connection's true public address after supplied XFF.
        proxied = TestClient(ProxyHeadersMiddleware(app, trusted_hosts='127.0.0.1,172.16.0.0/12'),
                             client=('172.20.0.1', 12345), base_url='https://shop.example')
        try:
            for i in range(61):
                response = proxied.post('/api/orders/quote', json={},
                                        headers={'X-Forwarded-For': f'203.0.113.{i}, 154.81.136.232'})
                self.assertEqual(response.status_code, 422 if i < 60 else 429)
        finally:
            proxied.close()

    def test_support_is_limited(self):
        for _ in range(20):
            self.assertEqual(self.client.post('/api/support/tickets', json={}).status_code, 401)
        self.assertEqual(self.client.post('/api/support/tickets', json={}).status_code, 429)

    def test_oversized_and_chunked_requests_rejected(self):
        self.assertEqual(self.client.post('/api/auth/login', content=b'x' * 65537).status_code, 413)
        self.assertEqual(self.client.post('/api/auth/login', content=iter([b'x' * 32768] * 3)).status_code, 413)

    def test_callback_disabled_without_secret(self):
        with patch.object(settings, 'mulenpay_callback_token', ''):
            self.assertEqual(self.client.post('/api/payments/mulenpay/callback', json={}).status_code, 403)

    def test_callback_unicode_secret_is_safe_and_malformed_json_rejected(self):
        with patch.object(settings, 'mulenpay_callback_token', 'секрет'):
            self.assertEqual(self.client.post('/api/payments/mulenpay/callback?token=abc', json={}).status_code, 403)
            self.assertEqual(self.client.post('/api/payments/mulenpay/callback', params={'token': 'секрет'}, json=[]).status_code, 400)

    def test_unverified_registration_cannot_reset_password_when_mail_disabled(self):
        self.customer.email_verified = False
        self.db.commit()
        response = self.client.post('/api/auth/register', json={'full_name': 'Attacker', 'email': self.customer.email, 'password': 'attacker-password'})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(verify_password('original-password', self.customer.password_hash))

    def test_registration_without_email_verification_awards_bonus_once(self):
        response = self.client.post('/api/auth/register', json={'full_name': 'New Customer', 'email': 'new@example.com', 'password': 'new-password'})
        self.assertEqual(response.status_code, 200)
        amount = Decimal(response.json()['registration_bonus'])
        self.assertGreaterEqual(amount, 10)
        self.assertLessEqual(amount, 99)
        self.assertEqual(Decimal(response.json()['user']['bonus_balance']), amount)
        customer = self.db.get(Customer, response.json()['user']['id'])
        self.assertTrue(customer.registration_bonus_awarded)
        self.assertIsNone(_award_registration_bonus(self.db, customer))
        self.db.commit()
        login = self.client.post('/api/auth/login', json={'email': customer.email, 'password': 'new-password'})
        self.assertEqual(login.status_code, 200)
        self.assertEqual(Decimal(login.json()['user']['bonus_balance']), amount)
        self.assertEqual(self.db.query(BonusTransaction).filter_by(customer_id=customer.id, kind='registration').count(), 1)

    def test_registration_with_email_verification_awards_bonus_after_code(self):
        with patch.object(settings, 'email_verification_enabled', True), patch.object(settings, 'smtp_host', 'smtp.example.com'), patch('app.routers.auth.send_mail'):
            response = self.client.post('/api/auth/register', json={'full_name': 'New Customer', 'email': 'new@example.com', 'password': 'new-password'})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()['verification_required'])
            customer = self.db.query(Customer).filter_by(email='new@example.com').one()
            self.assertEqual(customer.bonus_balance, 0)
            self.assertFalse(customer.registration_bonus_awarded)
            customer.verify_code_hash = _code_hash(customer.email, '123456')
            customer.verify_expires_at = _now() + timedelta(minutes=5)
            self.db.commit()
            response = self.client.post('/api/auth/verify-email', json={'email': customer.email, 'code': '123456'})
            self.assertEqual(response.status_code, 200)
            amount = Decimal(response.json()['registration_bonus'])
            self.assertGreaterEqual(amount, 10)
            self.assertLessEqual(amount, 99)
            self.assertEqual(Decimal(response.json()['user']['bonus_balance']), amount)
            self.assertEqual(self.client.post('/api/auth/verify-email', json={'email': customer.email, 'code': '123456'}).status_code, 400)
            self.assertEqual(self.db.query(BonusTransaction).filter_by(customer_id=customer.id, kind='registration').count(), 1)

    def test_hidden_product_cannot_be_ordered(self):
        self.variant.product.active = False
        self.db.commit()
        with self.assertRaisesRegex(ValueError, 'variant_not_found'):
            OrderService.create(self.db, self.customer, self.variant.id)

    def test_cancellation_restores_resources_only_once_and_is_terminal(self):
        order = OrderService.create(self.db, self.customer, self.variant.id, bonus_amount=Decimal('100'))
        self.assertEqual(self.customer.bonus_balance, 0)
        self.assertEqual(self.variant.stock_quantity, 1)
        OrderService.set_status(self.db, order, 'cancelled')
        OrderService.set_status(self.db, order, 'cancelled')
        self.assertEqual(self.customer.bonus_balance, 100)
        self.assertEqual(self.variant.stock_quantity, 2)
        with self.assertRaisesRegex(ValueError, 'invalid_status_transition'):
            OrderService.set_status(self.db, order, 'awaiting_payment')

    def test_paid_order_cannot_return_to_unpaid_and_award_bonus_again(self):
        order = OrderService.create(self.db, self.customer, self.variant.id)
        order.bonus_earned_amount = Decimal('2')  # Legacy orders may still have cashback.
        self.db.commit()
        OrderService.set_status(self.db, order, 'paid')
        with self.assertRaisesRegex(ValueError, 'invalid_status_transition'):
            OrderService.set_status(self.db, order, 'awaiting_payment')
        self.assertEqual(self.customer.bonus_balance, 102)


class ConfigurationTests(unittest.TestCase):
    def test_weak_and_identical_secrets_rejected(self):
        for values in ({'admin_token': ''}, {'jwt_secret': 'short'}, {'admin_token': 'CHANGE_TO_LONG_RANDOM_TOKEN' * 2},
                       {'admin_token': 'x' * 40, 'jwt_secret': 'x' * 40}):
            with self.assertRaises(ValueError):
                Settings(_env_file=None, **values)

    def test_rate_limit_expires_and_memory_is_bounded(self):
        limiter = RateLimiter(capacity=1)
        with patch('app.http_security.time.monotonic', return_value=100):
            self.assertEqual(limiter.check('ip', 1, 60), 0)
            self.assertEqual(limiter.check('ip', 1, 60), 60)
            self.assertEqual(limiter.check('another-ip', 1, 60), 60)
        with patch('app.http_security.time.monotonic', return_value=161):
            self.assertEqual(limiter.check('ip', 1, 60), 0)
        with patch('app.http_security.time.monotonic', return_value=4000):
            self.assertEqual(limiter.check('another-ip', 1, 60), 0)


if __name__ == '__main__':
    unittest.main()
