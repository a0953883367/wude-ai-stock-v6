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
        print(
            f"{site} publication rejected: HTTP {error.code}; response type {response_type}.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
