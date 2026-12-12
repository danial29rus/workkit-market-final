import asyncio
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from .config import settings
from .http_security import SecurityMiddleware
from . import fulfilment, payment_sync
from .routers import admin, auth, catalog, orders, payments, site, support

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')



@asynccontextmanager
async def lifespan(_: FastAPI):
    tasks = [asyncio.create_task(fulfilment.run_forever())]
    if settings.payment_sync_interval > 0:
        tasks.append(asyncio.create_task(payment_sync.run_forever()))
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(title=settings.app_name, lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request, exc):
    # Do not echo raw input or validator context: it may contain passwords,
    # NaN/Infinity, or objects which cannot be encoded as JSON.
    return JSONResponse(status_code=422, content={'detail': [
        {'loc': list(error['loc']), 'type': error['type'], 'msg': error['msg']}
        for error in exc.errors()
    ]}, headers={'Cache-Control': 'no-store'})


app.add_middleware(SecurityMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_origin],
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

@app.get('/health')
def health():
    return {'status': 'ok'}

app.include_router(site.router, prefix=settings.api_prefix)
app.include_router(auth.router, prefix=settings.api_prefix)
app.include_router(catalog.router, prefix=settings.api_prefix)
app.include_router(orders.router, prefix=settings.api_prefix)
app.include_router(payments.router, prefix=settings.api_prefix)
app.include_router(support.router, prefix=settings.api_prefix)
app.include_router(admin.router, prefix=settings.api_prefix)
