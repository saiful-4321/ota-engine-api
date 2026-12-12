"""
The pricing config packet, as published by the back office (docs/pricing, section 9).

Redis (the engine's own, DB REDIS_DB):
    pricing:config:version   live version number N
    pricing:config:v{N}      the packet: {"schema", "version", "checksum", "built_at", "data"}
    pricing:config:changed   pub/sub channel announcing a new N

The packet is kept in this process's memory, so pricing a search never waits on Redis per offer:

    store = pricing_config()                  # module-level singleton
    packet = store.get()                      # search: version re-checked at most every CHECK_SECONDS
    packet = store.get(fresh=True)            # holding or charging money: always the live version

A pub/sub listener (start_listener, once per worker) makes a new version show up at once; the
throttled version check is the safety net when a message is missed.

When Redis is unreachable the last packet in memory is used; with none (a fresh start) the latest
row of pricing_config_versions (the back office's archive) is loaded. With neither, get() raises
PricingConfigUnavailable: nothing is ever priced without config (as if commission were zero).
"""
import json
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

log = logging.getLogger(__name__)

VERSION_KEY = "pricing:config:version"
PACKET_KEY = "pricing:config:v"
CHANNEL = "pricing:config:changed"
SUPPORTED_SCHEMA = 1
CHECK_SECONDS = 2.0


class PricingConfigUnavailable(RuntimeError):
    """No pricing config in memory, Redis or the archive: refuse to price."""


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


def _archive_loader() -> Optional[str]:
    """Latest packet from the back office's archive table (the fallback when Redis has none)."""
    from sqlalchemy import text
    from databases.database import OtaDbSession

    db = OtaDbSession()
    try:
        row = db.execute(text(
            "SELECT payload FROM pricing_config_versions WHERE payload IS NOT NULL ORDER BY id DESC LIMIT 1"
        )).first()
        return row[0] if row else None
    finally:
        db.close()


def _default_redis():
    import redis
    from config import REDIS_HOST, REDIS_PORT, REDIS_PASS, REDIS_DB

    return redis.StrictRedis(host=REDIS_HOST, port=REDIS_PORT, password=REDIS_PASS, db=int(REDIS_DB),
                             socket_timeout=1.0, socket_connect_timeout=1.0)


class PricingConfigStore:
    def __init__(self, redis_client: Any = None, archive_loader: Callable[[], Optional[str]] = _archive_loader,
                 check_seconds: float = CHECK_SECONDS, clock: Callable[[], float] = time.monotonic):
        self._redis = redis_client
        self._archive_loader = archive_loader
        self._check_seconds = check_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._packet: Optional[Dict[str, Any]] = None
        self._checked_at = float("-inf")
        self._source: Optional[str] = None
        self._listener: Optional[threading.Thread] = None

    @property
    def redis(self):
        if self._redis is None:
            self._redis = _default_redis()
        return self._redis

    # ── Reading ──────────────────────────────────────────────────────────────

    def get(self, fresh: bool = False) -> Dict[str, Any]:
        """The live packet. fresh=True always confirms the version with Redis first."""
        with self._lock:
            due = fresh or self._packet is None or (self._clock() - self._checked_at) >= self._check_seconds
            if due:
                self._refresh()
            if self._packet is None:
                raise PricingConfigUnavailable(
                    "No pricing config in Redis or pricing_config_versions. Run `php artisan pricing:config publish` in the back office.")
            return self._packet

    def version(self) -> Optional[int]:
        return self._packet["version"] if self._packet else None

    def status(self) -> Dict[str, Any]:
        """For health checks."""
        return {"version": self.version(), "source": self._source,
                "listener": bool(self._listener and self._listener.is_alive())}

    def invalidate(self) -> None:
        """Re-check the version on the next get() (called by the listener)."""
        with self._lock:
            self._checked_at = float("-inf")

    def _refresh(self) -> None:
        """Load a newer packet from Redis if there is one. With nothing in memory, fall back to the archive."""
        self._checked_at = self._clock()

        try:
            raw = self._newer_packet_from_redis()
            if raw:
                self._install(raw, "redis")
        except Exception as exc:  # Redis down, or the packet could not be read
            log.warning("pricing config: Redis read failed: %s", exc)

        if self._packet is None:
            self._load_archive()

    def _newer_packet_from_redis(self) -> Optional[str]:
        """The live packet's JSON, or None when Redis has nothing or we already hold that version."""
        live = _text(self.redis.get(VERSION_KEY))
        if live is None:
            return None  # Redis was flushed or never published to
        if self._packet and int(live) == self._packet["version"]:
            return None  # already up to date

        raw = _text(self.redis.get(PACKET_KEY + live))
        if raw is None:
            log.warning("pricing config: version %s announced but its packet is missing", live)
        return raw

    def _load_archive(self) -> None:
        try:
            raw = self._archive_loader()
        except Exception as exc:
            log.error("pricing config: archive read failed: %s", exc)
            return
        if raw:
            self._install(raw, "archive")

    def _install(self, raw: str, source: str) -> None:
        packet = json.loads(raw)
        schema = packet.get("schema")
        if schema != SUPPORTED_SCHEMA:
            # A packet this engine cannot read must not replace one it can
            log.error("pricing config: version %s has schema %s, engine reads %s; ignored",
                      packet.get("version"), schema, SUPPORTED_SCHEMA)
            return
        packet["version"] = int(packet["version"])
        self._packet = packet
        self._source = source
        log.info("pricing config: version %s loaded from %s", packet["version"], source)

    # ── Change notifications ─────────────────────────────────────────────────

    def start_listener(self) -> None:
        """Subscribe to pricing:config:changed in a daemon thread (once per worker process)."""
        if self._listener and self._listener.is_alive():
            return

        def run():
            while True:
                try:
                    pubsub = self.redis.pubsub(ignore_subscribe_messages=True)
                    pubsub.subscribe(CHANNEL)
                    for message in pubsub.listen():
                        if message and message.get("type") == "message":
                            self.invalidate()
                except Exception as exc:
                    log.warning("pricing config: listener reconnecting after %s", exc)
                    time.sleep(5)

        self._listener = threading.Thread(target=run, name="pricing-config-listener", daemon=True)
        self._listener.start()


_store: Optional[PricingConfigStore] = None
_store_lock = threading.Lock()


def pricing_config() -> PricingConfigStore:
    """The process-wide store."""
    global _store
    with _store_lock:
        if _store is None:
            _store = PricingConfigStore()
        return _store
