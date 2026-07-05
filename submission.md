# Mixtape Bug Hunt — Submission

## AI Usage

I used Claude (via Claude Code) throughout this project for codebase orientation, tracing, and debugging — not for guessing fixes before reading the code.

**Codebase orientation:** I had the assistant read `app.py`, `models.py`, all four `routes/` files, all five `services/` files, and `seed_data.py` in full, then asked it to describe each file's responsibility and trace the "add song to playlist → notify sharer" data flow end to end (which route calls which service function, in what order, what gets written to the DB, and how the notification gets created). That trace became the "Data flow" section of the codebase map above. I verified it against the actual source rather than taking it at face value — it matched.

**Investigation and tracing:** For each bug, I had the assistant read the relevant service function and, where a hint pointed at a specific mechanism (e.g., "the bug is conditional" for Issue #3, "compare the working notification pattern line-by-line" for Issue #4), used that hint to direct a targeted comparison rather than open-ended guessing. For Issue #1, the assistant flagged that `today.weekday() != 6` had no logical connection to a "was this a consecutive day?" check — I confirmed independently by checking that `datetime.weekday()` returns 6 for Sunday.

**Where the assistant's initial hypothesis was wrong and I had to dig further:** For Issue #3, the natural reading of `search_songs()` — an `outerjoin` against `song_tags` with no `.distinct()` — strongly suggested duplicate rows for multi-tag songs, and I initially assumed this was confirmed. But when I actually ran the existing test suite, all of `tests/test_search.py` passed, including the tests explicitly written to catch this duplication. Rather than accept the assumption, I had the assistant verify empirically: it compared raw SQL output (3 duplicate rows for a 3-tag song) against the actual `db.session.query(Song).all()` call (1 row) and against SQLAlchemy 2.0-style `select()` (3 rows, matching raw SQL). This showed that the specific SQLAlchemy legacy `Query` API in the installed dependency versions auto-deduplicates full-entity results by primary key, so the bug as originally written doesn't manifest in this environment. This was the one place where "read the code and form a hypothesis" wasn't enough — it took actually running comparable queries to find out the hypothesis was incomplete. I documented this as an investigated-but-not-reproduced issue rather than forcing a fix for behavior I couldn't observe.

**Reproduction scripts:** For Issues #2 and #4, which had no failing tests to lean on, I had the assistant write small standalone scripts (using `create_app()` and calling service functions directly) to reproduce the reported behavior against both the seeded dev database and controlled in-memory fixtures, before any fix was written. For Issue #2 specifically, the first repro attempt (checking that a 30-hour-old event was excluded) passed, which initially looked like there was no bug — but checking the seeded dev database directly against a real friend relationship (`darius` → `nova`) surfaced that a 2-hour-old event was incorrectly showing up, which pointed to the threshold value itself (24 hours) being wrong, not the boundary comparison logic.

**Verification discipline:** After each fix, I ran the full test suite to check for regressions, and for the Issue #2 fix I explicitly reverted the change temporarily to confirm the new regression test (`tests/test_feed.py`) actually fails against the old, buggy threshold — not just that it passes with the fix in place.

---

## Codebase Map

### Main files and their roles

- **`app.py`** — Flask application factory (`create_app`). Configures the SQLAlchemy database URI (SQLite by default, overridable via `DATABASE_URL`), initializes the `db` extension, registers the four route blueprints (`songs`, `playlists`, `users`, `feed`), and calls `db.create_all()` on startup.
- **`models.py`** — Defines all SQLAlchemy models: `User`, `Tag`, `Song`, `ListeningEvent`, `Rating`, `Playlist`, `Notification`. Also defines three association tables:
  - `friendships` — symmetric many-to-many self-join on `User` (friendship rows are inserted in both directions, e.g. nova→darius and darius→nova).
  - `song_tags` — many-to-many between `Song` and `Tag`.
  - `playlist_entries` — many-to-many between `Playlist` and `Song`, but with extra columns (`position`, `added_by`, `added_at`) — songs in a playlist have an explicit order, not just insertion order.
- **`routes/`** — Thin HTTP layer. Each route parses the request (query params / JSON body), calls into a service function, and formats the response as JSON. No business logic lives here.
  - `songs.py` — search, get song detail, rate a song, record a listen.
  - `playlists.py` — create playlist, get playlist detail, get/add playlist songs.
  - `users.py` — get user, get streak, get/mark notifications.
  - `feed.py` — "listening now" and general activity feed.
- **`services/`** — All business logic. Routes always delegate immediately to a service function.
  - `streak_service.py` — listening streak increment/reset logic (`record_listening_event`, `update_listening_streak`, `get_streak`).
  - `feed_service.py` — "Friends Listening Now" (last 24h, deduped to one song per friend) and the general activity feed (last N events, no recency filter).
  - `search_service.py` — song search by title/artist substring match, joined against tags.
  - `notification_service.py` — creates notifications (`create_notification`), and is also where the domain actions that *trigger* notifications live: `add_to_playlist` and `rate_song`.
  - `playlist_service.py` — playlist CRUD/read logic, including fetching a playlist's songs in position order.
- **`tests/`** — `test_streaks.py`, `test_search.py`, `test_playlists.py` — existing test coverage for three of the five buggy areas (no test file for feed or notifications yet).
- **`seed_data.py`** — Wipes and repopulates the DB with 5 users (with a friendship graph), 25 songs (deliberately split into 0-tag / 1-tag / 3+-tag groups), 3 playlists, a mix of recent (~10-30 min old) and older (1-14 day old) listening events, pre-set streak values, and one existing "song added to playlist" notification. The comments in this file are a strong hint about which data exercises which bug (e.g. "songs with 3+ tags — these expose Issue #3").

### Data flow — a friend adds your shared song to a playlist (working notification path)

1. Client calls `POST /playlists/<playlist_id>/songs` with `{song_id, added_by}`.
2. `routes/playlists.py:add_song` validates the body and calls `notification_service.add_to_playlist(playlist_id, song_id, added_by)`.
3. `add_to_playlist` (in `services/notification_service.py`) looks up the `Song`, the adding `User`, and the `Playlist` (raising `ValueError` → 400 if any are missing).
4. If the song isn't already in `playlist.songs`, it appends it (writing a row into the `playlist_entries` association table) and commits.
5. If the adder isn't the same person who originally shared the song (`song.shared_by != added_by_user_id`), it calls `create_notification(user_id=song.shared_by, notification_type="song_added_to_playlist", body=...)`, which inserts a `Notification` row for the original sharer and commits.
6. The sharer later fetches notifications via `GET /users/<user_id>/notifications` → `routes/users.py:notifications` → `notification_service.get_notifications`.

This is the **working** version of the "notify the original sharer" pattern. Rating a song (`rate_song`, also in `notification_service.py`) follows steps 1-4 conceptually (validate, look up song/rater, write the `Rating` row, commit) but has no equivalent step 5 — it never calls `create_notification`. That asymmetry is the shape of Issue #4.

### Patterns noticed

- **Routes are thin, services own all logic.** Every route function's body is: parse request → call one service function → serialize result / catch `ValueError` as a 400/404. No query logic or validation beyond presence-checks lives in `routes/`.
- **`ValueError` is the universal "not found / invalid input" signal.** Services raise `ValueError` for missing rows or bad input; routes uniformly catch it and turn it into a 400 or 404 JSON response. There's no custom exception hierarchy.
- **UUIDs everywhere.** Every model's primary key is a string UUID (`generate_uuid()`), not an autoincrementing integer.
- **Association tables carry extra metadata beyond a plain join.** `playlist_entries` isn't a bare many-to-many link — it carries `position` (ordering), `added_by`, and `added_at`, which is necessary context for both Issue #5 (ordering/last-song) and Issue #4 (who added vs. who shared).
- **Datetime handling is timezone-aware throughout application code** (`datetime.now(timezone.utc)`), but SQLite's storage of `DateTime` columns is a place worth double-checking when tracing date/boundary bugs (Issues #1, #2).
- **Seed data is intentionally hand-crafted to expose specific bugs** (multi-tag songs for #3, a mix of recent/stale listening events for #2, pre-set streak values for #1) rather than being random — worth reading before assuming what data condition is needed to reproduce something.

---

## Root Cause Analysis Entries

### Issue #1 — My listening streak keeps resetting

**How I reproduced it:** Ran the existing `tests/test_streaks.py` suite. `test_streak_increments_on_sunday` failed: it listens on a Saturday (streak → 1), then on the following Sunday, and asserts the streak becomes 2. Instead it stayed at 1. Also verified this directly by calling `update_listening_streak()` with a Saturday timestamp followed by a Sunday timestamp exactly one calendar day later.

**How I found the root cause:** `streak_service.py` is a small, single-purpose file — `update_listening_streak()` is the only place streak math happens. Reading it top-to-bottom, the branch that handles consecutive-day listens is:
```python
elif days_since_last == 1 and today.weekday() != 6:
    user.listening_streak += 1
else:
    user.listening_streak = 1
```
`days_since_last == 1` already means "the user listened exactly one calendar day after their last listen" — that's the entire condition needed to detect a consecutive day. The extra `and today.weekday() != 6` had no legitimate purpose relative to that check, and `weekday() == 6` is Sunday in Python's convention. That's the moment I was confident this was the bug, not just a suspicious area: there's no reason a "was this consecutive?" check should ever special-case one specific day of the week.

**The root cause:** The consecutive-day increment branch explicitly excluded Sundays via `today.weekday() != 6`. Python's `datetime.weekday()` returns `6` for Sunday. So any time a user's streak would have correctly incremented on a Sunday (because they listened both Saturday and Sunday), the `and today.weekday() != 6` condition evaluated to `False`, the `elif` was skipped, and execution fell into the `else` branch, which reset `listening_streak` to `1` instead of incrementing it. Users who listened every day, including Sundays, saw their streak silently reset every week.

**My fix and side-effect check:** Removed the `and today.weekday() != 6` clause so the branch is just `elif days_since_last == 1:`. This is the smallest possible change — the `days_since_last == 0` (same-day, no-op) and `else` (gap of 2+ days, reset to 1) branches were already correct and untouched. Ran the full `tests/test_streaks.py` suite afterward (new-user start, consecutive-day increment, same-day no-op, multi-day-gap reset, and the Sunday case) — all 5 pass. Also reran the full project test suite (`pytest tests/`) to confirm no other test regressed.

---

### Issue #5 — The last song in a playlist never shows up

**How I reproduced it:** Ran `tests/test_playlists.py`. `test_playlist_returns_all_songs` failed — a 5-song playlist fixture returned only 4 songs from `get_playlist_songs()`. `test_playlist_returns_songs_in_order` failed too, missing exactly "Track 5" (the last one by position) from its expected list.

**How I found the root cause:** `playlist_service.py` is short and the failing function is `get_playlist_songs()`. The query itself (`join` on `playlist_entries`, filtered by `playlist_id`, ordered ascending by `position`) is correct and returns all rows in the right order — I confirmed this by checking the query is a plain `.all()` with no `LIMIT`. The bug was in the very last line of the function:
```python
return [song.to_dict() for song in songs[:-1]]
```
`songs[:-1]` slices off the last element of an already-correctly-ordered list. That line is the exact and only cause — no other part of the function needed to change.

**The root cause:** After fetching songs in correct position order, the return statement used the Python slice `songs[:-1]`, which always drops the last item in the list regardless of playlist length or content. Since the list was already ordered ascending by `position`, the dropped item was always the last song in the playlist. The function's own docstring ("Note: This function returns all songs in the playlist") was even inconsistent with what the code actually did — a good sign the slice was an unintentional leftover rather than deliberate behavior.

**My fix and side-effect check:** Changed `songs[:-1]` to `songs`, so all fetched songs are returned. Verified with `tests/test_playlists.py` — all 3 tests pass, including the empty-playlist case (`songs[:-1]` on an empty list is still `[]`, so that edge case was never affected either way, and remains correct). Also checked `routes/playlists.py:get_songs`, which just forwards this list and reports `count = len(songs)` — no other code depended on the old off-by-one behavior.

---

### Issue #4 — I got notified when a friend added my song to a playlist but not when they rated it

**How I reproduced it:** Wrote a short script calling `notification_service.rate_song(rater_id, song_id, score)` for a song shared by a different user, then checked `get_notifications(sharer_id)` before and after. Notification count stayed at 0 after the rating — no notification was ever created, confirming the reported behavior.

**How I found the root cause:** Per the hint, I compared the working notification path (`add_to_playlist`) line-by-line against the broken one (`rate_song`), both in `notification_service.py`. `add_to_playlist` follows this shape: validate inputs → perform the domain action (append song to playlist) → commit → **if the actor isn't the original sharer, call `create_notification(...)`**. `rate_song` follows the same shape up through validate → perform the domain action (create/update the `Rating` row) → commit — and then just `return rating`. There is no call to `create_notification` anywhere in `rate_song`. This wasn't a typo in an existing condition (like Issue #1) — the notification step doesn't exist at all for this code path.

**The root cause:** `rate_song()` was never wired up to the notification system. Every other "friend interacts with your shared song" action (`add_to_playlist`) had a final step that created a `Notification` for the song's original sharer; `rate_song()` was missing that equivalent step entirely. This is architectural, not a broken condition — the pattern simply wasn't implemented for ratings.

**My fix and side-effect check:** Added the same pattern used in `add_to_playlist` to the end of `rate_song()`, after the commit: if `song.shared_by != user_id` (so rating your own shared song doesn't notify yourself), call `create_notification(user_id=song.shared_by, notification_type="song_rated", body=...)`. Verified with a script: rating a friend's shared song now produces exactly one `song_rated` notification for the sharer; rating your own shared song still produces zero notifications (self-notify guard works, mirroring the existing guard in `add_to_playlist`). Reran the full test suite — all 15 tests still pass, since no existing test covered `rate_song`'s notification behavior (a gap in coverage, though not one I introduced).

---

### Issue #2 — Friends Listening Now shows people from yesterday

**How I reproduced it:** Called `feed_service.get_friends_listening_now()` against the seeded dev database for `darius`, whose friend `nova` has a listening event from ~2 hours before "now" (from `seed_data.py`'s "older events" block) but nothing more recent. The feed returned `nova` as if she were currently listening, alongside a genuinely-recent friend. I then wrote an isolated in-memory repro: one friend with an event 10 minutes old, another with an event 30 hours old — the 30-hour-old event was correctly excluded, which showed the bug wasn't a broken boundary check so much as the boundary being set too wide (anything under 24h old passed).

**How I found the root cause:** `feed_service.py` defines `RECENT_THRESHOLD = timedelta(hours=24)` at module level, used to build `cutoff = now - RECENT_THRESHOLD`, then filters `ListeningEvent.listened_at >= cutoff`. The filter logic and the ordering/dedup-by-most-recent-friend logic below it are both correct — I confirmed with a raw-SQL comparison that the `>=` comparison behaves as expected at real boundaries. The `seed_data.py` comments were the deciding clue: it explicitly separates events into "within the past 30 minutes — should appear in 'listening now'" versus a separate "older events" block starting at 2 hours old that "should NOT appear... after fix." A 24-hour window is wide enough to include both groups, which is exactly the "shows people from yesterday" symptom — someone who listened hours ago (well outside what a "right now" feed should show) still passes a same-day, 24-hour-wide filter.

**The root cause:** `RECENT_THRESHOLD` was set to 24 hours, which is much too generous for a feature framed as "listening now." The filter itself works correctly, but the threshold value meant any event from the last 24 hours (including several hours ago) counted as "now," letting stale listens surface as if they were live. This isn't a boundary-arithmetic bug like Issue #1 — the comparison is right, the threshold constant is wrong.

**My fix and side-effect check:** Changed `RECENT_THRESHOLD` from `timedelta(hours=24)` to `timedelta(minutes=30)`, matching the window the seed data comments describe as genuinely "now." Verified with an isolated repro (one friend at 10 minutes old, one at 2 hours old) that only the 10-minute-old listen now appears. Checked `get_activity_feed()` in the same file — it intentionally has no recency filter at all (per its own docstring), so it was unaffected by this change. Reran the full test suite (15 tests, including the two new feed tests below) — all pass.

---

### Issue #3 — The same song keeps showing up twice in search (investigated, not fixed)

I read `search_service.py` expecting the `outerjoin` against `song_tags` (with no `.distinct()`) to produce duplicate `Song` rows for any song with more than one tag, since the raw SQL join does produce one row per tag. I verified this at the SQL level — a raw query against a 3-tag song returns 3 rows. However, `search_songs()` uses `db.session.query(Song)` (SQLAlchemy's legacy `Query` API), and I confirmed experimentally that this API auto-deduplicates full-entity results by primary key even when the underlying join produces repeated rows — behavior that a 2.0-style `select()` call does *not* have (that requires an explicit `.unique()`, which I verified separately reproduces 3 raw rows). All 5 existing tests in `tests/test_search.py`, including the ones explicitly designed to catch this duplication (`test_search_no_duplicates_multi_tag_song`), pass against the unmodified code in this environment (SQLAlchemy 2.0.51 / Flask-SQLAlchemy 3.1.1). Per the project's own guidance ("if you can't reproduce a bug after a genuine attempt, try a different one from the list"), I moved on to Issue #2 instead of forcing a fix for behavior I could not actually observe. I left the code as-is rather than adding a speculative `.distinct()` for a bug I couldn't reproduce.

---

## Regression Test

Added `tests/test_feed.py`, which covers `feed_service.get_friends_listening_now()` — a module that previously had no test file at all. `test_listening_now_excludes_friend_from_hours_ago` seeds one friend with a 10-minute-old listen and another with a 2-hour-old listen, and asserts only the 10-minute-old one appears. I confirmed this test actually catches the Issue #2 bug by temporarily reverting `RECENT_THRESHOLD` back to `timedelta(hours=24)` — the test failed as expected (`stale_friend` incorrectly appeared) — then restored the fix, after which it passes again.

---

## Git Log Screenshot

`git log --oneline` on `bugfix/mixtape` shows one commit per bug fix (`fix:`), plus separate `test:` and `docs:` commits for the regression test and this write-up:

```
dca316b (HEAD -> bugfix/mixtape, origin/bugfix/mixtape) docs: add submission write-up (codebase map, AI usage, RCA entries)
2121ca1 test: add regression test for friends-listening-now recency bug
40a48b1 fix: tighten friends-listening-now threshold from 24h to 30m
69a4228 fix: notify song sharer when a friend rates their song
62d1028 fix: return all songs in a playlist instead of dropping the last one
db1bd79 fix: streak incorrectly reset instead of incrementing on Sundays
2dfdeaa (origin/main, origin/HEAD, main) Add .gitignore file and update README with setup instructions
7b64551 initial commit
```

Screenshot submitted separately through the Course Portal per the submission instructions.
