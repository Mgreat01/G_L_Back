from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool

from app.infrastructure.persistence import engine, Base
from app.presentation.api import alert_router, auth_router, location_router, profile_router
from app.core.config import settings

# Import models
from app.models.alert_model import Alert
from app.models.location_model import LocationUpdate
from app.models.profile_model import Profile

@asynccontextmanager
async def lifespan(_app: FastAPI):
    await run_in_threadpool(Base.metadata.create_all, bind=engine)
    try:
        yield
    finally:
        await run_in_threadpool(engine.dispose)


app = FastAPI(
    title="Secure Alert Platform API",
    version="1.0.0",
    description="E2EE encrypted alert system with GPS tracking",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# REGISTER ROUTES
app.include_router(auth_router)
app.include_router(alert_router)
app.include_router(location_router)
app.include_router(profile_router)

@app.get("/")
def root():
    return {"message": "API running"}
