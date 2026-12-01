"""Network checks before a CI job depends on a server: DNS (nslookup), ping, TCP port (telnet), Vault health.

Run it before the step that needs the server. Exit code 0: all checks passed, continue. Exit code 1: stop the job;
the output says which check failed and what that usually means. Standard library only, so it runs before
`pip install` (it can check that the package index is reachable).

    python preflight.py --host pypi.org --port 443
    python preflight.py --host vault.internal --port 8200 --vault-health https://vault.internal:8200
"""
import argparse
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

RETRIES = 3          # the network is unreliable: one blip shouldn't stop the job
RETRY_WAIT = 2       # seconds between tries


def retry(check, *args):
    """Run a check up to RETRIES times. Returns (ok, detail) from the last try."""
    for attempt in range(1, RETRIES + 1):
        ok, detail = check(*args)
        if ok:
            return ok, detail if attempt == 1 else f"{detail} (passed on try {attempt})"
        if attempt < RETRIES:
            time.sleep(RETRY_WAIT)
    return ok, f"{detail} (failed {RETRIES} times)"


def check_dns(host):
    """nslookup: does the name resolve? Uses the system resolver, the same one the job's code uses."""
    try:
        addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
        return True, ", ".join(addresses)
    except socket.gaierror as exc:
        return False, f"cannot resolve {host}: {exc.strerror}"


def check_ping(host, count=3, timeout=2):
    """ping: is the host reachable? Note: many networks block ICMP, so a failed ping alone isn't proof."""
    wait = ["-W", str(timeout * 1000)] if platform.system() == "Darwin" else ["-W", str(timeout)]
    try:
        result = subprocess.run(["ping", "-c", str(count), *wait, host],
                                check=False, capture_output=True, text=True, timeout=count * timeout + 5)
    except subprocess.TimeoutExpired:
        return False, "ping timed out"
    except FileNotFoundError:                       # e.g. python:*-slim images have no ping
        return False, "ping is not installed on this runner"
    if result.returncode == 0:
        summary = [line for line in result.stdout.splitlines() if "packet" in line]
        return True, summary[0].strip() if summary else "replies received"
    return False, (result.stdout.strip().splitlines() or [result.stderr.strip()])[-1]


def check_port(host, port, timeout=5):
    """telnet: is the service listening? Opens a TCP connection, like `telnet host port`, then closes it."""
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, f"port {port} open ({(time.monotonic() - start) * 1000:.0f} ms)"
    except ConnectionRefusedError:
        return False, f"port {port} refused: the host answered but nothing is listening (service down?)"
    except TimeoutError:
        return False, f"port {port} timed out after {timeout}s: a firewall or the network is dropping traffic"
    except OSError as exc:
        return False, f"port {port}: {exc.strerror or exc}"


def check_vault_health(url, timeout=5):
    """Vault only: an open port doesn't mean Vault can serve secrets. /v1/sys/health says if it's sealed."""
    meaning = {200: "active, unsealed", 429: "standby (unsealed)", 472: "DR secondary",
               473: "performance standby", 501: "not initialized", 503: "SEALED"}
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/v1/sys/health", timeout=timeout) as resp:
            code = resp.status
    except urllib.error.HTTPError as exc:          # Vault uses non-200 codes for its states
        code = exc.code
    except (urllib.error.URLError, TimeoutError) as exc:
        return False, f"no answer: {getattr(exc, 'reason', exc)}"
    state = meaning.get(code, f"unexpected HTTP {code}")
    return code in (200, 429, 473), f"HTTP {code}: {state}"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--vault-health", metavar="URL", help="also check Vault's health endpoint")
    parser.add_argument("--ping-optional", action="store_true",
                        help="report a failed ping but don't stop the job (networks that block ICMP, such as "
                             "GitHub's hosted runners, or images without ping)")
    args = parser.parse_args()

    results = []                                   # (name, ok, detail, stops_the_job)
    ok, detail = retry(check_dns, args.host)
    results.append(("DNS (nslookup)", ok, detail, True))
    if ok:                                         # without an address the other checks can only fail
        # retry ping only when it can stop the job: an optional ping only warns, and with no ping binary
        # (or ICMP blocked, as on GitHub's runners) each retry just adds seconds
        if shutil.which("ping") and not args.ping_optional:
            ping = retry(check_ping, args.host)
        else:
            ping = check_ping(args.host)
        results.append(("ping", *ping, not args.ping_optional))
        results.append((f"TCP {args.port} (telnet)", *retry(check_port, args.host, args.port), True))
        if args.vault_health:
            results.append(("Vault health", *retry(check_vault_health, args.vault_health), True))

    print(f"Preflight checks for {args.host}:{args.port}")
    for name, ok, detail, stops in results:
        status = "PASS" if ok else ("FAIL" if stops else "WARN")
        print(f"  {status:4}  {name:20} {detail}")

    failed = [name for name, ok, _, stops in results if not ok and stops]
    if failed:
        print(f"\nStopping the job: {', '.join(failed)} failed. The tests would fail on infrastructure"
              ", not on the product, so they were not run.")
        sys.exit(1)
    print("\nAll checks passed: continuing.")


if __name__ == "__main__":
    main()
