#!/bin/sh
# Run without Docker on Linux/macOS. Needs Python 3.10+ (and Java 17+ plus a Forge folder for the rules engine).
python3 -m pip install -r requirements.txt
exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8080
