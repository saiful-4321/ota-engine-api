# oms_api
Api getaway for BBTM

## Before the first start

`JWT_SECRET_KEY` signs every login token. Set it in `.env` to a private value of 32+ characters, different on every server; the engine does not start without it.

```
python -c "import secrets; print(secrets.token_hex(32))"
```

Changing it logs everyone out; the back office logs in again by itself. `APP_ENV` must not be `LOCAL` on a real server: only a `LOCAL` engine accepts money without an approval (for sample data).

## Errors in the monitoring panel

Everything written with `write_log` (except debug), every crash and every 4xx or 5xx answer goes to the OTA Monitoring Panel. Set `MONITORING_URL` and `MONITORING_TOKEN` in `.env` (empty = off). A background thread sends them (10 seconds at most), so no request waits for the panel. They wait in `log/monitoring_waiting.log` while it is down. Code: `ota_api/app/services/monitoring`.
