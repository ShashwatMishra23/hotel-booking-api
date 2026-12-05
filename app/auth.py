from hashlib import sha256
from re import compile
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Partner

partner_bearer = HTTPBearer(
    scheme_name="PartnerBearer", bearerFormat="Opaque", auto_error=False
)
credential_pattern = compile(r"[A-Za-z0-9_-]{43}")


def hash_credential(credential: str) -> str:
    # Provisioned credentials have 256 bits of randomness.
    return sha256(credential.encode("ascii")).hexdigest()


def get_authenticated_partner_id(
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(partner_bearer)],
    db: Session = Depends(get_db),
) -> str:
    if bearer is not None and credential_pattern.fullmatch(bearer.credentials):
        try:
            # Finish the authentication read before the route opens its booking transaction.
            with db.begin():
                partner_id = db.scalar(
                    select(Partner.id).where(Partner.credential_hash == hash_credential(bearer.credentials))
                )
        except SQLAlchemyError:
            raise HTTPException(status_code=503, detail="Database unavailable") from None
        if partner_id is not None:
            return partner_id

    raise HTTPException(
        status_code=401,
        detail="Missing or invalid partner credential",
        headers={"WWW-Authenticate": "Bearer"},
    )
