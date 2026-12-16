"""Single outbound HTTP gate enforcing network.mode (offline | online | auto)."""

import logging
from typing import Any, Optional

import requests

logger = logging.getLogger("furinaos")

VALID_NETWORK_MODES = frozenset({"offline", "online", "auto"})


class EgressBlockedError(PermissionError):
    """Raised when an outbound network request is blocked by network.mode=offline."""


class EgressGate:
    """Centralized outbound HTTP gate."""

    def __init__(self, mode: str = "auto") -> None:
        norm = (mode or "auto").strip().lower()
        self.mode = norm if norm in VALID_NETWORK_MODES else "auto"

    @classmethod
    def from_config(cls, cfg: Optional[dict[str, Any]] = None) -> "EgressGate":
        mode = str(((cfg or {}).get("network") or {}).get("mode", "auto"))
        return cls(mode=mode)

    def is_online_allowed(self, purpose: str = "", url: str = "") -> bool:
        if self.mode == "offline":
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
