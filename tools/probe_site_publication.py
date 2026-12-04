"""Run the existing snapshot publisher with credential-safe HTTP diagnostics."""
import os
import runpy
import sys
from pathlib import Path
from urllib.error import HTTPError


def main(site: str) -> int:
    if site not in {"friend", "owner"}:
        raise ValueError("unknown site")
    required = [f"{site.upper()}_SITE_BYPASS_TOKEN"]
    if site == "friend":
        required.append("FRIEND_SITE_URL")
    if any(not os.getenv(key, "").strip() for key in required):
        print(f"{site} publication requires a configured URL and credential.", file=sys.stderr)
        return 1
    try:
        runpy.run_path(str(Path(__file__).with_name(f"publish_{site}_data.py")), run_name="__main__")
    except HTTPError as error:
        mime = error.headers.get_content_type() if error.headers else ""
        if mime == "application/json" or mime.endswith("+json"):
            response_type = "JSON"
        elif mime == "text/html":
            response_type = "HTML"
        else:
            response_type = "other"
        # Log fixed labels only. The server response can contain sensitive values.
        body = error.read(4096).lower() if error.fp else b""
        labels = []
        if b"sign in required" in body or b"/_sites/dispatch-assets/" in body:
            labels.append("sites sign-in")
        if b"cloudflare" in body or (error.headers and error.headers.get("cf-mitigated") == "challenge"):
            labels.append("cloudflare")
        if b"error code: 1010" in body or b"error code: 1020" in body or b"error code: 1015" in body:
            labels.append("edge access rule")
        if b"request forbidden by administrative rules" in body or b"access denied" in body:
            labels.append("access denied response")
        if b"forbidden" in body:
            labels.append("forbidden response")
        if b"invalid token" in body or b"expired token" in body:
            labels.append("token rejection")
        if b"blocked" in body:
            labels.append("blocked response")
        server = (error.headers.get("Server", "").lower() if error.headers else "")
        if server in {"cloudflare", "envoy"}:
            labels.append(f"server {server}")
        if error.headers and error.headers.get("CF-Ray"):
            labels.append("Cloudflare request ID present")
        evidence = ", ".join(labels) or "no recognized markers"
        print(
            f"{site} publication rejected: HTTP {error.code}; response type {response_type}; {evidence}.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
