import json
import os

import aiohttp

from modules.config import Config

_shared_session: aiohttp.ClientSession | None = None

_WEBHOOK_ENDPOINTS = frozenset({"all_down"})


def get_session() -> aiohttp.ClientSession:
    """Lazy-init a single aiohttp session so we reuse the TCP/DNS pool.

    Per-request ``ClientSession()`` instances burn a fresh connection every
    tick. Reusing one across the bot's lifetime is measurably cheaper. Public
    so other modules making one-off requests (e.g. utility.py's version
    check) can share it too instead of opening their own; closed by
    close_session() on bot shutdown either way.
    """
    global _shared_session
    if _shared_session is None or _shared_session.closed:
        _shared_session = aiohttp.ClientSession()
    return _shared_session


async def close_session() -> None:
    global _shared_session
    if _shared_session and not _shared_session.closed:
        await _shared_session.close()
    _shared_session = None


async def fetch_data(endpoint_key, log_fn=None, timeout=20, method="GET", data=None):
    """
    Fetch data from a named endpoint defined in Config.ENDPOINTS.
    In DEV mode, returns mock JSON from the mock_data/ directory instead.
    Returns parsed JSON (dict/list/str) or None on failure. A webhook returns
    True for any 2xx answer, whatever its body.
    """

    def _log(msg, level="ERROR"):
        if log_fn:
            log_fn(msg, level)

    if not Config.IS_PRODUCTION and endpoint_key not in ["all_down", "events"]:
        mock_file_map = {
            "scanner_status": "scanner_status.json",
            "device_status": "device_status.json",
            "account_status": "account_status.json",
            "level_device_status": "level_device_status.json",
            "level_account_status": "level_account_status.json",
        }
        try:
            file_path = os.path.join(
                Config.MOCK_DATA_DIR, mock_file_map.get(endpoint_key, "default.json")
            )
            with open(file_path, "r") as f:
                return json.load(f)
        except Exception as e:
            _log(f"[DEV] Error loading mock data for {endpoint_key}: {e}")
            return None

    endpoint_url = Config.ENDPOINTS.get(endpoint_key)
    if not endpoint_url:
        _log(f"No URL defined for endpoint: {endpoint_key}")
        return None

    session = get_session()
    try:
        async with session.request(
            method,
            endpoint_url,
            json=data,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            response.raise_for_status()
            if endpoint_key in _WEBHOOK_ENDPOINTS:
                # A webhook (all_down → Home Assistant) acks with an empty
                # 2xx body: that is delivery, not a failure.
                return True
            content_type = response.headers.get("Content-Type", "")

            if "application/json" in content_type:
                return await response.json()

            text = await response.text()
            if not text.strip():
                _log(f"Empty response from {endpoint_key}")
                return None

            try:
                return json.loads(text)
            except json.JSONDecodeError:
                if endpoint_key == "events" and text:
                    return text
                _log(
                    f"Error decoding JSON from {endpoint_key}. Content-Type: {content_type}"
                )
                return None

    except aiohttp.ClientResponseError as e:
        _log(f"HTTP error from {endpoint_key}: {e.status} - {e.message}")
        return None
    except Exception as e:
        # A timeout has an empty message.
        _log(f"Error fetching data from {endpoint_key}: {str(e) or type(e).__name__}")
        return None
