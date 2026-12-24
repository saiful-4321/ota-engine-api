"""
app/services/monitoring

Sends the engine's errors to the OTA Monitoring Panel (MONITORING_URL in .env; empty = off).

  reporter.py    what happened: collects the errors of one request with all details
  sender.py      a background thread that posts them; what the panel doesn't take waits in a file
  supplier_calls.py  every call to a supplier, with what was sent and what came back
  activities.py  what went well too: requests, wallet movements, status changes
  middleware.py  one collection per request, plus failures that nobody logged
  masking.py     hides passwords, tokens and personal numbers

Monitoring never raises and never waits for the panel inside a request.
"""

from app.services.monitoring.middleware import MonitoringMiddleware
from app.services.monitoring.reporter import RootLogHandler, capture_log
from app.services.monitoring.supplier_calls import SupplierSession

__all__ = ["MonitoringMiddleware", "RootLogHandler", "SupplierSession", "capture_log"]
