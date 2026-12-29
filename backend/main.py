# backend/main.py
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from api import products, warehouses, purchases, production, reports, auth, drafts, sales_management, accounts, integration
from jobs.sales_realtime_sync import start_sales_realtime_sync_worker
from jobs.sales_catalog_daily_refresh import start_sales_catalog_daily_refresh_worker
from jobs.sales_returns_refresh import start_sales_returns_worker

app = FastAPI(title="Fashion WMS API")

os.makedirs("static/images", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

# --- CẤU HÌNH CORS (CHO PHÉP FRONTEND GỌI VÀO) ---
origins = [
    "http://localhost:3000", # Port mặc định của React/Vite
    "http://localhost:5173", # Port mặc định khác của Vite
    "http://45.117.177.181",      # <--- THÊM DÒNG NÀY (IP VPS - Frontend chạy port 80)
    "http://45.117.177.181:3000", # <--- THÊM DÒNG NÀY
    "http://ranbeevn.com",       # <--- THÊM
    "http://www.ranbeevn.com",   # <--- THÊM
    "*"                      # Hoặc để "*" để cho phép tất cả (chỉ dùng khi dev)
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# --------------------------------------------------

app.include_router(products.router, prefix="/api/v1", tags=["Products"])
app.include_router(warehouses.router, prefix="/api/v1", tags=["Warehouses"])
app.include_router(purchases.router, prefix="/api/v1", tags=["Purchasing"])
app.include_router(production.router, prefix="/api/v1", tags=["Production"])
app.include_router(reports.router, prefix="/api/v1", tags=["Reports"])
app.include_router(auth.router, prefix="/api/v1", tags=["Authentication"])
app.include_router(drafts.router,prefix="/api/v1", tags=["Auth"])
app.include_router(sales_management.router, prefix="/api/v1", tags=["Sales Management"])
app.include_router(accounts.router, prefix="/api/v1", tags=["Account Management"])
app.include_router(integration.router, prefix="/api/v1", tags=["Integration (read-only API key)"])
if os.getenv("INVENTORY_CHECK_ENABLED", "false").lower() == "true":
    from api import inventory_check

    app.include_router(inventory_check.router, prefix="/api/v1", tags=["Inventory Check"])


@app.on_event("startup")
def on_startup():
    start_sales_realtime_sync_worker()
    start_sales_catalog_daily_refresh_worker()
    start_sales_returns_worker()


@app.get("/")
def health_check():
    return {"status": "ok", "system": "Fashion WMS Backend"}