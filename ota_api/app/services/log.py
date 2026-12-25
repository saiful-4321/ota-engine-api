import logging
from datetime import datetime
from enum import Enum
from config import BROKER_NAME, ERROR_LOG_ENABLED
from app.helpers.constants import BD_TIMEZONE
from app.services.monitoring import capture_log

class LogLevel(Enum):
    ERR = "ERR"
    LOG = "LOG"
    MSG = "MSG"
    DEBUG = "DEBUG"
    INFO = "INFO"
class LogSource(Enum):
    OMS_API = "OMS API"

def log_exception(exception, source, type = 'error', broker = "UFTCL"):
    import os
    os.makedirs("log", exist_ok=True)
    log_filename = f"log/{datetime.now(BD_TIMEZONE).strftime('%Y-%m-%d')}.log"
    
    logger = logging.getLogger("ota_file_logger")
    logger.setLevel(logging.INFO)
    
    # Avoid adding multiple handlers if already present
    if not logger.handlers:
        file_handler = logging.FileHandler(log_filename)
        file_handler.setLevel(logging.INFO)
        formatter = logging.Formatter('%(message)s')
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    if type == 'error':
        logger.error(f"[{datetime.now(BD_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S')}], BROKER: {BROKER_NAME},\n    Source: {source} \n    {exception}")
    elif type == 'debug':
        logger.debug(f"[{datetime.now(BD_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S')}], BROKER: {BROKER_NAME},\n    Source: {source} \n    {exception}")
    else:
        logger.info(f"[{datetime.now(BD_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S')}], BROKER: {BROKER_NAME},\n    Source: {source} \n    {exception}")


    if ERROR_LOG_ENABLED:
        capture_log(exception, source, type)
