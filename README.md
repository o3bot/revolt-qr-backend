# RE+Volt — Stripe QR Checkout & WsCharge Cabinet Server

Your own self-hosted QR payment backend for your 8-slot WsCharge station — **$0/month platform fees**.

## Quick Start (Test Locally in 30 Seconds)
```bash
cd "/Volumes/AI STUDIO 500GB/AGENTS/RE+Volt/07-qr-stripe-backend"
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn server:app --host 0.0.0.0 --port 8000 --reload
```

Then open in your browser:
- **Mobile Guest Checkout:** `http://localhost:8000/rent/RV-ST01`
- **Operator Dashboard (8 Slots + Simulate Return):** `http://localhost:8000/admin`

## Going Live With Stripe + Your Physical Station
1. **Deploy** this folder to a low-cost cloud host that supports both HTTP + TCP ports (e.g., Railway, Render, Fly.io, or a $5/mo DigitalOcean Droplet).
2. **Add your Stripe keys** (`STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`) to `.env` (test with `sk_test_...` first, then switch to `sk_live_...`).
3. **Point your WsCharge station** to `<your-server-ip>:9000` (using your supplier's config tool) and set `SIMULATE_CABINET=false`.
4. **Print your Station 1 QR Sticker** pointing to `https://<your-domain>/rent/<Your_WsCharge_Machine_ID>` and stick it on the station!
