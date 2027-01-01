"""Minimal HTTP JSON client built on the standard library only.

The transport is injectable so tests can substitute the network layer
(and only the network layer) with recorded fixtures.

Rate limits (HTTP 429), server errors (5xx) and network failures are
retried a fixed number of times before the error is raised. Any other
status is final on the first response.
"""

import http.client
import json
import time
import urllib.error
import urllib.request

from .errors import NormalizeError

USER_AGENT = "predmarket-normalizer/0.1.0 (read-only data tool)"

# Seconds to wait before the second and the third attempt.
RETRY_WAITS = (1.0, 4.0)
# A longer Retry-After ends the request instead of being cut short.
MAX_RETRY_AFTER = 60.0


def urllib_transport(url, timeout):
    """Default transport: returns (status_code, body_bytes, headers)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as exc:
        # The status is what matters; the error body is never used.
        with exc:
            return exc.code, b"", exc.headers
    except (OSError, http.client.HTTPException) as exc:
        raise NormalizeError("network failure for %s: %s" % (url, exc),
                             error_type="network_error") from exc


def _reject_constant(name):
    raise ValueError("non-standard JSON constant %s" % name)


def _retry_wait(headers, default):
    """Seconds to wait: Retry-After when it is a number, else default."""
    raw = str((headers or {}).get("Retry-After") or "").strip()
    return max(default, float(raw)) if raw.isdecimal() else default


class HttpClient:
    """Fetches JSON documents, fail-closed on any irregularity.

    A transport returns (status, body) or (status, body, headers).
    """

    def __init__(self, transport=None, timeout=30, sleep=None):
        self._transport = transport or urllib_transport
        self._timeout = timeout
        self._sleep = sleep or time.sleep

    def _request(self, url):
        """Return (status, body) after at most three attempts."""
        for default_wait in RETRY_WAITS + (None,):
            headers = None
            try:
                status, body, *rest = self._transport(url, self._timeout)
                headers = rest[0] if rest else None
            except NormalizeError as exc:
                if exc.error_type != "network_error" or default_wait is None:
                    raise
            else:
                if default_wait is None or not (
                        status == 429 or 500 <= status < 600):
                    return status, body
            wait = _retry_wait(headers, default_wait)
            if wait > MAX_RETRY_AFTER:
                return status, body
            self._sleep(wait)

    def get_json(self, url):
        """Return the parsed JSON document at url.

        Raises NormalizeError on network failure, non-200 status, or a
        body that is not valid JSON (NaN and Infinity literals are not
        valid JSON). Never returns partial data.
        """
        status, body = self._request(url)
        if status != 200:
            raise NormalizeError("HTTP %s for %s" % (status, url),
                                 status_code=status,
                                 error_type="http_error")
        try:
            text = body.decode("utf-8") if isinstance(body, bytes) else body
            return json.loads(text, parse_constant=_reject_constant)
        except (ValueError, UnicodeDecodeError) as exc:
            raise NormalizeError("malformed JSON from %s: %s" % (url, exc),
                                 error_type="malformed_json") from exc
