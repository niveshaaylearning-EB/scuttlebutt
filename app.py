"""Scuttlebutt Portal - start with:  python app.py   (or double-click run.bat)

Options:
  --no-browser   don't open the browser automatically
"""
import logging
import sys
import threading
import webbrowser

import uvicorn

from sbportal import config

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # 127.0.0.1, not "localhost": some browsers try IPv6 (::1) first and fail to connect
    host_for_url = "127.0.0.1" if config.HOST in ("127.0.0.1", "0.0.0.0", "localhost") else config.HOST
    url = f"http://{host_for_url}:{config.PORT}"
    print(f"\n  Scuttlebutt Portal -> {url}\n  Data folder: {config.DATA_DIR}\n  Press Ctrl+C to stop.\n")
    if "--no-browser" not in sys.argv:
        threading.Timer(3.0, lambda: webbrowser.open(url)).start()
    # proxy_headers: on the server, Caddy terminates HTTPS on the same machine and forwards to us
    uvicorn.run("sbportal.main:app", host=config.HOST, port=config.PORT, log_level="info",
                proxy_headers=True, forwarded_allow_ips="127.0.0.1")
