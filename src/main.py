"""
Customer Service - Banking Microservices
Handles: Customer CRUD, KYC management
"""
import os, logging, json, time
from datetime import datetime
from typing import Optional
from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr
from sqlalchemy import create_engine, Column, Integer, String, DateTime, text
from sqlalchemy.orm import declarative_base, Session, sessionmaker
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST
from starlette.responses import Response
import uvicorn

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("customer-service")

def log(correlation_id: str, path: str, latency_ms: float, **kwargs):
    record = {
        "timestamp": datetime.utcnow().isoformat(),
        "service": "customer-service",
        "correlationId": correlation_id,
        "path": path,
        "latency_ms": round(latency_ms, 2),
        **kwargs
    }
    logger.info(json.dumps(record))

# ── Database ──────────────────────────────────────────────────────────────────
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./customer.db")
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {})
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()

class CustomerModel(Base):
    __tablename__ = "customers"
    customer_id = Column(Integer, primary_key=True, index=True)
    name        = Column(String, nullable=False)
    email       = Column(String, unique=True, nullable=False)
    phone       = Column(String, nullable=False)
    kyc_status  = Column(String, default="PENDING")  # PENDING | VERIFIED | REJECTED
    created_at  = Column(DateTime, default=datetime.utcnow)

Base.metadata.create_all(bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ── Seed Data ─────────────────────────────────────────────────────────────────
def seed():
    import csv
    db = SessionLocal()
    if db.query(CustomerModel).count() > 0:
        db.close(); return
    seed_file = os.path.join(os.path.dirname(__file__), "../db/seed_customers.csv")
    if os.path.exists(seed_file):
        with open(seed_file) as f:
            for row in csv.DictReader(f):
                db.add(CustomerModel(
                    customer_id=int(row["customer_id"]),
                    name=row["name"],
                    email=row["email"],
                    phone=row["phone"],
                    kyc_status=row["kyc_status"],
                    created_at=datetime.fromisoformat(row["created_at"])
                ))
        db.commit()
        logger.info(json.dumps({"event": "seed_complete", "service": "customer-service"}))
    db.close()

# ── Prometheus Metrics ────────────────────────────────────────────────────────
from prometheus_client import CollectorRegistry, Counter, Histogram

registry = CollectorRegistry()

REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total HTTP Requests",
    ["method", "path", "status"],
    registry=registry
)

REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "Request Duration",
    ["path"],
    registry=registry
)

# ── Pydantic Schemas ──────────────────────────────────────────────────────────
class CustomerCreate(BaseModel):
    name: str
    email: str
    phone: str
    kyc_status: Optional[str] = "PENDING"

class CustomerUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    kyc_status: Optional[str] = None

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="Customer Service", version="1.0.0", description="Banking Customer Management Service")

@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    start = time.time()
    response = await call_next(request)
    latency = (time.time() - start) * 1000
    REQUEST_COUNT.labels(request.method, request.url.path, response.status_code).inc()
    REQUEST_DURATION.labels(request.url.path).observe(latency / 1000)
    cid = request.headers.get("X-Correlation-ID", "none")
    log(cid, str(request.url.path), latency, method=request.method, status=response.status_code)
    return response

@app.on_event("startup")
def startup():
    seed()

@app.get("/health")
def health():
    return {"status": "UP", "service": "customer-service"}

@app.get("/metrics")
def metrics():
    return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

# ── CRUD ──────────────────────────────────────────────────────────────────────
@app.post("/customers", status_code=201)
def create_customer(body: CustomerCreate, db: Session = Depends(get_db)):
    if db.query(CustomerModel).filter_by(email=body.email).first():
        raise HTTPException(409, "Email already registered")
    c = CustomerModel(**body.dict())
    db.add(c); db.commit(); db.refresh(c)
    return {"customer_id": c.customer_id, "name": c.name, "email": c.email,
            "phone": c.phone, "kyc_status": c.kyc_status, "created_at": str(c.created_at)}

@app.get("/customers")
def list_customers(skip: int = 0, limit: int = 20, db: Session = Depends(get_db)):
    customers = db.query(CustomerModel).offset(skip).limit(limit).all()
    return [{"customer_id": c.customer_id, "name": c.name, "email": c.email,
             "kyc_status": c.kyc_status} for c in customers]

@app.get("/customers/{customer_id}")
def get_customer(customer_id: int, db: Session = Depends(get_db)):
    c = db.query(CustomerModel).filter_by(customer_id=customer_id).first()
    if not c: raise HTTPException(404, "Customer not found")
    return {"customer_id": c.customer_id, "name": c.name,
            "email": c.email[:3] + "***@" + c.email.split("@")[1],  # mask PII
            "phone": "******" + c.phone[-4:],
            "kyc_status": c.kyc_status, "created_at": str(c.created_at)}

@app.patch("/customers/{customer_id}")
def update_customer(customer_id: int, body: CustomerUpdate, db: Session = Depends(get_db)):
    c = db.query(CustomerModel).filter_by(customer_id=customer_id).first()
    if not c: raise HTTPException(404, "Customer not found")
    for k, v in body.dict(exclude_none=True).items():
        setattr(c, k, v)
    db.commit(); db.refresh(c)
    return {"customer_id": c.customer_id, "kyc_status": c.kyc_status, "updated": True}

@app.delete("/customers/{customer_id}", status_code=204)
def delete_customer(customer_id: int, db: Session = Depends(get_db)):
    c = db.query(CustomerModel).filter_by(customer_id=customer_id).first()
    if not c: raise HTTPException(404, "Customer not found")
    db.delete(c); db.commit()

@app.patch("/customers/{customer_id}/kyc")
def update_kyc(customer_id: int, status: str, db: Session = Depends(get_db)):
    if status not in ("PENDING", "VERIFIED", "REJECTED"):
        raise HTTPException(400, "Invalid KYC status")
    c = db.query(CustomerModel).filter_by(customer_id=customer_id).first()
    if not c: raise HTTPException(404, "Customer not found")
    c.kyc_status = status
    db.commit()
    return {"customer_id": customer_id, "kyc_status": status}

# Internal endpoint for other services
@app.get("/internal/customers/{customer_id}")
def get_customer_internal(customer_id: int, db: Session = Depends(get_db)):
    c = db.query(CustomerModel).filter_by(customer_id=customer_id).first()
    if not c: raise HTTPException(404, "Customer not found")
    return {"customer_id": c.customer_id, "name": c.name, "email": c.email,
            "phone": c.phone, "kyc_status": c.kyc_status}

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8011)
