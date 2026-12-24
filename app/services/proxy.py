"""
Running behind an HTTPS proxy (see docs/HTTPS.md).

Every request then arrives from the proxy, so without help the login limit
would count all users as one and the logs would show the proxy's address. The
proxy passes the real address in X-Forwarded-For. Anyone can send that header,
so it only counts when the connection itself comes from the proxy.
"""
from werkzeug.middleware.proxy_fix import ProxyFix


class TrustedProxyFix:
    def __init__(self, wsgi_app, trusted: str):
        self._direct = wsgi_app
        # Only the last address in the header: the one the proxy added.
        self._proxied = ProxyFix(wsgi_app, x_for=1, x_proto=1)
        self._trusted = {ip.strip() for ip in trusted.split(",") if ip.strip()}

    def __call__(self, environ, start_response):
        trusted = environ.get("REMOTE_ADDR") in self._trusted
        return (self._proxied if trusted else self._direct)(environ, start_response)
