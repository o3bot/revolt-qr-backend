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
import io
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse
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


manager = WsChargeManager(on_return_callback=handle_battery_return)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if SIMULATE_CABINET:
        manager.register_simulated_station("RV-ST01")
    tcp_server = await asyncio.start_server(manager.handle_tcp_client, "0.0.0.0", CABINET_TCP_PORT)
    watcher_task = asyncio.create_task(_buyout_watcher())
    yield
    watcher_task.cancel()
    tcp_server.close()
    await tcp_server.wait_closed()


app = FastAPI(title="RE+Volt QR Checkout & Cabinet Server", lifespan=lifespan)


class ConfirmEjectBody(BaseModel):
    payment_intent_id: str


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
async def prepare_hold(station_id: str):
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
async def simulate_return(station_id: str, slot: str):
    res = manager.simulate_return(station_id, slot.zfill(2))
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error"))
    return res


@app.post("/api/admin/force-eject/{station_id}/{slot}")
async def admin_force_eject(station_id: str, slot: str):
    res = await manager.eject_battery(station_id, slot.zfill(2), force=True)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error"))
    return res


@app.post("/api/admin/pop-all/{station_id}")
async def admin_pop_all(station_id: str):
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
async def admin_restart(station_id: str):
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


@app.get("/admin/export.csv", response_class=PlainTextResponse)
async def export_rentals_csv():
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


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard():
    rows = ""
    for mid, cab in manager.cabinets.items():
        for slot, info in sorted(cab.slots.items()):
            status = "🟢 In Slot (100%)" if info["present"] else "🟠 Rented Out"
            action = (
                f'<button onclick="simReturn(\'{mid}\',\'{slot}\')">Simulate Return (I:66)</button>'
                if not info["present"]
                else f'<button onclick="forceEject(\'{mid}\',\'{slot}\')">Force Eject (I:80)</button>'
            )
            rows += f"<tr><td>{mid}</td><td>Slot {slot}</td><td>{info['battery_id']}</td><td>{status}</td><td>{action}</td></tr>"

    all_rentals = db.list_rentals(limit=30)
    history_rows = "".join(
        f"<tr><td>{r['station_id']}</td><td>{r['battery_id']}</td><td>{r['status']}</td>"
        f"<td>${(r['final_fee_cents'] or 0)/100:.2f}</td>"
        f"<td>{'✅ Captured' if r['stripe_captured'] else (r['stripe_error'] or 'Active Hold')}</td>"
        f"<td><code>{r['stripe_payment_intent_id']}</code></td></tr>"
        for r in all_rentals
    ) or "<tr><td colspan='6'>No rentals recorded in rentals.db yet</td></tr>"

    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8" />
  <title>RE+Volt Operator Dashboard</title>
  <style>
    body {{ font-family: -apple-system, sans-serif; background: #050f0a; color: #f3f8f5; padding: 32px; max-width: 1020px; margin: 0 auto; }}
    h1 span {{ color: #22e56c; }}
    .bar {{ display: flex; gap: 16px; align-items: center; margin-bottom: 20px; }}
    .btn-link {{ background: #22e56c; color: #051c0e; padding: 8px 14px; border-radius: 8px; font-weight: 800; text-decoration: none; font-size: 14px; }}
    table {{ width: 100%; border-collapse: collapse; margin: 14px 0 32px; background: #0c1f15; border-radius: 12px; overflow: hidden; }}
    th, td {{ padding: 12px 14px; border-bottom: 1px solid #1b3d2a; text-align: left; font-size: 14px; }}
    th {{ color: #22e56c; }}
    button {{ background: #22e56c; color: #051c0e; border: none; padding: 6px 12px; border-radius: 6px; font-weight: 700; cursor: pointer; }}
    a {{ color: #22e56c; }}
  </style>
</head>
<body>
  <h1>RE<span>+</span>VOLT Operator Dashboard</h1>
  <div class="bar">
    <a class="btn-link" href="/rent/RV-ST01">Open Mobile Guest Checkout →</a>
    <a class="btn-link" href="/admin/export.csv">⬇ Download Rentals CSV</a>
    <button onclick="popAll('RV-ST01')">⚡ Pop All 8 (I:81)</button>
    <button onclick="restartStation('RV-ST01')">🔄 Restart Station (I:67)</button>
  </div>
  <h3>Live 8-Slot Cabinet Status</h3>
  <table>
    <tr><th>Station</th><th>Slot</th><th>Battery ID</th><th>Status</th><th>Test Action</th></tr>
    {rows}
  </table>
  <h3>Rental History (SQLite — rentals.db)</h3>
  <table>
    <tr><th>Station</th><th>Battery ID</th><th>Status</th><th>Fee</th><th>Stripe</th><th>PaymentIntent</th></tr>
    {history_rows}
  </table>
  <script>
    async function simReturn(mid, slot) {{
      await fetch('/api/simulate-return/' + mid + '/' + slot, {{ method: 'POST' }});
      location.reload();
    }}
    async function forceEject(mid, slot) {{
      await fetch('/api/admin/force-eject/' + mid + '/' + slot, {{ method: 'POST' }});
      location.reload();
    }}
    async function popAll(mid) {{
      if (!confirm('Pop ALL 8 batteries on ' + mid + '?')) return;
      await fetch('/api/admin/pop-all/' + mid, {{ method: 'POST' }});
      location.reload();
    }}
    async function restartStation(mid) {{
      if (!confirm('Remote restart ' + mid + '?')) return;
      await fetch('/api/admin/restart/' + mid, {{ method: 'POST' }});
      alert('Restart command (I:67) sent!');
    }}
  </script>
</body>
</html>"""
