#!/bin/bash
cd /home/qadmin/ota_api
docker compose pull ota_api passport_ocr
docker compose up -d ota_api passport_ocr
