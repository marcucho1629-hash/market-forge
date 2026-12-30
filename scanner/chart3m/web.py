"""Separate, disabled-by-default receiver; never invokes delivery."""
from datetime import datetime, timezone
import hmac, json, os
from fastapi import HTTPException, Request
from . import runtime

def calendar(now):
    from ..calendar import schedule
    return schedule(now.astimezone(runtime.DENVER).date().isoformat())

def install(app, storage, authorize, now_utc, *, session=calendar):
    @app.post("/webhook/chart3m-live")
    async def receive(request:Request):
        if not runtime.enabled():raise HTTPException(404,"Not found")
        received=now_utc()
        secret=os.getenv("MF3M_WEBHOOK_SECRET","")
        if len(secret)<32:raise HTTPException(503,"Receiver not configured")
        # Read bounded request body, with no sensitive fields logged or returned.
        chunks=[]; size=0
        async for chunk in request.stream():
            size+=len(chunk)
            if size>16384:raise HTTPException(413,"Payload too large")
            chunks.append(chunk)
        try:data=json.loads(b"".join(chunks))
        except (ValueError,UnicodeDecodeError):raise HTTPException(422,"Invalid JSON") from None
        if not isinstance(data,dict):raise HTTPException(422,"Invalid payload")
        key=data.pop("secret",None)
        if not isinstance(key,str) or not hmac.compare_digest(key,secret):
            raise HTTPException(401,"Unauthorized")
        from starlette.concurrency import run_in_threadpool
        def persist():
            try:return runtime.ingest(storage(),data,received,session(received),accepted_clock=now_utc)
            except (ValueError,TypeError,KeyError,OverflowError):
                raise HTTPException(422,"Invalid or late closed-bar payload") from None
        return await run_in_threadpool(persist)

    from fastapi import Depends
    @app.get("/scanner/chart3m-live/status",dependencies=[Depends(authorize)])
    def status():
        if not runtime.enabled():raise HTTPException(404,"Not found")
        now=now_utc()
        s=session(now)
        if not s["is_open"]:return {"status":"market_closed","day":s["date"]}
        return runtime.status(storage(),now,s)
