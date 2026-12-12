"""Request limits for the single API worker shipped in Docker Compose."""
import math
import time
from collections import OrderedDict, deque
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from .config import settings


class RateLimiter:
    def __init__(self, capacity=8192):
        self.buckets = OrderedDict()
        self.capacity = capacity

    def check(self, key, limit, window, record=True):
        now = time.monotonic()
        # All windows are <= 3600s. Keep memory bounded without evicting active limits.
        while self.buckets and next(iter(self.buckets.values()))[0] <= now - 3600:
            self.buckets.popitem(last=False)
        entry = self.buckets.get(key)
        events = entry[1] if entry else deque()
        while events and events[0] <= now - window:
            events.popleft()
        if len(events) >= limit:
            return max(1, math.ceil(events[0] + window - now))
        if record:
            if not entry and len(self.buckets) >= self.capacity:
                return 60
            events.append(now)
            self.buckets[key] = (now, events)
            self.buckets.move_to_end(key)
        return 0


class SecurityMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        self.limiter = RateLimiter()

    async def dispatch(self, request, call_next):
        path = request.url.path.rstrip('/')
        route = path.removeprefix(settings.api_prefix)
        client = request.client.host if request.client else 'unknown'
        admin = route.startswith('/admin/')
        rules = []
        if request.method == 'POST':
            if route in {'/orders/quote', '/orders/gift-cart/quote'}:
                rules.append(('quote', 60, 60))
            elif route in {'/orders', '/orders/gift-cart'}:
                rules.append(('checkout', 10, 60))
            elif route.startswith('/payments/orders/'):
                rules.append(('payment', 10, 60))
            if path.endswith('/auth/register'):
                rules.append(('register', 5, 3600))
            elif '/auth/' in path:
                rules.append(('auth', 20, 60))
            if path.endswith('/admin/session'):
                rules.append(('admin-login', 10, 60))
            if '/support/tickets' in path:
                rules.append(('support', 20, 60))
            if path.endswith('/payments/mulenpay/callback'):
                rules.append(('callback', 60, 60))
        if admin:
            retry = self.limiter.check((client, 'admin-failures'), 30, 60, record=False)
            if retry:
                return self.reject(retry)
        for group, limit, window in rules:
            retry = self.limiter.check((client, group), limit, window)
            if retry:
                return self.reject(retry)
        if request.method in {'POST', 'PUT', 'PATCH'}:
            chunks, size = [], 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > 65536:
                    return JSONResponse({'detail': 'request_too_large'}, status_code=413)
                chunks.append(chunk)
            request._body = b''.join(chunks)
        response = await call_next(request)
        if admin and response.status_code == 401:
            self.limiter.check((client, 'admin-failures'), 30, 60)
        if admin or '/auth/' in path or '/orders' in path or '/support/' in path:
            response.headers['Cache-Control'] = 'no-store'
        return response

    @staticmethod
    def reject(retry):
        return JSONResponse({'detail': 'too_many_requests'}, status_code=429,
                            headers={'Retry-After': str(retry), 'Cache-Control': 'no-store'})
