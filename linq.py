"""
Linq outbound helper — send an iMessage back to a handle.

STUB. The real Linq outbound API shape (endpoint URL, auth header, body) gets
filled in once we confirm Linq's API at kickoff. Kept isolated here so the rest
of the app just calls `send_message(handle, text)`.
"""

import os


def send_message(handle: str, text: str) -> None:
    """
    Send `text` to `handle` over iMessage via the Linq API.

    Reads LINQ_API_KEY from the environment (provided by the `linq-creds`
    modal.Secret). STUB: currently just logs.
    """
    api_key = os.environ.get("LINQ_API_KEY")

    # TODO: real call, e.g.
    #   import httpx
    #   httpx.post(
    #       "https://api.linq.app/v1/messages",   # <- confirm actual endpoint
    #       headers={"Authorization": f"Bearer {api_key}"},
    #       json={"to": handle, "text": text},
    #       timeout=15,
    #   )
    print(f"[linq stub] -> {handle}: {text}  (api_key set: {bool(api_key)})")
