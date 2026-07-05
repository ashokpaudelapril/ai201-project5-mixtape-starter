"""
tests/test_feed.py — Mixtape

Tests for the "Friends Listening Now" feed logic.
"""

import pytest
from datetime import datetime, timedelta, timezone
from app import create_app, db
from models import User, Song, ListeningEvent, friendships
from services.feed_service import get_friends_listening_now


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def seed_friends(app):
    """Create a user with a friend who listened recently and a friend who listened hours ago."""
    with app.app_context():
        me = User(username="me", email="me@example.com")
        recent_friend = User(username="recent_friend", email="rf@example.com")
        stale_friend = User(username="stale_friend", email="sf@example.com")
        db.session.add_all([me, recent_friend, stale_friend])
        db.session.flush()

        for friend in (recent_friend, stale_friend):
            db.session.execute(friendships.insert().values(user_id=me.id, friend_id=friend.id))
            db.session.execute(friendships.insert().values(user_id=friend.id, friend_id=me.id))

        recent_song = Song(title="Recent Song", artist="X", shared_by=me.id)
        stale_song = Song(title="Stale Song", artist="X", shared_by=me.id)
        db.session.add_all([recent_song, stale_song])
        db.session.flush()

        now = datetime.now(timezone.utc)
        db.session.add(ListeningEvent(
            user_id=recent_friend.id, song_id=recent_song.id,
            listened_at=now - timedelta(minutes=10),
        ))
        db.session.add(ListeningEvent(
            user_id=stale_friend.id, song_id=stale_song.id,
            listened_at=now - timedelta(hours=2),
        ))
        db.session.commit()

        yield {"me": me, "recent_friend": recent_friend, "stale_friend": stale_friend}


def test_listening_now_excludes_friend_from_hours_ago(app, seed_friends):
    """
    A friend who listened 2 hours ago should NOT appear in "Friends Listening
    Now" — only genuinely-recent listens should. Regression test for the bug
    where a 24-hour RECENT_THRESHOLD let hours-old listens masquerade as "now".
    """
    with app.app_context():
        me_id = seed_friends["me"].id
        feed = get_friends_listening_now(me_id)
        usernames = [entry["friend"]["username"] for entry in feed]
        assert "recent_friend" in usernames
        assert "stale_friend" not in usernames


def test_listening_now_returns_empty_for_no_friends(app):
    """A user with no friends gets an empty feed."""
    with app.app_context():
        user = User(username="loner", email="loner@example.com")
        db.session.add(user)
        db.session.commit()
        feed = get_friends_listening_now(user.id)
        assert feed == []
