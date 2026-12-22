"""Hidden launcher for the Personal-Tool server.

- Nếu server CHƯA chạy trên cổng 9981 → khởi động uvicorn trong nền (không cửa sổ).
- Nếu server ĐANG chạy → chỉ mở trình duyệt.
- Luôn mở trình duyệt tới http://127.0.0.1:9981.
"""
import os
import socket
import subprocess
import sys
import time
import webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))

# Tự động nạp biến môi trường từ .env nếu có python-dotenv
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"))
except Exception:
    pass

VENV_PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "9981"))
URL = f"http://{HOST}:{PORT}/"


def port_open() -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=0.5):
            return True
    except OSError:
        return False


def main() -> None:
    if "--open-when-ready" in sys.argv:
        for _ in range(80):
            if port_open():
                print(f"\n[OK]   Service running on port {PORT} -> {URL}\n", flush=True)
                webbrowser.open(URL)
                return
            time.sleep(0.25)
        return

    if not port_open():
        # Start the server detached so it keeps running after this script exits.
        log_dir = os.path.join(ROOT, "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_file = open(os.path.join(log_dir, "uvicorn.log"), "a", encoding="utf-8")
        subprocess.Popen(
            [VENV_PY, "-m", "uvicorn", "main:app", "--host", HOST, "--port", str(PORT), "--reload"],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        # Wait for it to come up (max ~20s) before opening the browser.
        for _ in range(80):
            if port_open():
                break
            time.sleep(0.25)

    webbrowser.open(URL)


if __name__ == "__main__":
    main()