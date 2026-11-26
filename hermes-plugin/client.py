"""Client HTTP de l'API de paragone, commun aux tools de l'agent."""

from __future__ import annotations

from typing import Any

import httpx

DEFAULT_PORT = 7331
TIMEOUT_S = 30.0


def base_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/api"


class ApiError(RuntimeError):
    """L'API paragone est injoignable ou a refusé la requête."""


class ParagoneApi:
    def __init__(self, port: int | None = None) -> None:
        self.port = port or DEFAULT_PORT
        self._client = httpx.Client(base_url=base_url(self.port), timeout=TIMEOUT_S)

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise ApiError(
                f"API paragone injoignable sur 127.0.0.1:{self.port} ({error.__class__.__name__}) : "
                "serveur arrêté ou tunnel tombé."
            ) from error
        if response.status_code >= 400:
            raise ApiError(
                f"{method} {path} -> {response.status_code} : {response.text[:300]}"
            )
        return response.json()

    def start_verify(self, body: dict[str, Any]) -> dict[str, Any]:
        """Lance une campagne de tests en live : le travail créé, ou `ApiError` portant le refus 400/409."""
        return self._call("POST", "/verify", json=body)

    def jobs(self) -> dict[str, Any]:
        return self._call("GET", "/jobs")

    def stop_job(self) -> dict[str, Any]:
        return self._call("POST", "/jobs/stop")

    def campaign(self, campaign_id: int) -> dict[str, Any]:
        return self._call("GET", f"/campaigns/{campaign_id}")
