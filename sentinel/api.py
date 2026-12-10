"""
SentinelGraph REST API.

    uv run uvicorn sentinel.api:app --reload --port 8000
    open http://localhost:8000/docs
"""
from __future__ import annotations

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from sentinel import engine
from sentinel.ingest import EtherscanError

app = FastAPI(
    title="SentinelGraph API",
    version="0.1.0",
    description="Explainable wallet risk screening for Ethereum. "
                "Behavioural indicators backed by on-chain evidence, never proof of wrongdoing.",
)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except engine.SentinelError as exc:
        status = 404 if str(exc).startswith("No data") else 400
        raise HTTPException(status_code=status, detail=str(exc))
    except EtherscanError as exc:
        raise HTTPException(status_code=502, detail=f"Upstream data source failed: {exc}")


@app.get("/health", tags=["meta"])
def health():
    return {"status": "ok"}


@app.get("/rules", tags=["meta"], summary="Risk rule catalog with limitations")
def rules():
    return engine.RULES


@app.get("/wallets", tags=["wallets"], summary="Wallets screened so far")
def wallets():
    return _run(engine.screened_wallets)


@app.post("/wallets/{address}/screen", tags=["wallets"],
          summary="Pull the wallet's history (if missing or stale) and return its risk score")
def screen(address: str, days: int = Query(90, ge=1, le=365), refresh: bool = False):
    _run(engine.ensure_ingested, address, days=days, refresh=refresh)
    return _run(engine.risk_score, address)


@app.get("/wallets/{address}/profile", tags=["wallets"])
def profile(address: str):
    return _run(engine.wallet_profile, address)


@app.get("/wallets/{address}/risk", tags=["wallets"])
def risk(address: str):
    return _run(engine.risk_score, address)


@app.get("/wallets/{address}/explain", tags=["wallets"])
def explain(address: str):
    return _run(engine.explain_risk, address)


@app.get("/wallets/{address}/suspicious-transactions", tags=["wallets"])
def suspicious(address: str):
    return _run(engine.suspicious_transactions, address)


@app.get("/wallets/{address}/high-risk-interactions", tags=["wallets"])
def high_risk(address: str):
    return _run(engine.high_risk_interactions, address)


@app.get("/wallets/{address}/relationships", tags=["wallets"])
def rels(address: str, limit: int = Query(15, ge=1, le=100)):
    return _run(engine.relationships, address, limit=limit)


@app.get("/wallets/{address}/transactions", tags=["wallets"])
def txs(address: str, limit: int = Query(25, ge=1, le=500), offset: int = Query(0, ge=0)):
    return _run(engine.transaction_history, address, limit=limit, offset=offset)


# The investigator dashboard (static page) is served from /
_ui = Path(__file__).resolve().parent.parent / "ui"
if _ui.exists():
    app.mount("/", StaticFiles(directory=_ui, html=True), name="ui")
