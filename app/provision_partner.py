import argparse
from re import fullmatch
from secrets import token_urlsafe

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import hash_credential
from app.database import get_session_factory
from app.models import Partner


def provision_partner(db: Session, partner_id: str, *, rotate: bool) -> str | None:
    credential = token_urlsafe(32)
    credential_hash = hash_credential(credential)
    if rotate:
        statement = (
            update(Partner)
            .where(Partner.id == partner_id, Partner.credential_hash.is_not(None))
            .values(credential_hash=credential_hash)
        )
    else:
        statement = (
            insert(Partner)
            .values(id=partner_id, credential_hash=credential_hash)
            .on_conflict_do_update(
                index_elements=[Partner.id],
                set_={"credential_hash": credential_hash},
                where=Partner.credential_hash.is_(None),
            )
        )
    if db.scalar(statement.returning(Partner.id)) is None:
        return None
    return credential


def main():
    parser = argparse.ArgumentParser(description="Provision or rotate a development partner credential.")
    parser.add_argument("partner_id", help="Stable partner ID, for example demo-partner")
    parser.add_argument("--rotate", action="store_true", help="Replace an existing credential")
    args = parser.parse_args()
    if not fullmatch(r"[a-z0-9][a-z0-9_-]{0,99}", args.partner_id):
        parser.error("Use 1–100 lowercase letters, digits, hyphens, or underscores for the partner ID.")

    try:
        with get_session_factory().begin() as db:
            credential = provision_partner(db, args.partner_id, rotate=args.rotate)
    except (SQLAlchemyError, ValueError, ImportError):
        parser.exit(1, "Partner credential could not be saved. Check the database configuration and migrations.\n")

    if credential is None:
        if args.rotate:
            parser.exit(1, "Partner has no credential. Provision it first.\n")
        parser.exit(1, "Partner already has a credential. Use --rotate to replace it.\n")

    # Standard output delivers the secret once to the caller, after the database commit.
    print(credential)


if __name__ == "__main__":
    main()
