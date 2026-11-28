# Run without Docker on Windows. Needs Python 3.10+.
# For the Forge engine also install Java 17+ and unpack Forge, then set its folder in Settings.
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 0.0.0.0 --port 8080
