"""
app/services/monitoring

Sends the engine's errors to the OTA Monitoring Panel (MONITORING_URL in .env; empty = off).

  reporter.py    what happened: collects the errors of one request with all details
  sender.py      a background thread that posts them; what the panel doesn't take waits in a file
  middleware.py  one collection per request, plus failures that nobody logged
  masking.py     hides passwords, tokens and personal numbers

Monitoring never raises and never waits for the panel inside a request.
"""

from app.services.monitoring.middleware import MonitoringMiddleware
from app.services.monitoring.reporter import RootLogHandler, capture_log

__all__ = ["MonitoringMiddleware", "RootLogHandler", "capture_log"]
