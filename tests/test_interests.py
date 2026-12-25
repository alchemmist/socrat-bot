"""Independent interests, approval boundary, old callbacks and populated migration."""

import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from telegram.error import BadRequest

from socrat_bot import app
from socrat_bot import db as database
from socrat_bot.logic import alert_recipients, approve_alerts, ensure_user, vpn_audience
from socrat_bot.models import Base, User, UserInterest


@pytest.fixture(params=["sqlite", "postgres"])
def interests_store(request, monkeypatch):
    url = "sqlite://"
    if request.param == "postgres":
        url = os.environ.get("TEST_POSTGRES_URL")
        if not url:
            pytest.skip("requires disposable PostgreSQL")
        assert "test" in url
    engine = create_engine(
        url,
        **(
            {"connect_args": {"check_same_thread": False}, "poolclass": StaticPool}
            if url == "sqlite://"
            else {}
        ),
    )
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(
        database, "_Session", sessionmaker(engine, expire_on_commit=False)
    )
    monkeypatch.setenv("TELEGRAM_OWNER_ID", "1")
    with database.session() as db:
        ensure_user(db, 1)
        ensure_user(db, 2)
    yield request.param
    Base.metadata.drop_all(engine)
    engine.dispose()


def query(data, actor=2, chat=None, bot=None):
    return NS(
        data=data,
        from_user=NS(id=actor, username="test"),
        message=NS(chat_id=actor if chat is None else chat, reply_text=AsyncMock()),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        get_bot=lambda: bot or NS(send_message=AsyncMock()),
    )


def click(q):
    asyncio.run(app.on_callback(NS(callback_query=q), NS()))


def test_independent_flags_and_private_only(interests_store):
    click(query("interest:vpn:on"))
    q = query("interest:alerts:on")
    click(q)
    markup = q.edit_message_text.call_args.kwargs["reply_markup"]
    assert any("pending approval" in row[0].text for row in markup.inline_keyboard)
    with database.session() as db:
        user = ensure_user(db, 2)
        assert user.interested_in_vpn and user.interested_in_alerts
        assert not user.alerts_active and not user.alerts_approved
        assert user.role == "user"
        assert [u.telegram_id for u in vpn_audience(db)] == [2]
        assert [u.telegram_id for u in alert_recipients(db)] == [1]
        user.panel_client_id = "keep-panel"
    click(query("interest:vpn:off", chat=-20))
    click(query("interest:unknown:on"))
    with database.session() as db:
        assert ensure_user(db, 2).interested_in_vpn
        approve_alerts(db, 2)
    click(query("interest:vpn:off"))
    with database.session() as db:
        user = ensure_user(db, 2)
        assert not user.interested_in_vpn and user.alerts_active
        assert user.panel_client_id == "keep-panel"
        assert [u.telegram_id for u in vpn_audience(db)] == []
    click(query("interest:alerts:off"))
    with database.session() as db:
        user = ensure_user(db, 2)
        assert not user.alerts_active and user.alerts_approved
    bot = NS(send_message=AsyncMock())
    click(query("interest:alerts:on", bot=bot))
    assert bot.send_message.await_count == 0
    with database.session() as db:
        user = ensure_user(db, 2)
        assert user.alerts_active and not user.interested_in_vpn
        assert len(user.interests) == 2


def test_pending_opt_out_then_old_approval_never_subscribes(interests_store):
    click(query("interest:alerts:on"))
    click(query("interest:alerts:off"))
    click(query("al:ok:2", actor=1))
    with database.session() as db:
        user = ensure_user(db, 2)
        assert (
            user.alerts_approved
            and not user.interested_in_alerts
            and not user.alerts_active
        )
    click(query("interest:alerts:on"))
    with database.session() as db:
        assert ensure_user(db, 2).alerts_active


def test_callback_retry_is_not_a_toggle_and_does_not_duplicate_requests(
    interests_store,
):
    bot = NS(send_message=AsyncMock())
    q = query("interest:alerts:on", bot=bot)
    click(q)
    q.edit_message_text.side_effect = BadRequest("Message is not modified")
    click(q)
    assert bot.send_message.await_count == 1
    with database.session() as db:
        user = ensure_user(db, 2)
        assert user.interested_in_alerts and not user.alerts_active
        assert len([r for r in user.interests if r.topic == "alerts"]) == 1
    q = query("interest:vpn:on")
    click(q)
    q.edit_message_text.side_effect = BadRequest("Message is not modified")
    click(q)
    with database.session() as db:
        assert ensure_user(db, 2).interested_in_vpn


def test_start_keeps_flags_and_renders_all_registered_topics(
    interests_store, monkeypatch
):
    from socrat_bot import interests

    monkeypatch.setattr(
        interests,
        "INTERESTS",
        (*interests.INTERESTS, interests.Interest("future", "Future feature")),
    )
    with database.session() as db:
        user = ensure_user(db, 2)
        user.interested_in_vpn = True
        user.interested_in_alerts = True
        user.set_interest("future", True)
    msg = NS(reply_text=AsyncMock())
    update = NS(
        effective_user=NS(id=2, username=None), effective_chat=NS(id=2), message=msg
    )
    asyncio.run(app.on_start(update, NS(args=[])))
    body = msg.reply_text.call_args.args[0]
    assert "Welcome to Socrat Bot!" in body and "I'm interested in" in body
    assert "VPN:" not in body and "does not create" not in body
    keyboard = msg.reply_text.call_args.kwargs["reply_markup"]
    assert any("pending approval" in row[0].text for row in keyboard.inline_keyboard)
    assert [row[0].callback_data for row in keyboard.inline_keyboard] == [
        "interest:vpn:off",
        "interest:alerts:off",
        "interest:llm:on",
        "interest:cluster:on",
        "interest:wishlists:on",
        "interest:future:off",
    ]
    with database.session() as db:
        assert not ensure_user(db, 2).alerts_approved


def test_users_command_lists_one_interest(interests_store):
    with database.session() as db:
        owner = ensure_user(db, 1)
        owner.role = "owner"
        vpn = ensure_user(db, 2)
        vpn.username = "ada"
        vpn.interested_in_vpn = True
        vpn.interested_in_alerts = True
        llm = ensure_user(db, 3)
        llm.set_interest("llm", True)
    msg = NS(reply_text=AsyncMock())
    update = NS(effective_user=NS(id=1, username=None), message=msg)
    asyncio.run(app.on_users(update, NS()))
    keyboard = msg.reply_text.call_args.kwargs["reply_markup"]
    assert [row[0].callback_data for row in keyboard.inline_keyboard] == [
        "users:vpn",
        "users:alerts",
        "users:llm",
        "users:cluster",
        "users:wishlists",
    ]
    q = query("users:alerts", actor=1)
    click(q)
    assert (
        q.edit_message_text.call_args.args[0]
        == "Interested in Alerts: 2\n\u2022 1\n\u2022 @ada"
    )
    assert "reply_markup" not in q.edit_message_text.call_args.kwargs
    q = query("users:llm", actor=1)
    click(q)
    assert q.edit_message_text.call_args.args[0] == "Interested in LLM: 1\n\u2022 3"
    stranger = NS(reply_text=AsyncMock())
    asyncio.run(app.on_users(NS(effective_user=NS(id=2), message=stranger), NS()))
    assert "owner only" in stranger.reply_text.call_args.args[0].lower()


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_populated_interests_upgrade_and_legacy_bridge(tmp_path, backend):
    url = f"sqlite+pysqlite:///{tmp_path / 'interest_test.db'}"
    if backend == "postgres":
        url = os.environ.get("TEST_POSTGRES_URL")
        if not url:
            pytest.skip("requires disposable PostgreSQL")
        assert "test" in url
        cleanup = create_engine(url)
        Base.metadata.drop_all(cleanup)
        with cleanup.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
        cleanup.dispose()
    env = dict(os.environ, DATABASE_URL=url, PYTHONPATH=str(Path("src").resolve()))
    cmd = [sys.executable, "-m", "alembic"]

    def migrate(action, target):
        subprocess.run(cmd + [action, target], env=env, check=True, capture_output=True)

    migrate("upgrade", "0019_graph_source")
    engine = create_engine(url)
    rows = [
        (1, "owner", False, False, True),
        (2, "vpn", True, True, True),
        (3, "vpn", False, False, True),
        (4, "user", False, False, False),
    ]
    ids = {tid: uuid.uuid4().hex for tid, *_ in rows}
    with engine.begin() as conn:
        for tid, role, vpn, alerts, approved in rows:
            conn.execute(
                text(
                    "INSERT INTO users (id,telegram_id,role,panel_client_id,uses_vpn,alerts_enabled,alerts_approved,admin_level,receive_level,created_at) VALUES (:id,:tid,:role,'panel',:vpn,:alerts,:approved,20,20,CURRENT_TIMESTAMP)"
                ),
                {
                    "id": ids[tid],
                    "tid": tid,
                    "role": role,
                    "vpn": vpn,
                    "alerts": alerts,
                    "approved": approved,
                },
            )
    migrate("upgrade", "0020_user_interests")
    with sessionmaker(engine)() as db:
        users = list(db.scalars(select(User).order_by(User.telegram_id)))
        assert [
            (
                u.telegram_id,
                u.role,
                u.interested_in_vpn,
                u.alerts_active,
                u.alerts_approved,
            )
            for u in users
        ] == [
            (1, "owner", False, False, True),
            (2, "user", True, True, True),
            (3, "user", False, False, True),
            (4, "user", False, False, False),
        ]
        assert all(u.panel_client_id == "panel" for u in users)
        assert len(list(db.scalars(select(UserInterest)))) == 8
    if backend == "postgres":
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE users SET uses_vpn=true,alerts_enabled=true,alerts_approved=true WHERE telegram_id=4"
                )
            )
        with sessionmaker(engine)() as db:
            u = db.scalar(select(User).where(User.telegram_id == 4))
            assert u.interested_in_vpn and u.alerts_active
            u.interested_in_alerts = False
            db.commit()
        with engine.connect() as conn:
            assert (
                conn.scalar(
                    text("SELECT alerts_enabled FROM users WHERE telegram_id=4")
                )
                is False
            )
        with sessionmaker(engine)() as db:
            u = db.scalar(select(User).where(User.telegram_id == 3))
            u.interested_in_alerts = True
            db.commit()
        with engine.connect() as conn:
            assert (
                conn.scalar(
                    text("SELECT alerts_enabled FROM users WHERE telegram_id=3")
                )
                is True
            )
        # An unapproved user may select interest, but OLD code must not deliver.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE users SET alerts_enabled=false,alerts_approved=false WHERE telegram_id=4"
                )
            )
        with sessionmaker(engine)() as db:
            u = db.scalar(select(User).where(User.telegram_id == 4))
            u.interested_in_alerts = True
            db.commit()
        with engine.connect() as conn:
            assert (
                conn.scalar(
                    text("SELECT alerts_enabled FROM users WHERE telegram_id=4")
                )
                is False
            )
    migrate("downgrade", "0019_graph_source")
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT uses_vpn FROM users WHERE telegram_id=2"))
        assert conn.scalar(text("SELECT alerts_enabled FROM users WHERE telegram_id=2"))
    migrate("upgrade", "head")
    assert not {"uses_vpn", "alerts_enabled"} & {
        c["name"] for c in inspect(engine).get_columns("users")
    }
    with sessionmaker(engine)() as db:
        u = db.scalar(select(User).where(User.telegram_id == 2))
        u.set_interest("future-capability", True)
        u.interested_in_alerts = False
        db.commit()
        assert u.interested_in_vpn and u.alerts_approved and not u.alerts_active
    # Contract downgrade/re-upgrade restores rollback compatibility without
    # losing independent, unknown future topic flags or silently resubscribing.
    migrate("downgrade", "0020_user_interests")
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT uses_vpn FROM users WHERE telegram_id=2"))
        assert not conn.scalar(
            text("SELECT alerts_enabled FROM users WHERE telegram_id=2")
        )
    migrate("upgrade", "head")
    with sessionmaker(engine)() as db:
        u = db.scalar(select(User).where(User.telegram_id == 2))
        assert u.interested_in("future-capability")
        assert u.interested_in_vpn and u.alerts_approved and not u.alerts_active
    engine.dispose()


def test_wishlist_boundaries(interests_store, monkeypatch, tmp_path):
    import hmac
    import json

    from fastapi import HTTPException
    from telegram.error import RetryAfter, TimedOut

    from socrat_bot import wishlists as w

    monkeypatch.setattr(w, "ROOT", tmp_path)
    secret = b"x" * 32
    (tmp_path / "key").write_bytes(secret)
    subject = "a" * 64
    now = w.now() - 100
    bot = AsyncMock()
    with database.session() as db:
        ensure_user(db, 2)
        db.flush()
        db.add(
            w.IdentityLink(
                subject=subject, telegram_id=2, linked_ms=now - 10, version="b" * 32
            )
        )

    def dispatch(key, **data):
        body = json.dumps(
            dict(id=key * 32, subject=subject, created=now, sent=w.now(), **data)
        ).encode()
        with pytest.raises(HTTPException):
            w.authenticate(body, "forged")
        event = w.authenticate(body, hmac.digest(secret, body, "sha256").hex())
        return asyncio.run(w.process(event, bot))["status"]

    assert dispatch("0") == "skipped"
    with database.session() as db:
        ensure_user(db, 2).private_start_ms = now - 1
    assert dispatch("0") == "initialized"
    gift = {"owner": "Alice", "title": "<Tea>"}
    assert dispatch("1", **gift) == "sent"
    assert dispatch("1", **gift) == "duplicate"
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["chat_id"] == 2
    assert "&lt;Tea&gt;" in bot.send_message.await_args.kwargs["text"]
    bot.send_message.side_effect = RetryAfter(1)
    with pytest.raises(HTTPException):
        dispatch("2", **gift)
    bot.send_message.side_effect = None
    assert dispatch("2", **gift) == "sent"
    bot.send_message.side_effect = TimedOut()
    for _ in range(2):
        with pytest.raises(HTTPException):
            dispatch("3", **gift)
    assert bot.send_message.await_count == 4
    click(query("interest:wishlists:off", actor=2))
    assert dispatch("4") == "skipped"
    click(query("interest:wishlists:on", actor=2))
    assert dispatch("5", **gift) == "skipped"


def test_pairing(interests_store, monkeypatch, tmp_path):
    import hmac
    from fastapi import HTTPException
    from socrat_bot import identity as i, wishlists as w

    monkeypatch.setattr(w, "ROOT", tmp_path)
    key = b"p" * 32
    (tmp_path / "pairing").write_bytes(key)
    clock = w.now()
    monkeypatch.setattr(w, "now", lambda: clock)

    def run(action="status", version="", sub="a"):
        import hashlib, secrets

        token = secrets.token_urlsafe(32)
        cmd = i.Action(
            digest=hashlib.sha256(token.encode()).hexdigest()
            if action == "connect"
            else None,
            subject=sub * 64,
            label="Alice",
            action=action,
            version=version,
            sent=clock,
        )
        body = cmd.model_dump_json().encode()
        with pytest.raises(HTTPException):
            i.authenticate(body, "forged")
        return dict(
            i.signed_request(
                body, hmac.digest(key, body, "sha256").hex(), NS(username="DemoBot")
            ),
            token=token,
        )

    def open_link(chat, result):
        with database.session() as db:
            ensure_user(db, chat).private_start_ms = clock
            return i.prompt(db, chat, result["token"])[1]

    result = run("connect")
    assert result["pending"] and not result["linked"]
    assert open_link(2, result) and not open_link(3, result)
    assert "no longer" in i.decide(3, "yes", result["version"])
    assert not run()["linked"]
    assert "connected" in i.decide(2, "yes", result["version"])
    assert not open_link(2, result) and run()["enabled"]
    with pytest.raises(HTTPException):
        run("disconnect", result["version"])
    other = run("connect", sub="b")
    open_link(2, other)
    assert "Already" in i.decide(2, "yes", other["version"])
    with database.session() as db:
        remove_token = db.get(i.IdentityLink, "a" * 64).remove_token
    off = run("disable", run()["version"])
    assert not off["enabled"]
    assert "disconnected" in i.decide(2, "remove", remove_token)
    assert "Wishlist connected" in i.decide(2, "yes", other["version"])
    assert run("disconnect", run(sub="b")["version"], sub="b")["linked"] is False
    result = run("connect", run()["version"])
    open_link(2, result)
    clock += 600001
    assert "no longer" in i.decide(2, "yes", result["version"])
    result = run("connect", run()["version"])
    open_link(2, result)
    i.decide(2, "yes", result["version"])
    assert run()["linked"] and not run()["enabled"]
    assert not run("disconnect", run()["version"])["linked"]


def test_legacy_pairing_preview(interests_store, monkeypatch):
    import json
    from socrat_bot import import_links as legacy

    now = legacy.now()
    entry = dict(
        subject="a" * 64, telegram_id=9, verified_ms=now, private_start_ms=now - 1
    )

    def snapshot(*links):
        return json.dumps(dict(expires_ms=now + 60000, links=links)).encode()

    with database.session() as db:
        ensure_user(db, 9).set_interest("wishlists", False)
    import hashlib

    batch = snapshot(entry, dict(entry, subject="b" * 64, telegram_id=10))
    with pytest.raises(ValueError, match="Unknown user"):
        legacy.import_links(batch, hashlib.sha256(batch).hexdigest())
    with database.session() as db:
        assert db.get(legacy.IdentityLink, entry["subject"]) is None
        assert ensure_user(db, 9).private_start_ms is None
    raw = snapshot(entry)
    with pytest.raises(ValueError):
        legacy.import_links(snapshot(entry, entry))
    count, digest = legacy.import_links(raw)
    assert count == 1
    with pytest.raises(ValueError):
        legacy.import_links(raw, "wrong")
    with monkeypatch.context() as patch:
        ticks = iter([now, now + 100])
        patch.setattr(legacy, "now", lambda: next(ticks))
        legacy.import_links(raw, digest)
    with database.session() as db:
        imported = db.get(legacy.IdentityLink, "a" * 64)
        assert imported.telegram_id == 9 and imported.remove_token
        assert imported.linked_ms == now + 100
        assert not ensure_user(db, 9).interested_in("wishlists")
    with pytest.raises(ValueError):
        legacy.import_links(raw, digest)


def test_telegram_pairing_handlers(interests_store):
    import hashlib
    from socrat_bot import identity, wishlists

    action = identity.Action(
        subject="d" * 64,
        label="Example",
        action="connect",
        version="",
        digest=hashlib.sha256(b"example").hexdigest(),
        sent=wishlists.now(),
    )
    identity.manage(action, "DemoBot")
    user = NS(id=77, username="sample")
    update = NS(effective_user=user, effective_chat=NS(id=user.id), message=AsyncMock())
    asyncio.run(app.on_start(update, NS(args=["wl_example"])))
    markup = update.message.reply_text.await_args.kwargs["reply_markup"]
    query = NS(
        from_user=user,
        message=NS(chat=NS(id=77, type="private")),
        data=markup.inline_keyboard[0][0].callback_data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    status = action.model_copy(update={"action": "status", "digest": None})
    assert not identity.manage(status, None)["linked"]
    asyncio.run(app.on_callback(NS(callback_query=query), NS()))
    before = identity.manage(status, None)
    assert before["linked"]

    query.message.chat_id = user.id
    query.data = "interest:wishlists:off"
    asyncio.run(app.on_callback(NS(callback_query=query), NS()))
    from fastapi import HTTPException

    stale = status.model_copy(update={"action": "enable", "version": before["version"]})
    with pytest.raises(HTTPException) as conflict:
        identity.manage(stale, None)
    assert conflict.value.status_code == 409
    assert not identity.manage(status, None)["enabled"]
    refreshed = query.edit_message_text.await_args.kwargs["reply_markup"]
    query.data = refreshed.inline_keyboard[-1][0].callback_data
    assert query.data.startswith("wl:remove:")
    asyncio.run(app.on_callback(NS(callback_query=query), NS()))
    assert not identity.manage(status, None)["linked"]
