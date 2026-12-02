import re
from ipaddress import ip_address

from flask import abort, request


_AUTHORITY = re.compile(r"(?P<host>[a-zA-Z0-9.-]+|\[::1\])(?::(?P<port>[0-9]{1,5}))?")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
_PUBLIC_HTTPS = "workbench.public_https"
_CLIENT_IP = "workbench.client_ip"


def _authority(value, default_port):
    match = _AUTHORITY.fullmatch(value)
    if match is None:
        return None
    port = int(match["port"]) if match["port"] else default_port
    return (match["host"].lower(), port) if 1 <= port <= 65535 else None


def _public_authority(value):
    if not value:
        return None
    authority = _authority(value[8:].removesuffix("/"), 443) if value.startswith("https://") else None
    if authority is not None:
        host, _ = authority
        if (len(host) <= 253 and "." in host and _address(host) is None
                and all(_DNS_LABEL.fullmatch(label) for label in host.split("."))):
            return authority
    raise ValueError("WORKBENCH_PUBLIC_ORIGIN 必须是 HTTPS 域名，例如 https://workbench.example.com。")


def _url(scheme, authority):
    host, port = authority
    default_port = 443 if scheme == "https" else 80
    return f"{scheme}://{host}" if port == default_port else f"{scheme}://{host}:{port}"


def _address(value):
    try:
        return ip_address(value)
    except ValueError:
        return None


def _loopback(value):
    address = _address(value)
    return address is not None and address.is_loopback


def request_client_address():
    return request.environ.get(_CLIENT_IP) or request.remote_addr or "unknown"


def configure_ingress(app, config):
    public_authority = _public_authority(config.get("WORKBENCH_PUBLIC_ORIGIN", ""))
    port = config.get("WORKBENCH_PORT", "8765")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("WORKBENCH_PORT 必须是 1 至 65535 之间的端口号。")
    app.config["WORKBENCH_PORT"] = int(port)

    if public_authority is not None:
        public_origin = _url("https", public_authority)
        original_app = app.wsgi_app

        def proxy_app(environ, start_response):
            environ["wsgi.url_scheme"] = "http"
            if (_authority(environ.get("HTTP_HOST", ""), 443) == public_authority
                    and _loopback(environ.get("REMOTE_ADDR")) and environ.get("HTTP_X_FORWARDED_PROTO") == "https"):
                environ["wsgi.url_scheme"] = "https"
                environ[_PUBLIC_HTTPS] = True
                client_ip = _address(environ.get("HTTP_X_REAL_IP"))
                if client_ip is not None:
                    environ[_CLIENT_IP] = str(client_ip)
            return original_app(environ, start_response)

        app.wsgi_app = proxy_app

    @app.before_request
    def validate_origin():
        if not _loopback(request.remote_addr):
            abort(403)
        if request.environ.get(_PUBLIC_HTTPS):
            expected = public_origin
        else:
            local_authority = _authority(request.environ.get("HTTP_HOST") or request.host, 80)
            if local_authority is None or local_authority[0] not in _LOCAL_HOSTS:
                abort(403)
            expected = _url("http", local_authority)
        origin = request.headers.get("Origin")
        if origin is not None and origin != expected:
            abort(403)

    setup_code = config.get("WORKBENCH_BOOTSTRAP_SECRET", "")
    if public_authority is not None and setup_code and not 32 <= len(setup_code) <= 256:
        raise ValueError("WORKBENCH_BOOTSTRAP_SECRET 需为 32 至 256 个字符。")
    return public_authority is not None, setup_code
