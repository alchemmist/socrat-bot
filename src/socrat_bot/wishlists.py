"""Private, signed notifications. Never resolve a person by username or chat input."""

import hmac
import time
from html import escape
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, select
from telegram.error import Forbidden, RetryAfter, TelegramError

from .db import session
from .models import User, WishlistReceipt

ROOT = Path("/run/notify")
DAY = 86400_000


def now():
    return time.time_ns() // 1_000_000


class Event(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    subject: str = Field(pattern=r"^[a-f0-9]{64}$")
    created: int
    sent: int
    owner: str | None = Field(default=None, min_length=1, max_length=256)
    title: str | None = Field(default=None, min_length=1, max_length=120)


class Link(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    subject: str = Field(pattern=r"^[a-f0-9]{64}$")
    telegram_id: int = Field(gt=0)
    linked_ms: int = Field(gt=0)
    private_start_ms: int | None = Field(default=None, gt=0)


class Directory(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expires_ms: int
    links: list[Link]


def authenticate(body, signature):
    try:
        secret = (ROOT / "key").read_bytes()
    except OSError:
        raise HTTPException(503, "Unavailable") from None
    if len(secret) < 32 or not hmac.compare_digest(
        hmac.digest(secret, body, "sha256").hex().encode(), signature.encode()
    ):
        raise HTTPException(401, "Unauthorized")
    try:
        event = Event.model_validate_json(body)
    except ValidationError:
        raise HTTPException(400, "Invalid event") from None
    if (
        abs(now() - event.sent) > 60_000
        or event.created > event.sent
        or bool(event.owner) != bool(event.title)
    ):
        raise HTTPException(400, "Invalid event")
    return event


def resolve(subject):
    try:
        directory = Directory.model_validate_json((ROOT / "links.json").read_bytes())
    except (OSError, ValidationError):
        raise HTTPException(503, "Identity unavailable") from None
    if directory.expires_ms <= now():
        raise HTTPException(503, "Identity expired")
    matches = [link for link in directory.links if link.subject == subject]
    if (
        len(matches) == 1
        and sum(link.telegram_id == matches[0].telegram_id for link in directory.links)
        == 1
    ):
        return matches[0]
    return None


async def process(event, bot):
    link = resolve(event.subject)
    if not link or event.created < max(now() - DAY, link.linked_ms):
        return {"status": "skipped"}
    with session() as db:
        person = db.scalar(
            select(User).where(User.telegram_id == link.telegram_id).with_for_update()
        )
        if not person:
            return {"status": "skipped"}
        started = link.private_start_ms or person.private_start_ms
        if not started or started > event.created:
            return {"status": "skipped"}
        if not any(row.topic == "wishlists" for row in person.interests):
            person.set_interest("wishlists", True)
        if (
            not person.interested_in("wishlists")
            or (person.wishlist_since_ms or 0) > event.created
        ):
            return {"status": "skipped"}
        if not event.title:
            return {"status": "initialized"}
        receipt = db.get(WishlistReceipt, event.id)
        if receipt:
            if not receipt.confirmed:
                raise HTTPException(503, "Delivery uncertain")
            return {"status": "duplicate"}
        if bot is None:
            raise HTTPException(503, "Bot unavailable")
        db.execute(
            delete(WishlistReceipt).where(WishlistReceipt.created < now() - 2 * DAY)
        )
        db.add(WishlistReceipt(event_id=event.id, created=event.created))
    url = "https://wishlist.alchemmist.xyz/" + quote(event.owner, safe="")
    text = f'<a href="{url}">{escape(event.owner)}</a> added a wish: <b>{escape(event.title)}</b>'
    try:
        await bot.send_message(
            chat_id=link.telegram_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Forbidden:
        status = "skipped"
    except RetryAfter:
        with session() as db:
            db.execute(
                delete(WishlistReceipt).where(WishlistReceipt.event_id == event.id)
            )
        raise HTTPException(503, "Retry later") from None
    except TelegramError:
        raise HTTPException(503, "Unconfirmed delivery") from None
    else:
        status = "sent"
    with session() as db:
        db.get(WishlistReceipt, event.id).confirmed = True
    return {"status": status}
