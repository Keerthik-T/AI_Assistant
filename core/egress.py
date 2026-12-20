"""Single outbound HTTP/network gate enforcing network.mode and data-class routing."""

import ipaddress
import logging
import socket
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse, urlunparse

import requests

logger = logging.getLogger("furinaos")

VALID_NETWORK_MODES = frozenset({"offline", "online", "auto"})
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_WEB_FETCH_PURPOSES = frozenset({"fetch_page", "research", "calendar_sync"})


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return False


class EgressBlockedError(PermissionError):
    """Raised when an outbound network request is blocked by network.mode=offline."""


class SsrfBlockedError(EgressBlockedError):
    """Raised when an outbound request targets a disallowed internal/private address."""


class DataClassRoutingError(PermissionError):
    """Raised when a remote provider is called with a local_only data class."""


def is_loopback_url(url: str) -> bool:
    """Return True if the URL targets a loopback host (localhost, 127.0.0.1, ::1, etc.)."""
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_trusted_host(url_or_host: str, trusted_hosts: Optional[list[str]]) -> bool:
    """Return True if url_or_host matches an explicit hostname or CIDR in network.trusted_hosts."""
    if not url_or_host or not trusted_hosts:
        return False
    if "://" in url_or_host:
        host = (urlparse(url_or_host).hostname or "").strip().lower()
    else:
        host = url_or_host.split(":", 1)[0].strip().lower()
    if not host:
        return False
    host_ip = None
    try:
        host_ip = ipaddress.ip_address(host)
    except ValueError:
        host_ip = None
    for entry in trusted_hosts:
        norm = str(entry or "").strip().lower()
        if not norm:
            continue
        if host == norm:
            return True
        if host_ip is not None and ("/" in norm or ":" in norm or "." in norm):
            try:
                if host_ip in ipaddress.ip_network(norm, strict=False):
                    return True
            except ValueError:
                continue
    return False


def check_data_class_routing(
    cfg: Optional[dict[str, Any]],
    data_classes: Optional[list[str] | set[str]],
    is_local: bool,
) -> None:
    """Refuse non-local providers when context includes a local_only data class not in allow_remote."""
    if is_local or not data_classes:
        return
    routing = (cfg or {}).get("routing") or {}
    local_only = {str(x).strip().lower() for x in routing.get("local_only", ["email", "project", "memory"])}
    allow_remote = {str(x).strip().lower() for x in routing.get("allow_remote", [])}
    for dc in data_classes:
        norm = str(dc).strip().lower()
        if norm in local_only and norm not in allow_remote:
            raise DataClassRoutingError(
                f"Remote provider refused data class '{norm}' (configured in routing.local_only)."
            )


class EgressSession(requests.Session):
    """requests.Session that enforces EgressGate on every request."""

    def __init__(self, gate: "EgressGate", purpose: str = "http") -> None:
        super().__init__()
        self._gate = gate
        self._purpose = purpose

    def request(self, method: str | bytes, url: str | bytes, *args: Any, **kwargs: Any) -> requests.Response:
        url_str = url.decode("utf-8", errors="ignore") if isinstance(url, bytes) else str(url)
        self._gate.check(purpose=self._purpose, url=url_str)
        return super().request(method, url, *args, **kwargs)


class EgressGate:
    """Centralized outbound HTTP/network gate."""

    def __init__(self, mode: str = "auto", trusted_hosts: Optional[list[str]] = None) -> None:
        norm = (mode or "auto").strip().lower()
        self.mode = norm if norm in VALID_NETWORK_MODES else "auto"
        self.trusted_hosts = list(trusted_hosts or [])

    @classmethod
    def from_config(cls, cfg: Optional[dict[str, Any]] = None) -> "EgressGate":
        net_cfg = (cfg or {}).get("network") or {}
        mode = str(net_cfg.get("mode", "auto"))
        trusted = list(net_cfg.get("trusted_hosts", []) or [])
        return cls(mode=mode, trusted_hosts=trusted)

    def is_online_allowed(self, purpose: str = "", url: str = "") -> bool:
        if self.mode == "offline":
            if url and is_trusted_host(url, self.trusted_hosts):
                return True
            if url and is_loopback_url(url) and purpose not in _WEB_FETCH_PURPOSES:
                return True
            logger.warning(
                "Egress denied in offline mode: purpose=%s url=%s",
                purpose or "unknown",
                url or "-",
            )
            return False
        return True

    def _resolve_and_validate_url(self, url: str) -> tuple[str, str, int, str]:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise SsrfBlockedError(f"Blocked by network safety policy: address not allowed ({url!r})")
        orig_host = parsed.hostname.strip()
        port = parsed.port or (443 if scheme == "https" else 80)

        if is_trusted_host(url, self.trusted_hosts):
            return orig_host, orig_host, port, scheme

        # Check IP literal first before DNS resolution
        try:
            lit_ip = ipaddress.ip_address(orig_host.strip("[]"))
            if _is_disallowed_ip(lit_ip):
                raise SsrfBlockedError(f"Blocked by network safety policy: address not allowed ({orig_host})")
            return str(lit_ip), orig_host, port, scheme
        except ValueError:
            pass

        try:
            infos = socket.getaddrinfo(orig_host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            raise SsrfBlockedError(f"Blocked by network safety policy: DNS resolution failed for {orig_host!r}: {e}") from e
        if not infos:
            raise SsrfBlockedError(f"Blocked by network safety policy: DNS returned no addresses for {orig_host!r}")

        validated_ip = None
        for _fam, _stype, _proto, _canon, sockaddr in infos:
            ip_str = sockaddr[0].split("%", 1)[0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError as e:
                raise SsrfBlockedError(f"Blocked by network safety policy: invalid IP {ip_str!r}") from e
            if _is_disallowed_ip(ip_obj):
                raise SsrfBlockedError(
                    f"Blocked by network safety policy: address not allowed ({orig_host!r} -> {ip_str})"
                )
            if validated_ip is None:
                validated_ip = ip_str
        return validated_ip or orig_host, orig_host, port, scheme

    def safe_get(
        self,
        url: str,
        purpose: str = "fetch_page",
        max_redirects: int = 5,
        **kwargs: Any,
    ) -> requests.Response:
        """Fetch URL with SSRF DNS/IP validation, manual redirect checks, and HTTP/HTTPS IP pinning."""
        from requests.adapters import HTTPAdapter

        class _PinnedHTTPSAdapter(HTTPAdapter):
            def __init__(self, target_host: str) -> None:
                self._target_host = target_host
                super().__init__()

            def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
                pool_kwargs["assert_hostname"] = self._target_host
                pool_kwargs["server_hostname"] = self._target_host
                return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

        current_url = (url or "").strip()
        user_headers = dict(kwargs.pop("headers", None) or {})
        kwargs.pop("allow_redirects", None)

        for _hop in range(max_redirects + 1):
            if self.mode == "offline" and not is_trusted_host(current_url, self.trusted_hosts):
                raise EgressBlockedError(
                    f"Outbound web fetch blocked by network.mode=offline ({current_url})."
                )
            validated_ip, orig_host, port, scheme = self._resolve_and_validate_url(current_url)
            parsed = urlparse(current_url)
            req_headers = dict(user_headers)
            if validated_ip != orig_host:
                host_hdr = f"{orig_host}:{parsed.port}" if parsed.port else orig_host
                req_headers.setdefault("Host", host_hdr)
                ip_netloc = f"[{validated_ip}]" if ":" in validated_ip else validated_ip
                if parsed.port:
                    ip_netloc = f"{ip_netloc}:{parsed.port}"
                connect_url = urlunparse(parsed._replace(netloc=ip_netloc))
            else:
                connect_url = current_url

            if scheme == "https":
                sess = requests.Session()
                sess.mount("https://", _PinnedHTTPSAdapter(orig_host))
                try:
                    resp = sess.request(
                        "GET",
                        connect_url,
                        allow_redirects=False,
                        headers=req_headers,
                        **kwargs,
                    )
                finally:
                    sess.close()
            else:
                resp = requests.request(
                    "GET",
                    connect_url,
                    allow_redirects=False,
                    headers=req_headers,
                    **kwargs,
                )
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                next_url = urljoin(current_url, resp.headers["Location"])
                resp.close()
                current_url = next_url
                continue
            return resp

        raise SsrfBlockedError(f"Blocked by network safety policy: exceeded {max_redirects} redirects from {url!r}")

    def check(self, purpose: str = "", url: str = "") -> None:
        if not self.is_online_allowed(purpose=purpose, url=url):
            raise EgressBlockedError(
                f"Outbound network access blocked by network.mode=offline ({purpose or url})."
            )

    def session(self, purpose: str = "http") -> EgressSession:
        return EgressSession(self, purpose=purpose)

    def request(
        self,
        method: str,
        url: str,
        purpose: str = "",
        **kwargs: Any,
    ) -> requests.Response:
        self.check(purpose=purpose, url=url)
        return requests.request(method=method, url=url, **kwargs)

    def get(self, url: str, purpose: str = "", **kwargs: Any) -> requests.Response:
        self.check(purpose=purpose, url=url)
        return requests.get(url, **kwargs)

    def put(self, url: str, purpose: str = "", **kwargs: Any) -> requests.Response:
        self.check(purpose=purpose, url=url)
        return requests.put(url, **kwargs)

    def ddgs_text(self, query: str, max_results: int = 5) -> list[dict[str, Any]]:
        self.check(purpose="web_search", url="https://duckduckgo.com")
        from ddgs import DDGS

        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=max_results))

    def youtube_transcript(self, video_id: str) -> Any:
        self.check(purpose="watch_youtube", url="https://www.youtube.com")
        from youtube_transcript_api import YouTubeTranscriptApi

        return YouTubeTranscriptApi().fetch(video_id)

    def download_file(
        self,
        url: str,
        filename: str,
        chunk_callback: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        self.check(purpose="download_file", url=url)
        with self.session(purpose="download_file") as sess:
            with sess.get(url, stream=True, timeout=60.0) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length", "0") or "0")
                downloaded = 0
                with open(filename, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            fh.write(chunk)
                            downloaded += len(chunk)
                            if chunk_callback is not None:
                                chunk_callback(downloaded, total)


def build_egress_session(
    cfg: Optional[dict[str, Any]] = None,
    purpose: str = "provider",
) -> EgressSession:
    """Factory returning a requests.Session enforcing EgressGate rules."""
    if cfg is None:
        try:
            from config_loader import get_config

            cfg = get_config()
        except Exception:
            cfg = {}
    return EgressGate.from_config(cfg).session(purpose=purpose)
