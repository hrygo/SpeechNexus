"""Deployment-issued gateway credential, separate from public and controller keys."""

import hmac
from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security.utils import get_authorization_scheme_param
from pydantic import SecretStr

from speechnexus_gateway.domain.submission import ComponentCredentialInvalidError

_BEARER = HTTPBearer(
    auto_error=False, scheme_name="ComponentBearer", bearerFormat="opaque-component-token"
)


class ComponentCredential:
    def __init__(self, token: SecretStr) -> None:
        self._expected = token.get_secret_value().encode("utf-8")
        if not self._expected:
            raise ValueError("the gateway component credential must not be empty")

    async def __call__(
        self, credential: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)]
    ) -> None:
        self._require(credential.credentials if credential is not None else "")

    def require_header(self, authorization: str) -> None:
        scheme, credential = get_authorization_scheme_param(authorization)
        self._require(credential if scheme.lower() == "bearer" else "")

    def _require(self, credential: str) -> None:
        if not hmac.compare_digest(credential.encode("utf-8"), self._expected):
            raise ComponentCredentialInvalidError("the gateway component credential is invalid")
