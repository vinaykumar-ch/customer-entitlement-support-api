"""Reference webhook RECEIVER for case.escalated - shows what a subscriber must do:
verify signature (constant time), enforce timestamp tolerance (replay), de-duplicate on webhook-id.
"""
from __future__ import annotations

import json
import os
from collections import OrderedDict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.signing import InvalidSignature, verify

SECRET = os.environ.get("WEBHOOK_SECRET", "whsec_dev_receiver_secret")
app = FastAPI(title="Sample case.escalated webhook receiver")
received: "OrderedDict[str, dict]" = OrderedDict()
rejected: list[dict] = []


@app.post("/webhooks/case-escalated")
async def case_escalated(request: Request):
    raw = await request.body()
    h = request.headers
    try:
        verify(SECRET, h.get("webhook-id", ""), h.get("webhook-timestamp", ""), h.get("webhook-signature", ""), raw)
    except InvalidSignature as e:
        rejected.append({"webhookId": h.get("webhook-id"), "reason": str(e)})
        print(json.dumps({"msg": "webhook rejected", "reason": str(e), "webhookId": h.get("webhook-id")}), flush=True)
        return JSONResponse({"error": str(e)}, status_code=401)
    wid = h["webhook-id"]
    if wid in received:  # at-least-once delivery -> idempotent consumer
        return {"status": "duplicate-ignored"}
    received[wid] = json.loads(raw)
    print(json.dumps({"msg": "webhook accepted, signature valid", "webhookId": wid,
                      "caseId": received[wid]["data"]["caseId"]}), flush=True)
    return {"status": "accepted"}


@app.get("/received")
def list_received():
    return {"received": list(received.values()), "rejected": rejected}


@app.get("/health")
def health():
    return {"status": "ok"}
