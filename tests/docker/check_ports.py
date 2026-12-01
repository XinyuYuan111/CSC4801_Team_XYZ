"""Check the default command of a built image. Run: python tests/docker/check_ports.py IMAGE"""

import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


def check_port(image, port, *options):
    container = subprocess.check_output(
        ["docker", "run", "--detach", "--publish", f"127.0.0.1::{port}", *options, image],
        text=True,
    ).strip()
    try:
        binding = subprocess.check_output(
            ["docker", "port", container, f"{port}/tcp"], text=True,
        ).strip()
        opener = build_opener(ProxyHandler({}))
        deadline = time.monotonic() + 15
        while True:
            try:
                with opener.open(f"http://{binding}/login", timeout=2) as response:
                    assert response.status == 200, response.status
                    print(f"Container port {port}: GET /login returned HTTP 200")
                    return
            except (URLError, ConnectionError, TimeoutError) as exc:
                if time.monotonic() >= deadline:
                    subprocess.run(["docker", "logs", container], check=False)
                    raise AssertionError(f"Login unavailable on container port {port}") from exc
                time.sleep(0.25)
    finally:
        subprocess.run(["docker", "rm", "--force", container], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    image = sys.argv[1]
    check_port(image, 8080)
    check_port(image, 8081, "--env", "PORT=8081")
