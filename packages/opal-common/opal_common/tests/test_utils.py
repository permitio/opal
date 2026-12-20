import time

import requests


def wait_for_server(port: int, timeout: int = 2) -> None:
    """Waits for the http server (of either the server or the client) to be available."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            # Assumes both server and client have "/" route
            requests.get(f"http://localhost:{port}/", timeout=timeout)
        except requests.exceptions.ConnectionError:
            time.sleep(0.1)
        else:
            return
    msg = f"Server did not start within {timeout} seconds"
    raise TimeoutError(msg)
