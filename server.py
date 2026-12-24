"""
RE+Volt Charging — Production-Ready Stripe QR Checkout & WsCharge Cabinet Server
Features:
  - Tiered pricing: $5 / 30 min, $8 / 1 hr, +$3 / extra hr, $45 buyout after 24h
  - Stripe.js Payment Element (Apple Pay / Google Pay / Card) with $45 refundable hold
  - Persistent SQLite database (rentals.db) surviving server restarts
  - Automatic 24-hour unreturned battery buyout watcher
  - 1-click CSV export (/admin/export.csv) for venue payout reporting
"""

import asyncio
import csv
import html
import io
import math
import os
import secrets
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db
from wscharge_protocol import WsChargeManager

load_dotenv()

STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
STRIPE_PUBLISHABLE_KEY = os.getenv("STRIPE_PUBLISHABLE_KEY", "").strip()
DEPOSIT_HOLD_CENTS = int(os.getenv("DEPOSIT_HOLD_CENTS", "4500"))   # $45.00 refundable hold
FIRST_30MIN_CENTS = int(os.getenv("FIRST_30MIN_CENTS", "500"))      # $5.00 for first 30 min
FIRST_HOUR_CENTS = int(os.getenv("FIRST_HOUR_CENTS", "800"))        # $8.00 for up to 1 hr
EXTRA_HOUR_CENTS = int(os.getenv("EXTRA_HOUR_CENTS", "300"))        # +$3.00 per additional hr
BUYOUT_24H_CENTS = int(os.getenv("BUYOUT_24H_CENTS", "4500"))       # $45.00 if not returned in 24h
CABINET_TCP_PORT = int(os.getenv("CABINET_TCP_PORT", "9000"))
SIMULATE_CABINET = os.getenv("SIMULATE_CABINET", "true").lower() == "true"
ADMIN_USER = os.getenv("ADMIN_USER", "admin").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "revolt2026").strip()
ALLOWED_MACHINES = {m.strip() for m in os.getenv("ALLOWED_MACHINES", "").split(",") if m.strip()}

security = HTTPBasic()
_RATE_BUCKETS: Dict[str, deque] = defaultdict(deque)


def require_admin(creds: HTTPBasicCredentials = Depends(security)):
    ok_u = secrets.compare_digest(creds.username, ADMIN_USER)
    ok_p = secrets.compare_digest(creds.password, ADMIN_PASSWORD)
    if not (ok_u and ok_p):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )
    return creds.username


def check_rate_limit(request: Request, max_per_min: int = 12):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    q = _RATE_BUCKETS[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= max_per_min:
        raise HTTPException(status_code=429, detail="Too many requests, please wait a minute")
    q.append(now)

stripe = None
if STRIPE_SECRET_KEY:
    try:
        import stripe as _stripe
        _stripe.api_key = STRIPE_SECRET_KEY
        stripe = _stripe
    except ImportError:
        pass


def calculate_fee_cents(start_ts: float, end_ts: float) -> int:
    elapsed_sec = max(1.0, end_ts - start_ts)
    if elapsed_sec <= 1800:  # <= 30 min
        return FIRST_30MIN_CENTS
    if elapsed_sec <= 3600:  # 31–60 min
        return FIRST_HOUR_CENTS
    if elapsed_sec >= 86400:  # >= 24 hours -> full buyout
        return BUYOUT_24H_CENTS
    extra_hours = math.ceil((elapsed_sec - 3600) / 3600.0)
    return min(FIRST_HOUR_CENTS + extra_hours * EXTRA_HOUR_CENTS, BUYOUT_24H_CENTS)


def _capture_stripe(pi_id: str, amount_cents: int) -> tuple[bool, str | None]:
    if not stripe or not pi_id or pi_id.startswith("demo_"):
        return False, "Demo mode (no Stripe capture)"
    try:
        stripe.PaymentIntent.capture(pi_id, amount_to_capture=amount_cents)
        return True, None
    except Exception as exc:
        return False, str(exc)


def handle_battery_return(machine_id: str, slot: str, battery_id: str):
    """Called automatically when WsCharge cabinet sends I:66 (Return Power Bank)."""
    rental = db.get_active_rental_by_battery(battery_id)
    if not rental:
        return
    now = time.time()
    fee_cents = calculate_fee_cents(rental["started_at"], now)
    captured, err = _capture_stripe(rental["stripe_payment_intent_id"], fee_cents)
    db.close_rental_record(
        rental_id=rental["rental_id"],
        status="returned",
        returned_at=now,
        returned_slot=slot,
        final_fee_cents=fee_cents,
        stripe_captured=captured,
        stripe_error=err,
    )


async def _buyout_watcher():
    """Every 5 minutes, auto-capture $45 buyout for batteries unreturned after 24 hours."""
    while True:
        try:
            cutoff = time.time() - 86400
            for rental in db.get_overdue_active_rentals(cutoff):
                captured, err = _capture_stripe(rental["stripe_payment_intent_id"], BUYOUT_24H_CENTS)
                db.close_rental_record(
                    rental_id=rental["rental_id"],
                    status="buyout_24h",
                    returned_at=time.time(),
                    returned_slot=None,
                    final_fee_cents=BUYOUT_24H_CENTS,
                    stripe_captured=captured,
                    stripe_error=err,
                )
        except Exception:
            pass
        await asyncio.sleep(300)


manager = WsChargeManager(
    on_return_callback=handle_battery_return,
    allowed_machines=ALLOWED_MACHINES,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if SIMULATE_CABINET:
        manager.register_simulated_station("RV-ST01")
    tcp_server = await asyncio.start_server(
        manager.handle_tcp_client, "0.0.0.0", CABINET_TCP_PORT, reuse_address=True
    )
    watcher_task = asyncio.create_task(_buyout_watcher())
    yield
    watcher_task.cancel()
    tcp_server.close()
    await tcp_server.wait_closed()


app = FastAPI(title="RE+Volt QR Checkout & Cabinet Server", lifespan=lifespan)
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class ConfirmEjectBody(BaseModel):
    payment_intent_id: str


class AddLocationBody(BaseModel):
    machine_id: str
    venue_name: str
    rev_share_pct: float = 0.0


class DispatchLeadBody(BaseModel):
    customer_name: str
    phone: str
    location_text: str
    vehicle: str
    service_type: str = "EV Emergency Boost ($99)"
    notes: str = ""


class DispatchStatusBody(BaseModel):
    status: str


@app.get("/", response_class=HTMLResponse)
async def root():
    return '<meta http-equiv="refresh" content="0; url=/rent/RV-ST01" />'


@app.get("/rent/{station_id}", response_class=HTMLResponse)
async def mobile_checkout_page(station_id: str):
    cab = manager.cabinets.get(station_id)
    avail_count = len(cab.available_slots()) if cab else 0
    is_test = STRIPE_SECRET_KEY.startswith("sk_test_")
    mode_badge = "STRIPE TEST MODE" if (stripe and is_test) else ("LIVE STRIPE" if stripe else "DEMO MODE")
    p30 = f"${FIRST_30MIN_CENTS / 100:.2f}"
    p1h = f"${FIRST_HOUR_CENTS / 100:.2f}"
    p_ext = f"${EXTRA_HOUR_CENTS / 100:.2f}"
    hold = f"${DEPOSIT_HOLD_CENTS / 100:.2f}"
    buyout = f"${BUYOUT_24H_CENTS / 100:.2f}"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>RE+Volt — Rent a Battery ({station_id})</title>
  <script src="https://js.stripe.com/v3/"></script>
  <style>
    body {{
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #050f0a; color: #f3f8f5; display: flex; justify-content: center;
      min-height: 100vh; padding: 24px 16px;
    }}
    .card {{
      width: 100%; max-width: 430px; background: #0c1f15; border: 1px solid #1b3d2a;
      border-radius: 22px; padding: 28px 24px; height: fit-content;
      box-shadow: 0 24px 60px rgba(0,0,0,0.6);
    }}
    .brand {{ font-size: 28px; font-weight: 900; letter-spacing: 0.04em; text-align: center; margin-bottom: 6px; }}
    .brand span {{ color: #22e56c; }}
    .badge {{
      display: block; width: fit-content; margin: 0 auto 18px; font-size: 11px; font-weight: 800;
      padding: 5px 12px; border-radius: 999px; background: rgba(34,229,108,0.16); color: #22e56c;
      border: 1px solid rgba(34,229,108,0.4); letter-spacing: 0.06em;
    }}
    .status {{
      background: #07140d; border: 1px solid #1b3d2a; border-radius: 14px; padding: 14px 16px;
      display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px;
    }}
    .status strong {{ color: #22e56c; font-size: 18px; }}
    .pricing {{
      background: #07140d; border: 1px solid #1b3d2a; border-radius: 14px; padding: 14px 16px;
      margin-bottom: 18px; font-size: 14px; color: #9eb5a7;
    }}
    .pricing div {{ display: flex; justify-content: space-between; margin-bottom: 6px; }}
    .pricing div:last-child {{ margin-bottom: 0; }}
    .pricing b {{ color: #f3f8f5; }}
    #payment-element {{
      background: #07140d; border: 1px solid #1b3d2a; border-radius: 14px;
      padding: 14px; margin-bottom: 16px;
    }}
    button {{
      width: 100%; padding: 16px; border: none; border-radius: 12px; font-size: 16px; font-weight: 800;
      background: #22e56c; color: #051c0e; cursor: pointer; box-shadow: 0 0 24px rgba(34,229,108,0.28);
    }}
    button:disabled {{ opacity: 0.5; cursor: not-allowed; }}
    #result {{
      margin-top: 16px; padding: 14px; border-radius: 12px; font-size: 14px; display: none;
      background: rgba(34,229,108,0.12); border: 1px solid rgba(34,229,108,0.45);
    }}
    .foot {{ text-align: center; margin-top: 18px; font-size: 12px; color: #7e9688; }}
    .foot a {{ color: #22e56c; text-decoration: none; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="brand">RE<span>+</span>VOLT</div>
    <div class="badge">{mode_badge}</div>
    <div class="status">
      <span>Station <b>{station_id}</b></span>
      <strong>{avail_count} / 8 Ready</strong>
    </div>
    <div class="pricing">
      <div><span>First 30 Minutes</span><b>{p30}</b></div>
      <div><span>Up to 1 Hour</span><b>{p1h}</b></div>
      <div><span>Each Additional Hour</span><b>+{p_ext} / hr</b></div>
      <div><span>Not Returned in 24h</span><b>{buyout} buyout</b></div>
      <div><span>Refundable Hold</span><b>{hold}</b></div>
    </div>

    <div id="payment-element">Loading Stripe Checkout...</div>

    <button id="payBtn" disabled onclick="authorizeAndUnlock()">
      ⚡ Authorize {hold} Hold &amp; Unlock Battery
    </button>
    <div id="result"></div>
    <div class="foot">
      Built-in iPhone &amp; USB-C cables • Return to any RE+Volt station<br/>
      24/7 Support: chargingrevolt@gmail.com • <a href="/admin">Operator Dashboard</a>
    </div>
  </div>

  <script>
    const publishableKey = "{STRIPE_PUBLISHABLE_KEY}";
    const stationId = "{station_id}";
    let stripeClient = null;
    let elements = null;

    async function initCheckout() {{
      const payBtn = document.getElementById('payBtn');
      const r = await fetch('/api/prepare-hold/' + stationId, {{ method: 'POST' }});
      const data = await r.json();
      if (!data.ok) {{
        document.getElementById('payment-element').textContent = data.detail || 'Station unavailable';
        return;
      }}
      stripeClient = Stripe(publishableKey);
      elements = stripeClient.elements({{
        clientSecret: data.client_secret,
        appearance: {{
          theme: 'night',
          variables: {{ colorPrimary: '#22e56c', colorBackground: '#07140d', colorText: '#f3f8f5' }}
        }}
      }});
      const paymentElement = elements.create('payment');
      paymentElement.mount('#payment-element');
      payBtn.disabled = false;
    }}

    async function authorizeAndUnlock() {{
      const payBtn = document.getElementById('payBtn');
      const resBox = document.getElementById('result');
      payBtn.disabled = true;
      payBtn.textContent = 'Authorizing hold...';
      resBox.style.display = 'none';

      const {{ error, paymentIntent }} = await stripeClient.confirmPayment({{
        elements,
        redirect: 'if_required'
      }});

      if (error) {{
        resBox.style.display = 'block';
        resBox.innerHTML = '<b>Payment Error:</b> ' + error.message;
        payBtn.disabled = false;
        payBtn.textContent = '⚡ Authorize {hold} Hold & Unlock Battery';
        return;
      }}

      payBtn.textContent = 'Unlocking battery...';
      const r = await fetch('/api/confirm-eject/' + stationId, {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ payment_intent_id: paymentIntent.id }})
      }});
      const ejectData = await r.json();
      resBox.style.display = 'block';
      if (ejectData.ok) {{
        resBox.innerHTML = '<b>⚡ Battery Ejected!</b><br/>Hold authorized (<code>' +
          paymentIntent.id + '</code>).<br/>Grab <b>' + ejectData.battery_id +
          '</b> from <b>Slot ' + ejectData.slot + '</b>.<br/><br/><a href="/admin" style="color:#22e56c;font-weight:700;">Open Operator Dashboard →</a>';
        payBtn.textContent = 'Unlocked!';
      }} else {{
        resBox.innerHTML = '<b>Eject Error:</b> ' + (ejectData.detail || 'Could not eject');
        payBtn.disabled = false;
      }}
    }}

    initCheckout();
  </script>
</body>
</html>"""


@app.post("/api/prepare-hold/{station_id}")
async def prepare_hold(station_id: str, request: Request):
    check_rate_limit(request, max_per_min=12)
    cab = manager.cabinets.get(station_id)
    if not cab or not cab.pick_best_slot(min_level=80):
        raise HTTPException(status_code=409, detail="No charged batteries available")
    if not stripe:
        raise HTTPException(status_code=500, detail="Stripe keys not configured in .env")

    pi = stripe.PaymentIntent.create(
        amount=DEPOSIT_HOLD_CENTS,
        currency="usd",
        capture_method="manual",
        automatic_payment_methods={"enabled": True},
        description=f"RE+Volt battery rental hold ({station_id})",
        metadata={"station_id": station_id},
    )
    return {"ok": True, "client_secret": pi.client_secret, "payment_intent_id": pi.id}


@app.post("/api/confirm-eject/{station_id}")
async def confirm_eject(station_id: str, body: ConfirmEjectBody):
    cab = manager.cabinets.get(station_id)
    if not cab:
        raise HTTPException(status_code=404, detail="Station not found")

    if stripe:
        pi = stripe.PaymentIntent.retrieve(body.payment_intent_id)
        if pi.status != "requires_capture":
            raise HTTPException(status_code=402, detail=f"Hold not authorized (status={pi.status})")

    best = cab.pick_best_slot(min_level=80)
    if not best:
        raise HTTPException(status_code=409, detail="No charged batteries available")

    eject = await manager.eject_battery(station_id, best["slot"], force=False)
    if not eject.get("ok"):
        raise HTTPException(status_code=502, detail=eject.get("error", "Eject failed"))

    rental = {
        "rental_id": uuid.uuid4().hex[:8],
        "station_id": station_id,
        "slot": best["slot"],
        "battery_id": eject["battery_id"],
        "started_at": time.time(),
        "deposit_hold_cents": DEPOSIT_HOLD_CENTS,
        "stripe_payment_intent_id": body.payment_intent_id,
        "status": "active",
    }
    db.create_rental_record(rental)
    return {"ok": True, **rental, "wscharge_cmd": eject["command"]}


@app.post("/api/simulate-return/{station_id}/{slot}")
async def simulate_return(station_id: str, slot: str, _=Depends(require_admin)):
    res = manager.simulate_return(station_id, slot.zfill(2))
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error"))
    return res


@app.post("/api/admin/force-eject/{station_id}/{slot}")
async def admin_force_eject(station_id: str, slot: str, _=Depends(require_admin)):
    res = await manager.eject_battery(station_id, slot.zfill(2), force=True)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error"))
    return res


@app.post("/api/admin/pop-all/{station_id}")
async def admin_pop_all(station_id: str, _=Depends(require_admin)):
    cab = manager.cabinets.get(station_id)
    if not cab:
        raise HTTPException(status_code=404, detail="Station not found")
    cmd = {"I": 81, "E": station_id}
    if cab.simulated:
        for s in cab.slots.values():
            s["present"] = False
        return {"ok": True, "simulated": True, "command": cmd}
    sent = await manager.send_command(station_id, cmd)
    if not sent:
        raise HTTPException(status_code=502, detail="Station offline")
    return {"ok": True, "command": cmd}


@app.post("/api/admin/restart/{station_id}")
async def admin_restart(station_id: str, _=Depends(require_admin)):
    cab = manager.cabinets.get(station_id)
    if not cab:
        raise HTTPException(status_code=404, detail="Station not found")
    cmd = {"I": 67, "E": station_id}
    if cab.simulated:
        return {"ok": True, "simulated": True, "command": cmd}
    sent = await manager.send_command(station_id, cmd)
    if not sent:
        raise HTTPException(status_code=502, detail="Station offline")
    return {"ok": True, "command": cmd}


@app.post("/api/admin/refresh/{station_id}")
async def admin_refresh(station_id: str, _=Depends(require_admin)):
    cab = manager.cabinets.get(station_id)
    if not cab:
        raise HTTPException(status_code=404, detail="Station not found")
    if cab.simulated:
        return {"ok": True, "simulated": True}
    sent = await manager.send_binary(station_id, 0x64, b"")
    if not sent:
        raise HTTPException(status_code=502, detail="Station offline")
    return {"ok": True}


@app.get("/admin/export.csv", response_class=PlainTextResponse)
async def export_rentals_csv(_=Depends(require_admin)):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "rental_id", "station_id", "slot", "battery_id", "status",
        "started_at", "returned_at", "final_fee_usd", "stripe_captured", "stripe_payment_intent_id"
    ])
    for r in db.list_rentals(limit=5000):
        writer.writerow([
            r["rental_id"],
            r["station_id"],
            r["slot"],
            r["battery_id"],
            r["status"],
            datetime.fromtimestamp(r["started_at"]).isoformat() if r["started_at"] else "",
            datetime.fromtimestamp(r["returned_at"]).isoformat() if r["returned_at"] else "",
            f"{(r['final_fee_cents'] or 0) / 100:.2f}",
            bool(r["stripe_captured"]),
            r["stripe_payment_intent_id"],
        ])
    return PlainTextResponse(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=revolt-rentals-export.csv"},
    )


@app.post("/api/admin/locations")
async def admin_add_location(body: AddLocationBody, _=Depends(require_admin)):
    mid = body.machine_id.strip()
    if not mid or not body.venue_name.strip():
        raise HTTPException(status_code=400, detail="Machine ID and Venue Name are required")
    db.upsert_location(mid, body.venue_name, body.rev_share_pct)
    if mid not in manager.cabinets:
        cab = manager.register_simulated_station(mid)
        cab.simulated = False
        cab.online = False
        for s in cab.slots.values():
            s["present"] = False
            s["level"] = 0
            s["battery_id"] = ""
    return {"ok": True, "machine_id": mid, "venue_name": body.venue_name}


@app.post("/api/admin/locations/{machine_id}/toggle")
async def admin_toggle_location(machine_id: str, _=Depends(require_admin)):
    new_val = db.toggle_location_enabled(machine_id)
    return {"ok": True, "machine_id": machine_id, "enabled": bool(new_val)}


@app.post("/api/dispatch/leads")
async def create_dispatch_lead_api(body: DispatchLeadBody, request: Request):
    check_rate_limit(request, max_per_min=8)
    lead = {
        "lead_id": uuid.uuid4().hex[:8],
        "created_at": time.time(),
        "customer_name": body.customer_name.strip(),
        "phone": body.phone.strip(),
        "location_text": body.location_text.strip(),
        "vehicle": body.vehicle.strip(),
        "service_type": body.service_type.strip(),
        "notes": body.notes.strip(),
    }
    db.create_dispatch_lead(lead)
    return {"ok": True, **lead}


@app.post("/api/dispatch/leads/{lead_id}/status")
async def update_dispatch_status_api(lead_id: str, body: DispatchStatusBody, _=Depends(require_admin)):
    if body.status not in {"new", "en_route", "completed", "cancelled"}:
        raise HTTPException(status_code=400, detail="Invalid status")
    db.update_dispatch_status(lead_id, body.status)
    return {"ok": True, "lead_id": lead_id, "status": body.status}


@app.get("/api/status")
async def api_status():
    now = time.time()
    return {
        "stations": {
            mid: {
                "online": cab.online,
                "simulated": cab.simulated,
                "seconds_ago": int(max(0, now - cab.last_seen)),
                "ready_batteries": len(cab.available_slots(60)),
            }
            for mid, cab in manager.cabinets.items()
        }
    }


@app.get("/fliers", response_class=HTMLResponse)
async def fliers_gallery():
    posters = [
        ("Houston VIP Luxury Glass", "poster-vip-luxury-QR.jpg"),
        ("Bold 1% → 100% Streetwear", "poster-streetwear-100pct-QR.jpg"),
        ("Neon Club Dark", "poster-1-neon-club-QR.jpg"),
    ]
    cards = "".join(
        f"""<div class="card">
          <img src="/static/posters/{fn}" alt="{title}" />
          <div class="meta">
            <strong>{title}</strong>
            <div class="btns">
              <a href="/static/posters/{fn}" target="_blank">Full Screen</a>
              <a href="/static/posters/{fn}" download="{fn}">⬇ Download</a>
            </div>
          </div>
        </div>"""
        for title, fn in posters
    )
    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>RE+Volt QR Fliers &amp; Screen Displays</title>
  <style>
    body {{ font-family: -apple-system, sans-serif; background: #050f0a; color: #f3f8f5; padding: 24px; max-width: 1120px; margin: 0 auto; }}
    .top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 22px; }}
    h1 span {{ color: #22e56c; }}
    .back {{ background: #163323; color: #22e56c; padding: 8px 14px; border-radius: 8px; text-decoration: none; font-weight: 700; font-size: 13px; }}
    .grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 20px; }}
    .card {{ background: #0c1f15; border: 1px solid #1b3d2a; border-radius: 16px; overflow: hidden; }}
    .card img {{ width: 100%; display: block; }}
    .meta {{ padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; }}
    .btns {{ display: flex; gap: 8px; }}
    .btns a {{ flex: 1; text-align: center; background: #22e56c; color: #051c0e; padding: 8px; border-radius: 8px; font-weight: 800; text-decoration: none; font-size: 13px; }}
    @media (max-width: 780px) {{ .grid {{ grid-template-columns: 1fr; }} }}
  </style>
</head>
<body>
  <div class="top">
    <h1>RE<span>+</span>VOLT QR Fliers (1080×1920)</h1>
    <a class="back" href="/admin">← Back to Fleet Dashboard</a>
  </div>
  <div class="grid">{cards}</div>
</body>
</html>"""


@app.get("/roadside-request", response_class=HTMLResponse)
async def roadside_request_page():
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>RE+Volt Roadside — Request Mobile EV Charge or Jump-Start</title>
  <style>
    body { margin: 0; font-family: -apple-system, sans-serif; background: #050f0a; color: #f3f8f5; display: flex; justify-content: center; padding: 24px 16px; min-height: 100vh; }
    .card { width: 100%; max-width: 460px; background: #0c1f15; border: 1px solid #1b3d2a; border-radius: 22px; padding: 28px 24px; height: fit-content; }
    h1 { text-align: center; margin: 0 0 6px; font-size: 26px; } h1 span { color: #22e56c; }
    p.sub { text-align: center; color: #9eb5a7; font-size: 14px; margin: 0 0 22px; }
    label { display: block; font-size: 12px; font-weight: 700; color: #9eb5a7; margin: 12px 0 5px; text-transform: uppercase; }
    input, select, textarea { width: 100%; box-sizing: border-box; background: #07140d; border: 1px solid #1b3d2a; color: #f3f8f5; padding: 12px; border-radius: 10px; font-size: 15px; }
    button { width: 100%; margin-top: 20px; padding: 15px; border: none; border-radius: 12px; background: #22e56c; color: #051c0e; font-size: 16px; font-weight: 900; cursor: pointer; }
    #ok { display: none; margin-top: 16px; padding: 14px; border-radius: 12px; background: rgba(34,229,108,0.14); border: 1px solid #22e56c; font-size: 14px; }
  </style>
</head>
<body>
  <div class="card">
    <h1>RE<span>+</span>VOLT ROADSIDE</h1>
    <p class="sub">Houston Mobile EV Emergency Charge &amp; 12V Jump-Starts</p>
    <form id="f" onsubmit="submitLead(event)">
      <label>Your Name</label><input id="name" required placeholder="e.g. Alex Rivera" />
      <label>Phone Number (for ETA text/call)</label><input id="phone" required placeholder="(832) 555-0199" />
      <label>Location / Address / Parking Garage</label><input id="loc" required placeholder="e.g. Bombshells I-45 parking lot, Row B" />
      <label>Vehicle Make &amp; Model</label><input id="veh" required placeholder="e.g. Tesla Model 3 / Ford F-150" />
      <label>Service Needed</label>
      <select id="svc">
        <option>EV Emergency Boost ($99 — 15-25 mi range)</option>
        <option>12V Car Battery Jump-Start ($65)</option>
        <option>Late-Night Venue Lot Priority Rescue (+$25)</option>
      </select>
      <label>Notes (Optional)</label><textarea id="notes" rows="2" placeholder="Color of car, gate code, floor level..."></textarea>
      <button type="submit" id="btn">⚡ Request Mobile Rescue</button>
    </form>
    <div id="ok"></div>
  </div>
  <script>
    async function submitLead(e) {
      e.preventDefault();
      const btn = document.getElementById('btn');
      btn.disabled = true; btn.textContent = 'Sending to Dispatch...';
      const r = await fetch('/api/dispatch/leads', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          customer_name: document.getElementById('name').value,
          phone: document.getElementById('phone').value,
          location_text: document.getElementById('loc').value,
          vehicle: document.getElementById('veh').value,
          service_type: document.getElementById('svc').value,
          notes: document.getElementById('notes').value
        })
      });
      const d = await r.json();
      const ok = document.getElementById('ok');
      ok.style.display = 'block';
      ok.innerHTML = '<b>⚡ Dispatch Received!</b> (Ticket #' + d.lead_id + ')<br/>Our Houston RE+Volt driver has your location and will call/text you shortly with an ETA.';
      btn.textContent = 'Request Sent ✓';
    }
  </script>
</body>
</html>"""


@app.get("/dispatch", response_class=HTMLResponse)
async def dispatch_dashboard(_=Depends(require_admin)):
    leads = db.list_dispatch_leads(limit=100)
    new_cnt = sum(1 for l in leads if l["status"] == "new")
    en_cnt = sum(1 for l in leads if l["status"] == "en_route")
    done_cnt = sum(1 for l in leads if l["status"] == "completed")

    cards = ""
    for l in leads:
        ts = datetime.fromtimestamp(l["created_at"]).strftime("%m/%d %I:%M%p")
        maps_q = l["location_text"].replace(" ", "+")
        badge_col = {"new": "#22e56c", "en_route": "#fbbf24", "completed": "#60a5fa", "cancelled": "#ef4444"}.get(l["status"], "#9eb5a7")
        cname = html.escape(l["customer_name"])
        cphone = html.escape(l["phone"])
        cloc = html.escape(l["location_text"])
        cveh = html.escape(l["vehicle"])
        csvc = html.escape(l["service_type"])
        cnotes = html.escape(l.get("notes", ""))
        cards += f"""
        <div class="lead-card">
          <div class="lead-top">
            <div><strong style="font-size:17px">{cname}</strong> <span class="muted">• {ts}</span></div>
            <span class="pill" style="color:{badge_col};border:1px solid {badge_col}">{l['status'].upper()}</span>
          </div>
          <div class="lead-info">
            <div><b>Service:</b> {csvc}</div>
            <div><b>Vehicle:</b> {cveh}</div>
            <div><b>Location:</b> {cloc}</div>
            <div><b>Phone:</b> <a href="tel:{cphone}">{cphone}</a></div>
            {f"<div><b>Notes:</b> {cnotes}</div>" if cnotes else ""}
          </div>
          <div class="actions">
            <a class="sm-link" href="tel:{cphone}">📞 Call</a>
            <a class="sm-link" href="https://maps.google.com/?q={maps_q}" target="_blank">📍 Google Maps</a>
            <button class="sm" onclick="setStatus('{l['lead_id']}','en_route')">🚗 En Route</button>
            <button class="sm" onclick="setStatus('{l['lead_id']}','completed')">✅ Completed</button>
            <button class="sm" onclick="setStatus('{l['lead_id']}','cancelled')">✕ Cancel</button>
          </div>
        </div>"""
    if not cards:
        cards = '<div class="lead-card"><span class="muted">No roadside EV leads yet. Share <code>/roadside-request</code> to receive live leads!</span></div>'

    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta http-equiv="refresh" content="15" />
  <title>RE+Volt Roadside EV Dispatch</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ font-family: -apple-system, sans-serif; background: #050f0a; color: #f3f8f5; padding: 24px; max-width: 1040px; margin: 0 auto; }}
    .top {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }}
    h1 {{ margin: 0; font-size: 24px; }} h1 span {{ color: #22e56c; }}
    .kpis {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; margin-bottom: 22px; }}
    .kpi {{ background: #0c1f15; border: 1px solid #1b3d2a; border-radius: 14px; padding: 16px; }}
    .kpi small {{ color: #8fa899; font-size: 12px; text-transform: uppercase; }}
    .kpi strong {{ display: block; font-size: 26px; color: #22e56c; margin-top: 4px; }}
    .btn-primary {{ background: #22e56c; color: #051c0e; padding: 9px 14px; border-radius: 9px; font-weight: 800; text-decoration: none; font-size: 13px; border: none; cursor: pointer; }}
    .lead-card {{ background: #0c1f15; border: 1px solid #1b3d2a; border-radius: 16px; padding: 18px; margin-bottom: 14px; }}
    .lead-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
    .lead-info {{ font-size: 14px; color: #c7d9ce; display: grid; gap: 4px; margin-bottom: 14px; }}
    .lead-info a {{ color: #22e56c; }}
    .pill {{ font-size: 11px; padding: 3px 10px; border-radius: 999px; font-weight: 800; }}
    .actions {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    button.sm, .sm-link {{ background: #163323; color: #f3f8f5; border: 1px solid #24543a; padding: 7px 11px; border-radius: 8px; font-size: 12px; font-weight: 700; cursor: pointer; text-decoration: none; }}
    button.sm:hover, .sm-link:hover {{ border-color: #22e56c; color: #22e56c; }}
    .muted {{ color: #7e9688; font-size: 13px; }}
  </style>
</head>
<body>
  <div class="top">
    <h1>RE<span>+</span>VOLT Roadside EV Dispatch</h1>
    <div style="display:flex;gap:10px;flex-wrap:wrap;">
      <a class="btn-primary" href="/roadside-request" target="_blank">+ Customer Request Form</a>
      <a class="btn-primary" href="/admin">← Fleet Dashboard</a>
    </div>
  </div>
  <div class="kpis">
    <div class="kpi"><small>New Leads</small><strong>{new_cnt}</strong></div>
    <div class="kpi"><small>En Route</small><strong>{en_cnt}</strong></div>
    <div class="kpi"><small>Completed</small><strong>{done_cnt}</strong></div>
  </div>
  {cards}
  <script>
    async function setStatus(id, st) {{
      await fetch('/api/dispatch/leads/' + id + '/status', {{
        method: 'POST', headers: {{'Content-Type':'application/json'}},
        body: JSON.stringify({{ status: st }})
      }});
      location.reload();
    }}
  </script>
</body>
</html>"""


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(loc_filter: str = "all", _=Depends(require_admin)):
    all_rentals = db.list_rentals(limit=500)
    locations = db.list_locations()
    for mid in locations:
        if mid not in manager.cabinets:
            cab = manager.register_simulated_station(mid)
            cab.simulated = False
            cab.online = False
            for s in cab.slots.values():
                s["present"] = False
                s["level"] = 0
                s["battery_id"] = ""
    online_count = sum(1 for c in manager.cabinets.values() if c.online)
    ready_bats = sum(len(c.available_slots(60)) for c in manager.cabinets.values())
    active_count = sum(1 for r in all_rentals if r["status"] == "active")
    total_rev = sum((r["final_fee_cents"] or 0) for r in all_rentals if r["stripe_captured"]) / 100.0

    station_cards = ""
    now_ts = time.time()
    filter_pills = f'<a class="sm-link" style="{"border-color:#22e56c;color:#22e56c;" if loc_filter=="all" else ""}" href="/admin">All Locations ({len(manager.cabinets)})</a>'
    for fmid in manager.cabinets:
        floc = locations.get(fmid)
        fname = floc["venue_name"] if floc else fmid
        active_css = "border-color:#22e56c;color:#22e56c;" if loc_filter == fmid else ""
        filter_pills += f' <a class="sm-link" style="{active_css}" href="/admin?loc_filter={fmid}">{fname}</a>'

    for mid, cab in manager.cabinets.items():
        if loc_filter != "all" and mid != loc_filter:
            continue
        ago = int(max(0, now_ts - cab.last_seen))
        ago_str = f"{ago}s ago" if ago < 60 else f"{ago // 60}m ago"
        is_online = cab.online and (cab.simulated or ago < 120)
        tag = "SIM" if cab.simulated else (f"ONLINE • {ago_str}" if is_online else f"OFFLINE • {ago_str}")
        dot = "#22e56c" if is_online else "#ef4444"
        loc = locations.get(mid)
        is_enabled = True if not loc else bool(loc.get("enabled", 1))
        toggle_lbl = "Active ✓" if is_enabled else "Paused"
        slots_html = ""
        for slot, info in sorted(cab.slots.items()):
            lvl = info["level"] if info["present"] else 0
            bat_lbl = info["battery_id"][-6:] if info["battery_id"] else "Empty"
            btn = (
                f'<button class="sm" onclick="forceEject(\'{mid}\',\'{slot}\')">Eject</button>'
                if info["present"]
                else (
                    f'<button class="sm warn" onclick="simReturn(\'{mid}\',\'{slot}\')">Return</button>'
                    if cab.simulated else '<span class="muted">Out</span>'
                )
            )
            slots_html += f"""
            <div class="slot {'in' if info['present'] else 'out'}">
              <div class="slot-top"><b>S{slot}</b><span>{lvl}%</span></div>
              <div class="bat-id">{bat_lbl}</div>
              {btn}
            </div>"""

        title_html = (
            f'<strong style="font-size:17px">{html.escape(loc["venue_name"])}</strong> '
            f'<span class="muted">({html.escape(mid)} • {loc["rev_share_pct"]:g}% rev)</span>'
            if loc else f'<strong style="font-size:17px">{html.escape(mid)}</strong>'
        )
        ready_c = len(cab.available_slots(60))
        open_attr = "open" if len(manager.cabinets) == 1 else ""
        station_cards += f"""
        <details class="station-card" {open_attr} style="{'opacity:0.55;' if not is_enabled else ''}">
          <summary class="station-head" style="cursor:pointer;list-style:none;">
            <div>
              <span class="dot" style="background:{dot}"></span>
              {title_html}
              <span class="pill">{ready_c}/8 Ready</span>
              <span class="pill">{tag}</span>
            </div>
            <div class="actions" onclick="event.stopPropagation();">
              <button class="sm" onclick="toggleLoc('{mid}')">{toggle_lbl}</button>
              <a class="sm-link" href="/rent/{mid}" target="_blank">QR Page</a>
              <button class="sm" onclick="refreshCab('{mid}')">↻ Refresh</button>
              <button class="sm" onclick="popAll('{mid}')">Pop All</button>
              <button class="sm" onclick="restartStation('{mid}')">Restart</button>
            </div>
          </summary>
          <div class="slot-grid" style="margin-top:14px;">{slots_html}</div>
        </details>"""

    filtered_rentals = [
        r for r in all_rentals
        if loc_filter == "all" or r["station_id"] == loc_filter
    ]
    history_rows = "".join(
        f"<tr>"
        f"<td>{datetime.fromtimestamp(r['started_at']).strftime('%m/%d %I:%M%p')}</td>"
        f"<td><b>{html.escape(locations[r['station_id']]['venue_name']) if r['station_id'] in locations else html.escape(r['station_id'])}</b></td>"
        f"<td><code>{html.escape(r['battery_id'])}</code></td>"
        f"<td>{html.escape(r['status'])}</td>"
        f"<td><b>${(r['final_fee_cents'] or 0)/100:.2f}</b></td>"
        f"<td>{'✅' if r['stripe_captured'] else '⏳'}</td>"
        f"</tr>"
        for r in filtered_rentals[:20]
    ) or "<tr><td colspan='6' class='muted'>No rentals yet</td></tr>"

    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>RE+Volt Fleet Dashboard</title>
  <meta http-equiv="refresh" content="15" />
  <style>
    * {{ box-sizing: border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #050f0a; color: #f3f8f5; padding: 24px; max-width: 1080px; margin: 0 auto; }}
    .top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 22px; flex-wrap: wrap; gap: 12px; }}
    h1 {{ margin: 0; font-size: 24px; }} h1 span {{ color: #22e56c; }}
    .kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-bottom: 24px; }}
    .kpi {{ background: #0c1f15; border: 1px solid #1b3d2a; border-radius: 14px; padding: 16px; }}
    .kpi small {{ color: #8fa899; font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; }}
    .kpi strong {{ display: block; font-size: 26px; color: #22e56c; margin-top: 4px; }}
    .station-card {{ background: #0c1f15; border: 1px solid #1b3d2a; border-radius: 16px; padding: 18px; margin-bottom: 20px; }}
    .station-head {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }}
    .dot {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }}
    .pill {{ font-size: 11px; background: rgba(34,229,108,0.16); color: #22e56c; padding: 3px 8px; border-radius: 999px; margin-left: 8px; font-weight: 700; }}
    .actions {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    .slot-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }}
    .slot {{ background: #07140d; border: 1px solid #1b3d2a; border-radius: 12px; padding: 12px; display: flex; flex-direction: column; gap: 6px; }}
    .slot.out {{ border-color: #6b4c14; opacity: 0.85; }}
    .slot-top {{ display: flex; justify-content: space-between; font-size: 13px; color: #22e56c; }}
    .bat-id {{ font-size: 12px; color: #9eb5a7; font-family: monospace; }}
    button.sm, .sm-link {{ background: #163323; color: #f3f8f5; border: 1px solid #24543a; padding: 6px 10px; border-radius: 8px; font-size: 12px; font-weight: 700; cursor: pointer; text-decoration: none; }}
    button.sm:hover, .sm-link:hover {{ border-color: #22e56c; color: #22e56c; }}
    button.warn {{ background: #3b2a0c; border-color: #d97706; color: #fbbf24; }}
    .btn-primary {{ background: #22e56c; color: #051c0e; padding: 9px 14px; border-radius: 9px; font-weight: 800; text-decoration: none; font-size: 13px; }}
    table {{ width: 100%; border-collapse: collapse; background: #0c1f15; border: 1px solid #1b3d2a; border-radius: 14px; overflow: hidden; }}
    th, td {{ padding: 10px 14px; border-bottom: 1px solid #153122; text-align: left; font-size: 13px; }}
    th {{ color: #8fa899; font-weight: 700; text-transform: uppercase; font-size: 11px; }}
    .muted {{ color: #7e9688; font-size: 12px; }}
    @media (max-width: 720px) {{ .kpis, .slot-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
  </style>
</head>
<body>
  <div class="top">
    <h1>RE<span>+</span>VOLT Fleet Dashboard</h1>
    <div style="display:flex;gap:10px;flex-wrap:wrap;">
      <button class="btn-primary" style="border:none;cursor:pointer;" onclick="addLocation()">+ Add Location</button>
      <a class="btn-primary" href="/dispatch">🚗 EV Dispatch</a>
      <a class="btn-primary" href="/fliers">🖼️ QR Fliers</a>
      <a class="btn-primary" href="/admin/export.csv">⬇ Export CSV</a>
    </div>
  </div>
  <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px;">{filter_pills}</div>
  <div class="kpis">
    <div class="kpi"><small>Stations Online</small><strong>{online_count} / {len(manager.cabinets)}</strong></div>
    <div class="kpi"><small>Batteries Ready</small><strong>{ready_bats}</strong></div>
    <div class="kpi"><small>Active Rentals</small><strong>{active_count}</strong></div>
    <div class="kpi"><small>Captured Revenue</small><strong>${total_rev:.2f}</strong></div>
  </div>
  {station_cards}
  <h3 style="margin: 22px 0 10px; font-size: 15px; color: #9eb5a7;">Recent Rentals</h3>
  <table>
    <tr><th>Time</th><th>Location</th><th>Battery</th><th>Status</th><th>Fee</th><th>Paid</th></tr>
    {history_rows}
  </table>
  <script>
    async function simReturn(mid, slot) {{ await fetch('/api/simulate-return/' + mid + '/' + slot, {{ method: 'POST' }}); location.reload(); }}
    async function forceEject(mid, slot) {{ await fetch('/api/admin/force-eject/' + mid + '/' + slot, {{ method: 'POST' }}); location.reload(); }}
    async function refreshCab(mid) {{ await fetch('/api/admin/refresh/' + mid, {{ method: 'POST' }}); setTimeout(() => location.reload(), 800); }}
    async function popAll(mid) {{ if (confirm('Pop ALL 8 batteries on ' + mid + '?')) {{ await fetch('/api/admin/pop-all/' + mid, {{ method: 'POST' }}); location.reload(); }} }}
    async function restartStation(mid) {{ if (confirm('Remote restart ' + mid + '?')) {{ await fetch('/api/admin/restart/' + mid, {{ method: 'POST' }}); alert('Restart sent!'); }} }}
    async function toggleLoc(mid) {{ await fetch('/api/admin/locations/' + mid + '/toggle', {{ method: 'POST' }}); location.reload(); }}
    async function addLocation() {{
      const machine_id = prompt('Enter Station Machine ID (e.g. WSHP161794793700):');
      if (!machine_id) return;
      const venue_name = prompt('Enter Venue Name (e.g. Bombshells, Fabians, EoS):');
      if (!venue_name) return;
      const rev = prompt('Venue Revenue Share % (enter 0 if none):', '0') || '0';
      await fetch('/api/admin/locations', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ machine_id, venue_name, rev_share_pct: parseFloat(rev) || 0 }})
      }});
      location.reload();
    }}
  </script>
</body>
</html>"""
