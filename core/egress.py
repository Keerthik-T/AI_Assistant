"""Single outbound HTTP/network gate enforcing network.mode and data-class routing."""

import ipaddress
import logging
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger("furinaos")

VALID_NETWORK_MODES = frozenset({"offline", "online", "auto"})


class EgressBlockedError(PermissionError):
    """Raised when an outbound network request is blocked by network.mode=offline."""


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
            if url and (is_loopback_url(url) or is_trusted_host(url, self.trusted_hosts)):
                return True
            logger.warning(
                "Egress denied in offline mode: purpose=%s url=%s",
                purpose or "unknown",
                url or "-",
            )
            return False
        return True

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
