import time

import requests


def wait_for_server(port: int, timeout: int = 30) -> None:
    """Waits for the http server (of either the server or the client) to be available.

    ``timeout`` only ends the wait for a server that never starts.
    """
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            # Assumes both server and client have "/" route
            requests.get(f"http://localhost:{port}/", timeout=timeout)
        except requests.exceptions.ConnectionError:
            time.sleep(0.1)
        else:
            return
    msg = f"Server did not start within {timeout} seconds"
    raise TimeoutError(msg)
