"""One-hop fulfillment transport; an HTTP redirect is not an acknowledgment."""
from urllib.request import HTTPRedirectHandler, build_opener


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_no_redirect(request, *, timeout):
    # Do not let redirects forward buyer data or bearer headers to a new URL.
    # The existing sender handles HTTPError as an uncertain handoff outcome.
    return build_opener(RejectRedirects()).open(request, timeout=timeout)
