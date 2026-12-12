"""Resolve configured environment bindings once, before application imports."""

import os
import re

from services.infisical_store import InfisicalStore, VaultUnavailable, private_config

_FORBIDDEN_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONUSERBASE",
        "PYTHONSTARTUP",
        "LD_PRELOAD",
        "BASH_ENV",
        "ENV",
        "NODE_OPTIONS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "GIT_SSH_COMMAND",
    }
)


def _validate_env_destination(destination: str) -> None:
    if (
        not re.fullmatch(r"[A-Z][A-Z0-9_]*", destination)
        or destination in _FORBIDDEN_ENV_KEYS
        or destination.startswith(("LD_", "DYLD_"))
    ):
        raise VaultUnavailable(reason=f"forbidden_env:{destination}")


def load_runtime_secrets(config_path=None):
    path = config_path or os.getenv("CURIE_VAULT_CONFIG")
    if not path:
        return
    config = private_config(path)
    if not isinstance(config.get("bindings"), list) or not config["bindings"]:
        raise VaultUnavailable(reason="empty_bindings")
    values = {}
    for binding in config.get("bindings", []):
        store_config = private_config(binding["accessConfig"])
        store_config["secretPath"] = binding["secretPath"]
        client = InfisicalStore(store_config)
        for destination, key in (binding.get("environment") or {}).items():
            _validate_env_destination(destination)
            value = client.get(key)
            if value is None or not value:
                raise VaultUnavailable(reason=f"missing_secret:{destination}")
            values[destination] = value
        for destination, key in (binding.get("optionalEnvironment") or {}).items():
            _validate_env_destination(destination)
            value = client.get(key)
            if value:
                values[destination] = value
    # A failed fetch must not leave a partially updated runtime configuration.
    os.environ.update(values)
    if config.get("credentialConfig"):
        os.environ["CURIE_CREDENTIAL_BACKEND"] = "infisical"
        os.environ["CURIE_VAULT_CREDENTIAL_CONFIG"] = config["credentialConfig"]
