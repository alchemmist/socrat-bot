"""Private account pairing. Never log codes, URLs, signed bodies or callbacks."""

import hashlib
import hmac
import secrets
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard

from . import wishlists
from .db import session
from .models import IdentityLink, User


class Action(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    subject: str = Field(pattern=r"^[a-f0-9]{64}$")
    label: str = Field(min_length=1, max_length=256)
    action: Literal["status", "connect", "cancel", "disconnect", "enable", "disable"]
    version: str = Field(pattern=r"^([a-f0-9]{32})?$")
    sent: int
    digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def authenticate(body, signature):
    try:
        key = (wishlists.ROOT / "pairing").read_bytes()
    except OSError:
        raise HTTPException(503) from None
    if len(key) < 32 or not hmac.compare_digest(
        hmac.digest(key, body, "sha256").hex().encode(), signature.encode()
    ):
        raise HTTPException(401)
    try:
        action = Action.model_validate_json(body)
    except ValidationError:
        raise HTTPException(400) from None
    if (action.action == "connect") != bool(action.digest) or abs(
        wishlists.now() - action.sent
    ) > 60000:
        raise HTTPException(400)
    return action, key


def signed_request(body, signature, bot):
    action, key = authenticate(body, signature)
    name = bot.username if bot and action.action == "connect" else None
    result = manage(action, name)
    if name:
        result["proof"] = hmac.digest(
            key, b"bot:" + body + b":" + name.encode(), "sha256"
        ).hex()
    return result


def clear(link):
    # Keep a version tombstone: a stale signed request cannot recreate a pairing.
    link.version = secrets.token_hex(16)
    link.digest = link.label = link.expires = link.candidate = None
    link.telegram_id = link.linked_ms = link.remove_token = None


def lock_preference_link(db, chat):
    # Always lock identity before ensure_user, as in signed account actions.
    return db.scalar(
        select(IdentityLink).where(IdentityLink.telegram_id == chat).with_for_update()
    )


def person(db, chat):
    return db.scalar(select(User).where(User.telegram_id == chat).with_for_update())


def manage(action, bot_name):
    try:
        with session() as db:
            link = db.get(IdentityLink, action.subject, with_for_update=True)
            if action.action != "status" and action.version != (
                link.version if link else ""
            ):
                raise HTTPException(409)
            if link and link.expires and link.expires <= wishlists.now():
                clear(link)
            user = person(db, link.telegram_id) if link and link.telegram_id else None
            extra = {}
            if action.action == "connect" and not user:
                if not bot_name:
                    raise HTTPException(503)
                if not link:
                    link = IdentityLink(subject=action.subject)
                    db.add(link)
                clear(link)
                link.digest = action.digest
                link.label = action.label
                link.expires = wishlists.now() + 600000
                extra["bot"] = bot_name
            elif action.action == "disconnect" and user:
                clear(link)
                user = None
            elif action.action == "cancel" and link and not user:
                clear(link)
            elif action.action in ("enable", "disable") and user:
                enabled = action.action == "enable"
                if enabled != user.interested_in("wishlists"):
                    user.set_interest("wishlists", enabled)
                    user.wishlist_since_ms = wishlists.now()
                link.version = secrets.token_hex(16)
            elif action.action != "status":
                raise HTTPException(409)
            return dict(
                version=link.version if link else "",
                linked=bool(user),
                pending=bool(link and link.expires),
                username=user.username if user else None,
                enabled=bool(user and user.interested_in("wishlists")),
                **extra,
            )
    except IntegrityError:
        raise HTTPException(409) from None


def prompt(db, chat, token):
    digest = hashlib.sha256(token.encode()).hexdigest()
    link = db.scalar(
        select(IdentityLink).where(IdentityLink.digest == digest).with_for_update()
    )
    if (
        not link
        or link.expires is None
        or link.expires <= wishlists.now()
        or link.candidate not in (None, chat)
    ):
        return "This link is invalid or expired. Open Notifications in Wishlist.", None
    link.candidate = chat
    return (
        f"Connect your Telegram to Wishlist /{link.label}? Only confirm if you requested this for your own account. Your Telegram username will be visible there. New wishes from saved lists will follow your notification preferences.",
        Keyboard(
            [
                [
                    Button("Connect", callback_data="wl:yes:" + link.version),
                    Button("Cancel", callback_data="wl:no:" + link.version),
                ]
            ]
        ),
    )


ALREADY_CONNECTED = "Already connected. Disconnect your other Wishlist via /start first."


def decide(chat, op, version):
    invalid = "This request is no longer available."
    try:
        with session() as db:
            token = IdentityLink.remove_token if op == "remove" else IdentityLink.version
            link = db.scalar(
                select(IdentityLink)
                .where(token == version)
                .with_for_update()
            )
            if not link:
                return invalid
            if op == "remove" and link.telegram_id == chat:
                clear(link)
                return "Wishlist disconnected."
            if (
                link.candidate != chat
                or not link.expires
                or link.expires <= wishlists.now()
                or op not in ("yes", "no")
            ):
                return invalid
            if op == "no":
                clear(link)
                return "Connection cancelled."
            user = person(db, chat)
            if not user or not user.private_start_ms:
                return invalid
            if db.scalar(select(IdentityLink).where(IdentityLink.telegram_id == chat)):
                return ALREADY_CONNECTED
            clear(link)
            link.remove_token = secrets.token_hex(16)
            link.telegram_id = chat
            link.linked_ms = wishlists.now()
            if not any(row.topic == "wishlists" for row in user.interests):
                user.set_interest("wishlists", True)
            return "Wishlist connected. Manage notifications in /start or Wishlist."
    except IntegrityError:
        return invalid


async def callback(query):
    if (
        not query.message
        or query.message.chat.id != query.from_user.id
        or query.message.chat.type != "private"
    ):
        await query.answer("Private chat only.")
        return
    _, op, version = query.data.split(":", 2)
    result = decide(query.from_user.id, op, version)
    if result == ALREADY_CONNECTED:
        await query.answer(result, show_alert=True)
        return
    await query.answer()
    await query.edit_message_text(result)
