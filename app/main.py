"""FastAPI application: single-validator offline staking settlement API."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import service
from .db import init_db
from .schemas import AdvanceBlockIn, SlashIn, StakeIn, UnstakeIn


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Single-Validator Offline Settlement API",
    version="1.0.0",
    description=(
        "Synthetic staking / partial-unstaking / slashing settlement. "
        "All amounts are integers in the minimum token unit. "
        "Simulated block height is monotonic."
    ),
    lifespan=lifespan,
)


@app.exception_handler(service.ApiError)
async def api_error_handler(_: Request, exc: service.ApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/state")
def state() -> dict:
    return service.get_state()


@app.post("/blocks/advance")
def advance_block(body: AdvanceBlockIn) -> dict:
    return service.advance_block(body.to_block)


@app.post("/stakes")
def create_stake(body: StakeIn) -> dict:
    return service.create_stake(body.amount)


@app.get("/stakes")
def list_stakes() -> list[dict]:
    return service.list_stakes()


@app.post("/unstakes")
def create_unstake(body: UnstakeIn) -> dict:
    return service.create_unstake(body.stake_id, body.amount)


@app.get("/unstakes")
def list_unstakes(stake_id: int | None = None) -> list[dict]:
    return service.list_unstakes(stake_id)


@app.get("/unstakes/{unstake_id}")
def get_unstake(unstake_id: int) -> dict:
    return service.get_unstake(unstake_id)


@app.post("/unstakes/{unstake_id}/pay")
def pay_unstake(unstake_id: int) -> dict:
    return service.pay_unstake(unstake_id)


@app.post("/slashes")
def register_slash(body: SlashIn) -> dict:
    return service.register_slash(body.slash_uid, body.fault_block, body.percent)


@app.get("/slashes")
def list_slashes() -> list[dict]:
    return service.list_slashes()


@app.get("/slashes/{slash_uid:path}")
def get_slash(slash_uid: str) -> dict:
    return service.get_slash(slash_uid)
