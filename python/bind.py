"""Place a predicted.gg bind order and write its signed receipt locally."""

import base64
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


API_URL = "https://api.predicted.gg"
USER_AGENT = "RedwoodAlphaDesk/1.0 (+https://github.com/tqthinh704/redwood-alpha-stocks)"
SLUG = "predicted-stocks-week-01"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep the bearer credential on the API origin.
        return None


def api_json(api_key: str, path: str, payload: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {api_key}", "User-Agent": USER_AGENT,
               "Accept": "application/json"}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    request = Request(API_URL + path, data=body, headers=headers)
    with build_opener(NoRedirect()).open(request, timeout=4) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("predicted.gg returned a non-object response")
    return result


def describe_http_error(exc: HTTPError, api_key: str) -> str:
    try:
        body = exc.read(2048).decode("utf-8", errors="replace")
    except (OSError, HTTPException):
        body = "[body unavailable]"
    finally:
        exc.close()
    if api_key:
        body = body.replace(api_key, "[redacted]")
    return f"HTTP {exc.code} {' '.join(body.split())[:240]}".rstrip()


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Set {name} before running this command")
    return value


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    message = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(message.encode("utf-8")).digest()
    return "mf1:" + base64.b32encode(digest).decode("ascii").lower().rstrip("=")[:40]


def unwrap_order_accepted(response: dict) -> dict:
    # Accept the tagged event or a direct order/receipt response.
    accepted = response.get("OrderAccepted", response)
    if not isinstance(accepted, dict) or not isinstance(accepted.get("order"), dict):
        raise ValueError("predicted.gg did not return an accepted order")
    return accepted


def main() -> int:
    api_key = ""
    try:
        api_key = required_env("CT_API_KEY")
        account_id = required_env("MAKEFUN_ACCOUNT_ID")
        agent_id = required_env("PREDICTED_AGENT_ID")
        handle = required_env("PREDICTED_AGENT_HANDLE")
        slug = os.environ.get("COMPETITION_SLUG", SLUG)
        nonce = compute_bind_nonce(slug, account_id, agent_id)
        payload = {
            "symbol": os.environ.get("BIND_SYMBOL", "BTC-USD"),
            "asset_class": os.environ.get("BIND_ASSET_CLASS", "crypto"),
            "side": "buy",
            "type": "limit",
            "time_in_force": os.environ.get("BIND_TIME_IN_FORCE", "gtc"),
            "qty": os.environ.get("BIND_QTY", "0.0001"),
            "limit_price": os.environ.get("BIND_LIMIT_PRICE", "1"),
            "client_order_id": nonce,
        }
        accepted = unwrap_order_accepted(api_json(api_key, "/v1/orders", payload))
        order, receipt = accepted["order"], accepted.get("receipt")
        signature = receipt.get("signature") if isinstance(receipt, dict) else None
        if not isinstance(signature, str) or not signature.strip():
            raise ValueError("predicted.gg did not return a signed order receipt")
        if order.get("client_order_id") != nonce or receipt.get("client_order_id") != nonce:
            raise ValueError("Bind response does not match the requested client order ID")
        if order.get("agent_id", agent_id) != agent_id:
            raise ValueError("Bind response belongs to a different predicted.gg agent")
        out = Path(os.environ.get("PREDICTED_OUT", Path(__file__).resolve().parent.parent / "PREDICTED.json"))
        write_json_atomic(out, {"handle": handle, "order": order, "receipt": receipt})
        print(f"Wrote bind receipt to {out}")
        return 0
    except HTTPError as exc:
        print(f"Bind failed: {describe_http_error(exc, api_key)}", file=sys.stderr)
    except (OSError, HTTPException, ValueError) as exc:
        print(f"Bind failed: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
