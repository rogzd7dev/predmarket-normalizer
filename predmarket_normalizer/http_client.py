"""Minimal HTTP JSON client built on the standard library only.

The transport is injectable so tests can substitute the network layer
(and only the network layer) with recorded fixtures.
"""

import json
import urllib.error
import urllib.request

from .errors import NormalizeError

USER_AGENT = "predmarket-normalizer/0.1.0 (read-only data tool)"


def urllib_transport(url, timeout):
    """Default transport: returns (status_code, body_bytes)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        # HTTPError still carries a body; surface the status to caller.
        return exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise NormalizeError("network failure for %s: %s" % (url, exc),
                             error_type="network_error") from exc


class HttpClient:
    """Fetches JSON documents, fail-closed on any irregularity."""

    def __init__(self, transport=None, timeout=30):
        self._transport = transport or urllib_transport
        self._timeout = timeout

    def get_json(self, url):
        """Return the parsed JSON document at url.

        Raises NormalizeError on network failure, non-200 status, or a
        body that is not valid JSON. Never returns partial data.
        """
        status, body = self._transport(url, self._timeout)
        if status != 200:
            raise NormalizeError("HTTP %s for %s" % (status, url),
                                 status_code=status,
                                 error_type="http_error")
        try:
            text = body.decode("utf-8") if isinstance(body, bytes) else body
            return json.loads(text)
        except (ValueError, UnicodeDecodeError) as exc:
            raise NormalizeError("malformed JSON from %s: %s" % (url, exc),
                                 error_type="malformed_json") from exc
