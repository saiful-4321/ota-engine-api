#!/bin/bash
cd /home/qadmin/ota/ota_api
docker compose up --build -d ota_api passport_ocr
docker compose push ota_api passport_ocr
