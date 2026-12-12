"""Private Infisical transport; application secrets never fall back to disk."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BASE_URL = "http://127.0.0.1:18784"
MAX_RESPONSE = 2 * 1024 * 1024


def _base_url(config: dict | None = None) -> str:
    raw = (
        str((config or {}).get("baseUrl") or os.getenv("CURIE_VAULT_URL") or BASE_URL)
        .strip()
        .rstrip("/")
    )
    parsed = urlsplit(raw)
    if parsed.scheme == "https" and parsed.hostname:
        return raw
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
        return raw
    raise VaultUnavailable(reason="invalid_vault_url")


class VaultUnavailable(RuntimeError):
    def __init__(self, status: int | None = None, reason: str | None = None):
        self.status = status
        self.reason = reason
        parts = []
        if status is not None:
            parts.append(f"HTTP {status}")
        if reason:
            parts.append(reason)
        suffix = f" ({', '.join(parts)})" if parts else ""
        super().__init__("Vault request failed" + suffix)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise VaultUnavailable(reason="redirect_blocked")


def private_config(path: str | Path) -> dict:
    path = Path(path).expanduser()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise VaultUnavailable(reason="insecure_config_permissions")
        try:
            result = json.load(stream)
        except (ValueError, TypeError):
            raise VaultUnavailable(reason="invalid_config_json") from None
    if not isinstance(result, dict):
        raise VaultUnavailable(reason="config_not_object")
    return result


class InfisicalStore:
    def __init__(self, config: dict, *, opener=None):
        self.config = config
        self.base_url = _base_url(config)
        self.path = config.get("secretPath", "/curie")
        if not isinstance(self.path, str) or not self.path.startswith("/"):
            raise VaultUnavailable(reason="invalid_secret_path")
        if ".." in self.path.split("/") or not config.get("projectId"):
            raise VaultUnavailable(reason="invalid_project_config")
        self.opener = opener or build_opener(ProxyHandler({}), _NoRedirect())
        self._token = config.get("serviceToken")
        self._expires = float("inf") if self._token else 0.0
        self._lock = threading.RLock()

    @classmethod
    def from_file(cls, path):
        return cls(private_config(path))

    def _raw(self, method, path, body=None, *, token=None):
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(
            self.base_url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers=headers,
            method=method,
        )
        try:
            with self.opener.open(request, timeout=8) as response:
                raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise VaultUnavailable(reason="response_too_large")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise VaultUnavailable(reason="response_not_object")
            return result
        except HTTPError as error:
            status = error.code
            error.close()
            raise VaultUnavailable(status) from None
        except (URLError, OSError, ValueError, TypeError):
            raise VaultUnavailable(reason="connection_or_decode_error") from None

    def _authenticate(self):
        with self._lock:
            if self._token and time.monotonic() < self._expires:
                return
            client_id = self.config.get("clientId")
            client_secret = self.config.get("clientSecret")
            if not client_id or not client_secret:
                raise VaultUnavailable(reason="missing_auth_credentials")
            result = self._raw(
                "POST",
                "/api/v1/auth/universal-auth/login",
                {"clientId": client_id, "clientSecret": client_secret},
            )
            try:
                token = result["accessToken"]
                ttl = float(result["expiresIn"])
                if not isinstance(token, str) or not token or ttl <= 0:
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise VaultUnavailable(reason="invalid_auth_response") from None
            self._token = token
            self._expires = time.monotonic() + max(0, ttl - min(30, ttl / 2))

    def request(self, method, path, body=None):
        with self._lock:
            self._authenticate()
            token = self._token
        try:
            return self._raw(method, path, body, token=token)
        except VaultUnavailable as error:
            if error.status != 401 or self.config.get("serviceToken"):
                raise
            with self._lock:
                self._expires = 0
                self._authenticate()
                token = self._token
            return self._raw(method, path, body, token=token)

    def _scope(self):
        return {
            "projectId": self.config["projectId"],
            "environment": self.config.get("environment", "prod"),
            "secretPath": self.path,
        }

    def get(self, key: str) -> str | None:
        query = urlencode(
            {
                **self._scope(),
                "viewSecretValue": "true",  # pragma: allowlist secret
                "expandSecretReferences": "false",  # pragma: allowlist secret
                "includeImports": "false",
            }
        )
        try:
            result = self.request(
                "GET", "/api/v4/secrets/" + quote(key, safe="") + "?" + query
            )
        except VaultUnavailable as error:
            if error.status == 404:
                return None
            raise
        secret = result.get("secret", {})
        value = secret.get("secretValue")
        if secret.get("secretValueHidden") or not isinstance(value, str):
            raise VaultUnavailable()
        return value

    def set(self, key: str, value: str):
        endpoint = "/api/v4/secrets/" + quote(key, safe="")
        body = {
            **self._scope(),
            "secretValue": value,
            "type": "shared",
            "skipMultilineEncoding": True,
        }
        try:
            result = self.request("PATCH", endpoint, body)
        except VaultUnavailable as error:
            if error.status != 404:
                raise
            try:
                result = self.request("POST", endpoint, body)
            except VaultUnavailable as conflict:
                if conflict.status not in (400, 409) or self.get(key) is None:
                    raise
                result = self.request("PATCH", endpoint, body)
        if "approval" in result:
            raise VaultUnavailable()

    def delete(self, key: str) -> bool:
        try:
            result = self.request(
                "DELETE", "/api/v4/secrets/" + quote(key, safe=""), self._scope()
            )
        except VaultUnavailable as error:
            if error.status == 404:
                return False
            raise
        if "approval" in result:
            raise VaultUnavailable()
        return True
