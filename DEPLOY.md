# Zero-Cost Production Cloud Deployment Guide (< 10 Minutes)

Deploy **Supplier Delivery Truth Checker** for **$0/month** using **Render** (Docker Web Service), **Neon** (Serverless Postgres), and **UptimeRobot** (keep-warm monitor).

---

## Step 1: Create a Free Neon Postgres Database (~2 min)

1. Sign up or log in at [neon.tech](https://neon.tech) (no credit card required).
2. Create a new project (recommended region: **Singapore (`aws-ap-southeast-1`)** for lowest latency from India).
3. From the **Connection Details** widget, copy the **Connection string** (pooled or direct), which looks like:
   ```text
   postgresql://neondb_owner:PASSWORD@ep-xxxx.ap-southeast-1.aws.neon.tech/neondb?sslmode=require
   ```
4. Keep this string handy for Step 3.

---

## Step 2: Push This Repository to GitHub (~1 min)

Ensure your repository (including `Dockerfile`, `render.yaml`, and `requirements.txt`) is pushed to a GitHub repository you own.

---

## Step 3: Deploy on Render via `render.yaml` Blueprint (~4 min)

1. Log in to [dashboard.render.com](https://dashboard.render.com).
2. Click **New +** -> **Blueprint**.
3. Connect your GitHub repository; Render will automatically detect `render.yaml`.
4. When prompted for environment variables:
   - **`DATABASE_URL`** *(required for persistent cloud storage)*: Paste the Neon Postgres connection string from Step 1.
   - **`SARVAM_API_KEY`** *(optional)*: Your Sarvam AI key for Tamil-English code-mixed ASR (falls back to browser Web Speech API if omitted).
   - **`GROQ_API_KEY`** *(optional)*: Your Groq key for natural-language NLU and invoice vision OCR.
5. Click **Apply** and wait ~3–4 minutes for the Docker image to build and start.

---

## Step 4: Verify the Live `/health` Endpoint (~1 min)

Once Render marks the service **Live**, test your deployment URL:

```bash
curl https://<your-service-name>.onrender.com/health
```

Expected response (`200 OK`):

```json
{"status": "ok", "db": "postgres", "sarvam_configured": false}
```

Open `https://<your-service-name>.onrender.com/` in your browser to confirm the Receiving Desk UI loads.

---

## Step 5: Keep the Free Tier Warm 24/7 with UptimeRobot (~2 min)

Render's free Web Service spins down after 15 minutes of inactivity. Prevent cold starts during business hours:

1. Sign up for a free account at [uptimerobot.com](https://uptimerobot.com).
2. Click **+ Add New Monitor**:
   - **Monitor Type**: `HTTP(s)`
   - **Friendly Name**: `Truth Checker Health`
   - **URL (or IP)**: `https://<your-service-name>.onrender.com/health`
   - **Monitoring Interval**: `5 minutes`
3. Save the monitor. UptimeRobot will ping `/health` every 5 minutes, keeping the container warm and verifying Postgres connectivity.

---

## Environment Variables Reference

| Variable | Required | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `DATABASE_URL` | Yes (prod) | `sqlite:///truth_checker.db` | Neon Postgres URI (`postgres://` or `postgresql://`) |
| `PORT` | Auto-set | `8000` | HTTP port injected by Render |
| `ASR_PROVIDER` | No | `sarvam` | Voice ASR backend (`sarvam` or `wispr`) |
| `SARVAM_API_KEY` | No | *(empty)* | Sarvam AI Saaras ASR key |
| `SARVAM_LANGUAGE_CODE` | No | `unknown` | Language hint (`unknown` or `ta-IN`) |
| `GROQ_API_KEY` | No | *(empty)* | Groq NLU & invoice OCR key |
