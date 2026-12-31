"""Error types for predmarket-normalizer."""


class NormalizeError(Exception):
    """Raised when upstream data cannot be fetched or parsed.

    Carries structured failure context alongside the message:

      status_code  the HTTP status code when the failure came from an
                   HTTP response (for example 404), else None.
      error_type   a short machine-readable category, one of:
                   "http_error"      a non-200 HTTP response;
                   "network_error"   the request never completed;
                   "malformed_json"  a 200 response whose body is not
                                     valid JSON;
                   "malformed_payload" valid JSON whose shape does not
                                     match the endpoint contract;
                   "validation"      a local precondition failed before
                                     any request was made (for example
                                     an empty market slug);
                   "no_progress"     a paged fetch stopped gaining new
                                     entries before reaching its limit.

    The CLI treats this as fail-closed: it reports the error and exits
    non-zero without writing any partial output file.
    """

    def __init__(self, message, status_code=None, error_type=None):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
