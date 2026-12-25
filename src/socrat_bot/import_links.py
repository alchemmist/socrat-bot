"""One-off offline import of independently verified, approved legacy pairs."""

import argparse
import hashlib
import secrets
import sys

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from .db import session
from .models import IdentityLink, User
from .wishlists import now


class Evidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    subject: str = Field(pattern=r"^[a-f0-9]{64}$")
    telegram_id: int = Field(gt=0)
    private_start_ms: int = Field(gt=0)
    verified_ms: int = Field(gt=0)


class Snapshot(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expires_ms: int
    links: list[Evidence] = Field(min_length=1)


def import_links(raw, approved_hash=None):
    checksum = hashlib.sha256(raw).hexdigest()
    if approved_hash is not None and approved_hash != checksum:
        raise ValueError("Wrong snapshot")
    snapshot = Snapshot.model_validate_json(raw)
    timestamp = now()
    if snapshot.expires_ms <= timestamp:
        raise ValueError("Expired")
    subjects = {entry.subject for entry in snapshot.links}
    chats = {entry.telegram_id for entry in snapshot.links}
    if len(subjects) != len(snapshot.links) or len(chats) != len(subjects):
        raise ValueError("Ambiguous")
    with session() as db:
        if db.scalar(
            select(IdentityLink).where(
                IdentityLink.subject.in_(subjects) | IdentityLink.telegram_id.in_(chats)
            )
        ):
            raise ValueError("Conflict")
        locked = []
        for entry in sorted(snapshot.links, key=lambda item: item.telegram_id):
            if (
                not timestamp - 86400000 <= entry.verified_ms <= timestamp
                or entry.private_start_ms > entry.verified_ms
            ):
                raise ValueError("Invalid evidence")
            user = db.scalar(
                select(User)
                .where(User.telegram_id == entry.telegram_id)
                .with_for_update()
            )
            if not user:
                raise ValueError("Unknown user")
            locked.append((entry, user))
        linked_ms = now()
        if snapshot.expires_ms <= linked_ms:
            raise ValueError("Expired")
        if approved_hash is not None:
            for entry, user in locked:
                user.private_start_ms = user.private_start_ms or entry.private_start_ms
                db.add(
                    IdentityLink(
                        subject=entry.subject,
                        telegram_id=entry.telegram_id,
                        linked_ms=linked_ms,
                        remove_token=secrets.token_hex(16),
                        version=secrets.token_hex(16),
                    )
                )
    return len(subjects), checksum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply-reviewed-sha256")
    args = parser.parse_args()
    try:
        count, digest = import_links(
            sys.stdin.buffer.read(), args.apply_reviewed_sha256
        )
    except Exception:
        raise SystemExit(
            "Import rejected. Check evidence, conflicts and database state before retrying."
        ) from None
    print(
        "Applied" if args.apply_reviewed_sha256 else "Preview",
        count,
        "links; SHA256",
        digest,
    )


if __name__ == "__main__":
    main()
