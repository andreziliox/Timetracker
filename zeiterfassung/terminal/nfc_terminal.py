"""
Kartenleser-Terminal für den Raspberry Pi.

Liest Karten am PN532 (I2C) und meldet sie per HTTP an den
Zeiterfassungs-Server. Ersetzt nfc_service.py, das direkt in die
lokale data.db geschrieben hat.

Konfiguration über Umgebungsvariablen (siehe nfc-terminal.service):
  ZEITERFASSUNG_SERVER          z. B. http://192.168.21.90:8000
  ZEITERFASSUNG_TERMINAL_TOKEN  muss zum Server passen
"""
import json
import os
import time
import urllib.error
import urllib.request

import board
import busio
from adafruit_pn532.i2c import PN532_I2C

SERVER = os.environ.get("ZEITERFASSUNG_SERVER", "http://192.168.21.90:8000").rstrip("/")
TOKEN = os.environ.get("ZEITERFASSUNG_TERMINAL_TOKEN", "")
SCAN_URL = f"{SERVER}/api/terminal/scan"

i2c = busio.I2C(board.SCL, board.SDA)
pn532 = PN532_I2C(i2c, debug=False)

ic, ver, rev, support = pn532.firmware_version
print(f"PN532 ready: IC=0x{ic:02X}, firmware={ver}.{rev}", flush=True)

pn532.SAM_configuration()
print(f"NFC-Terminal gestartet, Server: {SERVER}", flush=True)

last_uid = None
last_seen = 0.0


def send_scan(uid_hex: str) -> None:
    body = json.dumps({"badge_id": uid_hex}).encode("utf-8")
    request = urllib.request.Request(
        SCAN_URL,
        data=body,
        headers={"Content-Type": "application/json", "X-Terminal-Token": TOKEN},
        method="POST",
    )
    # Bis zu 3 Versuche, damit ein kurzer Netzwerkaussetzer keinen Scan verschluckt
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                result = json.loads(response.read().decode("utf-8"))
                print(f"Scan {uid_hex}: {result.get('state')} {result.get('employee_name') or ''}", flush=True)
                return
        except urllib.error.HTTPError as exc:
            print(f"Server lehnt Scan ab ({exc.code}): {exc.read().decode('utf-8', 'replace')}", flush=True)
            return
        except Exception as exc:
            print(f"Server nicht erreichbar (Versuch {attempt + 1}): {exc}", flush=True)
            time.sleep(1)


while True:
    try:
        uid = pn532.read_passive_target(timeout=0.5)

        if uid is None:
            time.sleep(0.1)
            continue

        uid_hex = uid.hex().upper()
        now = time.monotonic()

        if uid_hex == last_uid and now - last_seen < 5:
            time.sleep(0.1)
            continue

        last_uid = uid_hex
        last_seen = now
        send_scan(uid_hex)

    except KeyboardInterrupt:
        print("\nNFC-Terminal beendet.", flush=True)
        break

    except Exception as exc:
        print(f"NFC error: {exc}", flush=True)
        time.sleep(2)
