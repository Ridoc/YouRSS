"""Account self-service: profile, export, pages and deletion (C3.I1)."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote
from uuid import uuid4

from bs4 import BeautifulSoup
from httpx import AsyncClient
from pytest import MonkeyPatch

from yourss import accounts
from yourss.async_utils import Kind, State, SubscriptionStatus
from yourss.routers.account import _subscription_target
from yourss.settings import current_config
from yourss.youtube import ChannelDescription, Feed

PLAYLIST_FIXTURE = "PLw-vK1_d04zZCal3yMX_T23h5nDJ2toTk"

if TYPE_CHECKING:
    from yourss.db import Database

SeedUser = Callable[..., Awaitable[int]]


def unique(prefix: str = "acct") -> str:
    return f"{prefix}-{uuid4().hex[:8]}"


def login(client: AsyncClient, user_id: int, secret: str, version: int = 1) -> None:
    client.cookies.set(
        accounts.SESSION_COOKIE,
        accounts.create_session_cookie(secret, user_id, version, 3600),
    )


async def csrf(client: AsyncClient, path: str = "/account") -> str:
    response = await client.get(path)
    assert response.status_code == 200
    return str(client.cookies[accounts.CSRF_COOKIE])


async def test_profile_update_export_and_delete(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    username = unique()
    user_id = await seed_user(username)
    login(client, user_id, secret_key)
    token = await csrf(client)
    response = await client.post(
        "/account",
        data={"username": f"{username}-new", "display_name": "New Name", "csrf_token": token},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/account?notice=saved#yourss-profile-title"
    account = await client.get("/account?notice=saved")
    assert "Saved." in account.text
    assert 'id="yourss-watched-count"' in account.text
    assert 'id="yourss-import-status"' in account.text
    profile_heading = BeautifulSoup(account.text, "html.parser").select_one("#yourss-profile-title")
    assert profile_heading is not None
    assert profile_heading["tabindex"] == "-1"
    assert profile_heading["aria-describedby"] == "yourss-save-notice"
    row = await db.fetchone("SELECT username, display_name FROM users WHERE id = ?", (user_id,))
    assert row is not None and tuple(row) == (f"{username}-new", "New Name")

    exported = await client.get("/account/export")
    assert exported.status_code == 200
    assert exported.json()["user"]["username"] == f"{username}-new"
    assert exported.json()["pages"] == []

    missing = await client.post("/account/delete", data={"confirm": "", "csrf_token": token})
    assert missing.status_code == 400
    deleted = await client.post("/account/delete", data={"confirm": "DELETE", "csrf_token": token})
    assert deleted.status_code == 303
    assert await db.fetchone("SELECT 1 FROM users WHERE id = ?", (user_id,)) is None


async def test_page_crud_from_the_account(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    user_id = await seed_user(unique())
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Page")
    response = await client.post(
        "/account/pages",
        data={"name": page, "publish": "", "warmup": "on", "csrf_token": token},
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/account/pages/{page}"
    assert await db.fetchone("SELECT 1 FROM pages WHERE user_id = ? AND name = ?", (user_id, page)) is not None

    editor = await client.get(f"/account/pages/{page}")
    assert editor.status_code == 200
    assert page in editor.text

    renamed = page + " Renamed"
    response = await client.post(
        f"/account/pages/{page}",
        data={"new_name": renamed, "publish": unique("pub"), "warmup": "", "csrf_token": token},
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/account/pages/{quote(renamed)}?notice=saved#yourss-settings-title"
    saved = await client.get(f"/account/pages/{quote(renamed)}?notice=saved")
    saved_soup = BeautifulSoup(saved.text, "html.parser")
    settings_heading = saved_soup.select_one("#yourss-settings-title")
    assert settings_heading is not None
    assert settings_heading["tabindex"] == "-1"
    assert settings_heading["aria-describedby"] == "yourss-save-notice"
    assert "Saved." in saved.text
    row = await db.fetchone("SELECT name, warmup FROM pages WHERE user_id = ?", (user_id,))
    assert row is not None and row["name"] == renamed and row["warmup"] == 0

    response = await client.post(f"/account/pages/{renamed}/delete", data={"csrf_token": token})
    assert response.status_code == 303
    assert await db.fetchone("SELECT 1 FROM pages WHERE user_id = ?", (user_id,)) is None


async def test_add_and_remove_subscription_from_the_account(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    user_id = await seed_user(unique())
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Subs")
    await client.post("/account/pages", data={"name": page, "csrf_token": token})
    response = await client.post(
        f"/account/pages/{page}/subscriptions",
        data={"ref": "UC" + "a" * 22, "csrf_token": token},
    )
    assert response.status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    assert await db.fetchone("SELECT 1 FROM subscriptions WHERE page_id = ?", (int(page_row["id"]),)) is not None
    subscription = await db.fetchone("SELECT id FROM subscriptions WHERE page_id = ?", (int(page_row["id"]),))
    assert subscription is not None
    response = await client.post(
        f"/account/pages/{page}/subscriptions/{int(subscription['id'])}/delete",
        data={"csrf_token": token},
    )
    assert response.status_code == 303
    assert await db.fetchone("SELECT 1 FROM subscriptions WHERE page_id = ?", (int(page_row["id"]),)) is None


async def _seed_subscriptions(db: "Database", page_id: int, refs: list[tuple[str, str]]) -> list[int]:
    now = datetime.now(UTC).isoformat()
    for position, (ref, kind) in enumerate(refs):
        await db.execute(
            "INSERT INTO subscriptions (page_id, ref, kind, canonical_id, position, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (page_id, ref, kind, ref, position, now),
        )
    await db.commit()
    rows = await db.fetchall("SELECT id FROM subscriptions WHERE page_id = ? ORDER BY position, id", (page_id,))
    return [int(row["id"]) for row in rows]


async def test_undo_restores_deleted_subscription_at_position(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    user_id = await seed_user(unique("undo"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Undo")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    refs = [
        ("UC" + "a" * 22, "channel"),
        ("PL" + "b" * 32, "playlist"),
        ("UC" + "c" * 22, "channel"),
    ]
    ids = await _seed_subscriptions(db, page_id, refs)
    target_id = ids[1]

    deleted = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{target_id}/delete",
        data={"csrf_token": token},
    )
    assert deleted.status_code == 303
    assert deleted.headers["location"] == f"/account/pages/{quote(page)}?notice=removed#group-playlists"
    assert client.cookies.get("yourss_undo") is not None
    editor = await client.get(f"/account/pages/{quote(page)}?notice=removed")
    assert editor.status_code == 200
    assert "Removed from this page." in editor.text
    assert f'action="/account/pages/{quote(page)}/subscriptions/undo"' in editor.text
    assert "Undo" in editor.text

    undone = await client.post(f"/account/pages/{quote(page)}/subscriptions/undo", data={"csrf_token": token})
    assert undone.status_code == 303
    restored = await db.fetchone(
        "SELECT id FROM subscriptions WHERE page_id = ? AND canonical_id = ?", (page_id, refs[1][0])
    )
    assert restored is not None
    assert undone.headers["location"] == (
        f"/account/pages/{quote(page)}?notice=restored#subscription-{int(restored['id'])}"
    )
    rows = await db.fetchall("SELECT id, ref FROM subscriptions WHERE page_id = ? ORDER BY position, id", (page_id,))
    assert [str(row["ref"]) for row in rows] == [ref for ref, _ in refs]
    assert client.cookies.get("yourss_undo") is None


async def test_undo_rejects_tampered_and_cross_page_cookies(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    user_id = await seed_user(unique("undo-bad"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Undo Bad")
    other = unique("Undo Other")
    for name in (page, other):
        assert (await client.post("/account/pages", data={"name": name, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    ids = await _seed_subscriptions(db, int(page_row["id"]), [("UC" + "d" * 22, "channel")])
    assert (
        await client.post(f"/account/pages/{quote(page)}/subscriptions/{ids[0]}/delete", data={"csrf_token": token})
    ).status_code == 303

    value = client.cookies.get("yourss_undo")
    assert value is not None
    client.cookies.set("yourss_undo", value + "x")
    tampered = await client.post(f"/account/pages/{quote(page)}/subscriptions/undo", data={"csrf_token": token})
    assert tampered.status_code == 400
    assert await db.fetchone("SELECT 1 FROM subscriptions WHERE page_id = ?", (int(page_row["id"]),)) is None

    await _seed_subscriptions(db, int(page_row["id"]), [("UC" + "d" * 22, "channel")])
    target = await db.fetchone("SELECT id FROM subscriptions WHERE page_id = ?", (int(page_row["id"]),))
    assert target is not None
    assert (
        await client.post(
            f"/account/pages/{quote(page)}/subscriptions/{int(target['id'])}/delete", data={"csrf_token": token}
        )
    ).status_code == 303
    cross = await client.post(f"/account/pages/{quote(other)}/subscriptions/undo", data={"csrf_token": token})
    assert cross.status_code == 400
    assert await db.fetchone("SELECT 1 FROM subscriptions WHERE page_id = ?", (int(page_row["id"]),)) is None


async def test_undo_rejects_expired_and_full_pages(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str, monkeypatch: MonkeyPatch
) -> None:
    user_id = await seed_user(unique("undo-exp"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Undo Exp")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    ids = await _seed_subscriptions(db, page_id, [("UC" + "e" * 22, "channel")])
    assert (
        await client.post(f"/account/pages/{quote(page)}/subscriptions/{ids[0]}/delete", data={"csrf_token": token})
    ).status_code == 303
    monkeypatch.setattr("yourss.routers.account.time", lambda: 10**12)
    expired = await client.post(f"/account/pages/{quote(page)}/subscriptions/undo", data={"csrf_token": token})
    assert expired.status_code == 400
    assert await db.fetchone("SELECT 1 FROM subscriptions WHERE page_id = ?", (page_id,)) is None

    monkeypatch.undo()
    await _seed_subscriptions(db, page_id, [("UC" + "f" * 22, "channel")])
    keep = await db.fetchone("SELECT id FROM subscriptions WHERE page_id = ?", (page_id,))
    assert keep is not None
    assert (
        await client.post(
            f"/account/pages/{quote(page)}/subscriptions/{int(keep['id'])}/delete", data={"csrf_token": token}
        )
    ).status_code == 303
    await _seed_subscriptions(db, page_id, [("UC" + "g" * 22, "channel")])
    monkeypatch.setattr(current_config, "max_page_subscriptions", 1)
    full = await client.post(f"/account/pages/{quote(page)}/subscriptions/undo", data={"csrf_token": token})
    assert full.status_code == 400
    rows = await db.fetchall("SELECT ref FROM subscriptions WHERE page_id = ?", (page_id,))
    assert [str(row["ref"]) for row in rows] == ["UC" + "g" * 22]


async def test_undo_is_idempotent_on_canonical_id(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    user_id = await seed_user(unique("undo-idem"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Undo Idem")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    ids = await _seed_subscriptions(db, page_id, [("UC" + "h" * 22, "channel")])
    assert (
        await client.post(f"/account/pages/{quote(page)}/subscriptions/{ids[0]}/delete", data={"csrf_token": token})
    ).status_code == 303
    await _seed_subscriptions(db, page_id, [("UC" + "h" * 22, "channel")])
    restored = await client.post(f"/account/pages/{quote(page)}/subscriptions/undo", data={"csrf_token": token})
    assert restored.status_code == 303
    rows = await db.fetchall("SELECT id FROM subscriptions WHERE page_id = ?", (page_id,))
    assert len(rows) == 1


async def test_move_subscription_route_and_focus(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    user_id = await seed_user(unique("move"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Move Page")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    refs = [("UC" + "a" * 22, "channel"), ("PL" + "b" * 32, "playlist"), ("UC" + "c" * 22, "channel")]
    now = datetime.now(UTC).isoformat()
    for position, (ref, kind) in enumerate(refs):
        await db.execute(
            "INSERT INTO subscriptions (page_id, ref, kind, canonical_id, position, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (page_id, ref, kind, ref, position, now),
        )
    await db.commit()
    first_row = await db.fetchone("SELECT id FROM subscriptions WHERE page_id = ? AND ref = ?", (page_id, refs[0][0]))
    last_row = await db.fetchone("SELECT id FROM subscriptions WHERE page_id = ? AND ref = ?", (page_id, refs[2][0]))
    assert first_row is not None and last_row is not None
    first_id = int(first_row["id"])
    last_id = int(last_row["id"])

    moved = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{last_id}/move",
        data={"direction": "up", "csrf_token": token},
    )
    assert moved.status_code == 303
    assert moved.headers["location"] == f"/account/pages/{quote(page)}?notice=moved#subscription-{last_id}"
    rows = await db.fetchall(
        "SELECT id, position FROM subscriptions WHERE page_id = ? ORDER BY position, id", (page_id,)
    )
    assert [int(row["id"]) for row in rows] == [last_id, int(rows[1]["id"]), first_id]
    assert [int(row["position"]) for row in rows] == [0, 1, 2]

    editor = await client.get(f"/account/pages/{quote(page)}?notice=moved")
    assert editor.status_code == 200
    assert "Order updated." in editor.text
    soup = BeautifulSoup(editor.text, "html.parser")
    moved_row = soup.select_one(f"#subscription-{last_id}")
    channels_heading = soup.select_one("h2#group-channels")
    assert moved_row is not None and channels_heading is not None
    assert moved_row["tabindex"] == "-1"
    assert channels_heading["tabindex"] == "-1"

    boundary = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{last_id}/move",
        data={"direction": "up", "csrf_token": token},
    )
    assert boundary.status_code == 303
    assert boundary.headers["location"] == f"/account/pages/{quote(page)}#subscription-{last_id}"

    invalid = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{last_id}/move",
        data={"direction": "left", "csrf_token": token},
    )
    assert invalid.status_code == 400
    bad_csrf = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{last_id}/move",
        data={"direction": "up", "csrf_token": "bad"},
    )
    assert bad_csrf.status_code == 403
    missing = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/999999/move",
        data={"direction": "up", "csrf_token": token},
    )
    assert missing.status_code == 404

    other_page = unique("Other Move")
    assert (await client.post("/account/pages", data={"name": other_page, "csrf_token": token})).status_code == 303
    other_page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, other_page))
    assert other_page_row is not None
    other_ref = "UC" + "d" * 22
    await db.execute(
        "INSERT INTO subscriptions (page_id, ref, kind, canonical_id, position, created_at) "
        "VALUES (?, ?, 'channel', ?, 0, ?)",
        (int(other_page_row["id"]), other_ref, other_ref, datetime.now(UTC).isoformat()),
    )
    await db.commit()
    other_subscription = await db.fetchone(
        "SELECT id FROM subscriptions WHERE page_id = ? AND ref = ?", (int(other_page_row["id"]), other_ref)
    )
    assert other_subscription is not None
    cross_page = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{int(other_subscription['id'])}/move",
        data={"direction": "up", "csrf_token": token},
    )
    assert cross_page.status_code == 404

    single_page = unique("Single Move")
    assert (await client.post("/account/pages", data={"name": single_page, "csrf_token": token})).status_code == 303
    single_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, single_page))
    assert single_row is not None
    single_ref = "UC" + "e" * 22
    await db.execute(
        "INSERT INTO subscriptions (page_id, ref, kind, canonical_id, position, created_at) "
        "VALUES (?, ?, 'channel', ?, 0, ?)",
        (int(single_row["id"]), single_ref, single_ref, datetime.now(UTC).isoformat()),
    )
    await db.commit()
    single_editor = await client.get(f"/account/pages/{quote(single_page)}")
    single_soup = BeautifulSoup(single_editor.text, "html.parser")
    assert single_soup.select("button[aria-label^='Move']") == []

    other_id = await seed_user(unique("other"))
    login(client, other_id, secret_key)
    foreign_token = await csrf(client)
    foreign = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{last_id}/move",
        data={"direction": "up", "csrf_token": foreign_token},
    )
    assert foreign.status_code == 404


async def test_reorder_route_saves_order(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    user_id = await seed_user(unique("reorder"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Reorder Page")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    refs = [("UC" + "f" * 22, "channel"), ("PL" + "g" * 32, "playlist"), ("UC" + "h" * 22, "channel")]
    now = datetime.now(UTC).isoformat()
    for position, (ref, kind) in enumerate(refs):
        await db.execute(
            "INSERT INTO subscriptions (page_id, ref, kind, canonical_id, position, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (page_id, ref, kind, ref, position, now),
        )
    await db.commit()
    rows = await db.fetchall("SELECT id FROM subscriptions WHERE page_id = ? ORDER BY position, id", (page_id,))
    ids = [int(row["id"]) for row in rows]
    response = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/reorder",
        data={"ids": ",".join(str(value) for value in reversed(ids)), "csrf_token": token},
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/account/pages/{quote(page)}?notice=reordered#yourss-page-title"
    reordered = await db.fetchall("SELECT id FROM subscriptions WHERE page_id = ? ORDER BY position, id", (page_id,))
    assert [int(row["id"]) for row in reordered] == list(reversed(ids))
    assert "Order saved." in (await client.get(f"/account/pages/{quote(page)}?notice=reordered")).text

    missing = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/reorder",
        data={"ids": str(ids[0]), "csrf_token": token},
    )
    assert missing.status_code == 400
    duplicate = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/reorder",
        data={"ids": f"{ids[0]},{ids[0]}", "csrf_token": token},
    )
    assert duplicate.status_code == 400


def test_subscription_target_repairs_legacy_playlist_url() -> None:
    playlist_id = "PLw-vK1_d04zZCal3yMX_T23h5nDJ2toTk"
    url = f"https://youtube.com/playlist?list={playlist_id}&si=share"
    assert _subscription_target({"canonical_id": url, "ref": url}) == playlist_id
    assert _subscription_target({"canonical_id": playlist_id, "ref": url}) == playlist_id


async def test_editor_groups_named_failures_and_unresolved(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str, monkeypatch: MonkeyPatch
) -> None:
    username = unique("groups")
    user_id = await seed_user(username)
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Groups")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])

    resolved_channel = "UC" + "a" * 22
    resolved_playlist = "PLw-vK1_d04zZCal3yMX_T23h5nDJ2toTk"
    named_failure = "UC" + "b" * 22
    unknown_channel = "UC" + "c" * 22
    unknown_playlist = "PL" + "b" * 32
    now = datetime.now(UTC).isoformat()
    for position, (ref, kind) in enumerate(
        [
            (resolved_channel, "channel"),
            (resolved_playlist, "playlist"),
            (named_failure, "channel"),
            (unknown_channel, "channel"),
            (unknown_playlist, "playlist"),
        ]
    ):
        await db.execute(
            "INSERT INTO subscriptions (page_id, ref, kind, canonical_id, position, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (page_id, ref, kind, ref, position, now),
        )
    await db.commit()

    feed = Feed.from_xml((Path(__file__).parent / "data" / f"{resolved_playlist}.xml").read_bytes())
    statuses = [
        SubscriptionStatus(
            name=resolved_channel,
            kind=Kind.CHANNEL,
            state=State.OK,
            channel=ChannelDescription(channel_id=resolved_channel, name="Resolved Channel"),
        ),
        SubscriptionStatus(name=resolved_playlist, kind=Kind.PLAYLIST, state=State.OK, feed=feed),
        SubscriptionStatus(
            name=named_failure,
            kind=Kind.CHANNEL,
            state=State.FAILED,
            channel=ChannelDescription(channel_id=named_failure, name="Named Failed"),
            reason="Youtube answered an error",
        ),
        SubscriptionStatus(
            name=unknown_channel, kind=Kind.CHANNEL, state=State.FAILED, reason="Youtube could not be reached"
        ),
        SubscriptionStatus(
            name=unknown_playlist, kind=Kind.PLAYLIST, state=State.FAILED, reason="Youtube did not answer in time"
        ),
    ]

    async def fake_fetch(names: list[str], api: object, *, refresh: bool = False) -> list[SubscriptionStatus]:
        assert names == [resolved_channel, resolved_playlist, named_failure, unknown_channel, unknown_playlist]
        return statuses

    monkeypatch.setattr("yourss.routers.account.async_fetch", fake_fetch)
    response = await client.get(f"/account/pages/{quote(page)}")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")

    channels_heading = soup.select_one("h2#group-channels")
    playlists_heading = soup.select_one("h2#group-playlists")
    unresolved_heading = soup.select_one("h2#group-unresolved")
    assert channels_heading is not None and playlists_heading is not None and unresolved_heading is not None
    reorder_form = soup.select_one("form.yourss-reorder-form")
    assert reorder_form is not None
    ids_input = reorder_form.select_one('input[name="ids"]')
    assert ids_input is not None
    assert len(str(ids_input["value"]).split(",")) == 5
    expected = await db.fetchall(
        "SELECT s.id FROM subscriptions s JOIN pages p ON p.id = s.page_id "
        "WHERE p.user_id = ? AND p.name = ? ORDER BY s.position, s.id",
        (user_id, page),
    )
    assert [int(value) for value in str(ids_input["value"]).split(",")] == [int(row["id"]) for row in expected]
    assert channels_heading.get_text(" ", strip=True).startswith("Channels")
    assert playlists_heading.get_text(" ", strip=True).startswith("Playlists")
    assert unresolved_heading.get_text(" ", strip=True).startswith("Needs attention")
    channels = soup.find("section", attrs={"aria-labelledby": "group-channels"})
    playlists = soup.find("section", attrs={"aria-labelledby": "group-playlists"})
    unresolved = soup.find("section", attrs={"aria-labelledby": "group-unresolved"})
    assert channels is not None and playlists is not None and unresolved is not None
    assert channels.select_one("li[data-subscription-id][data-kind]") is not None
    assert playlists.select_one("li[data-subscription-id][data-kind]") is not None
    channel_rows = channels.select("li.yourss-sub-row")
    assert len(channel_rows) == 2
    assert len(playlists.select("li.yourss-sub-row")) == 1
    assert "Resolved Channel" in channels.get_text()
    assert "Named Failed" in channels.get_text()
    failed_state = channels.select_one(".yourss-state.is-failed")
    assert failed_state is not None
    assert failed_state["aria-hidden"] == "true"
    assert failed_state.get("aria-label") is None
    resolved_row = next(row for row in channel_rows if "Resolved Channel" in row.get_text())
    assert resolved_row.select_one(".yourss-sub-ref") is None
    failed_row = next(row for row in channel_rows if "Named Failed" in row.get_text())
    failed_ref = failed_row.select_one(".yourss-sub-ref")
    assert failed_ref is not None and failed_ref.get_text(strip=True) == named_failure
    assert "Feed issue" in failed_row.get_text()
    assert feed.title in playlists.get_text()
    assert playlists.select_one(".yourss-sub-ref") is None
    unresolved_refs = []
    for row in unresolved.select("li.yourss-sub-row"):
        ref_tag = row.select_one(".yourss-sub-ref")
        assert ref_tag is not None
        unresolved_refs.append(ref_tag.get_text(strip=True))
    assert unresolved_refs == sorted([unknown_channel, unknown_playlist])
    assert "name unavailable" in unresolved.get_text()
    assert "Youtube could not be reached" in unresolved.get_text()
    assert len(unresolved.select("form[action$='/retry']")) == 2
    assert len(unresolved.select("details.yourss-inline-details form[action$='/edit']")) == 2
    assert "Change link" in unresolved.get_text()
    assert soup.select("button[data-direction]") == []
    first_move = channel_rows[0].select(".yourss-sub-actions button[aria-label^='Move']")
    last_move = channel_rows[-1].select(".yourss-sub-actions button[aria-label^='Move']")
    assert len(first_move) == 2 and first_move[0].has_attr("disabled") and not first_move[1].has_attr("disabled")
    assert len(last_move) == 2 and not last_move[0].has_attr("disabled") and last_move[1].has_attr("disabled")
    assert playlists.select(".yourss-sub-actions button[aria-label^='Move']") == []
    assert unresolved.select(".yourss-sub-actions button[aria-label^='Move']") == []
    assert soup.select_one(".yourss-follow-card form.yourss-follow-form") is not None
    assert soup.select_one(".yourss-follow-card form.yourss-add-form") is None
    eyebrow = soup.select_one(".yourss-eyebrow a")
    assert eyebrow is not None
    assert eyebrow["aria-label"] == "Back to your account"
    assert soup.select_one("#yourss-search") is None
    assert soup.select_one(".yourss-topbar .yourss-filter") is None
    assert soup.select(".yourss-card h2")[-1].get_text(" ", strip=True) == "Page settings"
    open_link = soup.select_one(".yourss-account-head a.yourss-btn")
    assert open_link is not None
    assert open_link["href"] == f"/u/{username}/{quote(page)}"


async def test_retry_unresolved_subscription_resolves(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str, monkeypatch: MonkeyPatch
) -> None:
    user_id = await seed_user(unique("retry"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Retry Page")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    ref = "PL" + "r" * 32
    ids = await _seed_subscriptions(db, page_id, [(ref, "playlist")])
    subscription_id = ids[0]
    feed = Feed.from_xml((Path(__file__).parent / "data" / f"{PLAYLIST_FIXTURE}.xml").read_bytes())

    async def fake_fetch(names: list[str], api: object, *, refresh: bool = False) -> list[SubscriptionStatus]:
        assert names == [ref]
        return [SubscriptionStatus(name=ref, kind=Kind.PLAYLIST, state=State.OK, feed=feed)]

    monkeypatch.setattr("yourss.routers.account.async_fetch", fake_fetch)
    response = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{subscription_id}/retry",
        data={"csrf_token": token},
    )
    assert response.status_code == 303
    assert response.headers["location"] == (
        f"/account/pages/{quote(page)}?notice=retried#subscription-{subscription_id}"
    )
    editor = await client.get(f"/account/pages/{quote(page)}?notice=retried")
    assert "Name found; the subscription is resolved." in editor.text
    soup = BeautifulSoup(editor.text, "html.parser")
    assert soup.select_one("h2#group-unresolved") is None
    assert feed.title in editor.text


async def test_retry_still_failing_keeps_needs_attention(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str, monkeypatch: MonkeyPatch
) -> None:
    user_id = await seed_user(unique("retry-fail"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Retry Fail")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    ref = "PL" + "s" * 32
    ids = await _seed_subscriptions(db, page_id, [(ref, "playlist")])
    subscription_id = ids[0]

    async def fake_fetch(names: list[str], api: object, *, refresh: bool = False) -> list[SubscriptionStatus]:
        assert names == [ref]
        return [
            SubscriptionStatus(
                name=ref,
                kind=Kind.PLAYLIST,
                state=State.FAILED,
                reason="Youtube could not be reached",
            )
        ]

    monkeypatch.setattr("yourss.routers.account.async_fetch", fake_fetch)
    response = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{subscription_id}/retry",
        data={"csrf_token": token},
    )
    assert response.status_code == 303
    assert response.headers["location"] == (
        f"/account/pages/{quote(page)}?retry_error=still_failing&retry_id={subscription_id}"
        f"#subscription-{subscription_id}"
    )
    editor = await client.get(f"/account/pages/{quote(page)}?retry_error=still_failing&retry_id={subscription_id}")
    assert "YouTube still does not return a name for that link." in editor.text
    assert "Name found; the subscription is resolved." not in editor.text
    soup = BeautifulSoup(editor.text, "html.parser")
    assert soup.select_one("h2#group-unresolved") is not None
    row = await db.fetchone("SELECT canonical_id FROM subscriptions WHERE id = ?", (subscription_id,))
    assert row is not None
    assert str(row["canonical_id"]) == ref


async def test_edit_unresolved_subscription_updates_in_place(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str, monkeypatch: MonkeyPatch
) -> None:
    user_id = await seed_user(unique("edit"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Edit Page")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    old_ref = "PL" + "t" * 32
    new_ref = "PL" + "u" * 32
    ids = await _seed_subscriptions(db, page_id, [(old_ref, "playlist")])
    subscription_id = ids[0]
    feed = Feed.from_xml((Path(__file__).parent / "data" / f"{PLAYLIST_FIXTURE}.xml").read_bytes())

    async def fake_fetch(names: list[str], api: object, *, refresh: bool = False) -> list[SubscriptionStatus]:
        assert names == [new_ref]
        return [SubscriptionStatus(name=new_ref, kind=Kind.PLAYLIST, state=State.OK, feed=feed)]

    monkeypatch.setattr("yourss.routers.account.async_fetch", fake_fetch)
    response = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{subscription_id}/edit",
        data={"ref": new_ref, "csrf_token": token},
    )
    assert response.status_code == 303
    assert response.headers["location"] == (
        f"/account/pages/{quote(page)}?notice=updated#subscription-{subscription_id}"
    )
    row = await db.fetchone(
        "SELECT ref, canonical_id, kind, position FROM subscriptions WHERE id = ?", (subscription_id,)
    )
    assert row is not None
    assert str(row["ref"]) == new_ref
    assert str(row["canonical_id"]) == new_ref
    assert str(row["kind"]) == "playlist"
    assert int(row["position"]) == 0


async def test_edit_unresolved_subscription_duplicate_keeps_row(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str, monkeypatch: "MonkeyPatch"
) -> None:
    user_id = await seed_user(unique("edit-dup"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Edit Dup")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    first_ref = "PL" + "v" * 32
    second_ref = "PL" + "w" * 32
    ids = await _seed_subscriptions(db, page_id, [(first_ref, "playlist"), (second_ref, "playlist")])
    feed = Feed.from_xml((Path(__file__).parent / "data" / f"{PLAYLIST_FIXTURE}.xml").read_bytes())

    async def fake_fetch(names: list[str], api: object, *, refresh: bool = False) -> list[SubscriptionStatus]:
        if names == [second_ref]:
            return [SubscriptionStatus(name=second_ref, kind=Kind.PLAYLIST, state=State.OK, feed=feed)]
        return [
            SubscriptionStatus(name=first_ref, kind=Kind.PLAYLIST, state=State.FAILED, reason="unresolved"),
            SubscriptionStatus(name=second_ref, kind=Kind.PLAYLIST, state=State.OK, feed=feed),
        ]

    monkeypatch.setattr("yourss.routers.account.async_fetch", fake_fetch)
    response = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{ids[0]}/edit",
        data={"ref": second_ref, "csrf_token": token},
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert "edit_error=duplicate" in location
    row = await db.fetchone("SELECT canonical_id FROM subscriptions WHERE id = ?", (ids[0],))
    assert row is not None
    assert str(row["canonical_id"]) == first_ref

    editor = await client.get(location)
    assert editor.status_code == 200
    soup = BeautifulSoup(editor.text, "html.parser")
    details = soup.select_one("details.yourss-inline-details")
    assert details is not None and details.has_attr("open")
    edit_input = soup.select_one(f"#edit-ref-{ids[0]}")
    assert edit_input is not None
    assert edit_input["value"] == second_ref
    assert edit_input["aria-invalid"] == "true"
    assert edit_input["aria-describedby"] == f"edit-error-{ids[0]}"
    assert soup.select_one(f"#edit-error-{ids[0]}") is not None


async def test_edit_unresolved_still_failing_keeps_old_row(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str, monkeypatch: "MonkeyPatch"
) -> None:
    user_id = await seed_user(unique("edit-fail"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Edit Fail")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    old_ref = "PL" + "y" * 32
    new_ref = "PL" + "z" * 32
    ids = await _seed_subscriptions(db, page_id, [(old_ref, "playlist")])
    subscription_id = ids[0]

    async def fake_fetch(names: list[str], api: object, *, refresh: bool = False) -> list[SubscriptionStatus]:
        assert names == [new_ref]
        return [
            SubscriptionStatus(
                name=new_ref,
                kind=Kind.PLAYLIST,
                state=State.FAILED,
                reason="Youtube could not be reached",
            )
        ]

    monkeypatch.setattr("yourss.routers.account.async_fetch", fake_fetch)
    response = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{subscription_id}/edit",
        data={"ref": new_ref, "csrf_token": token},
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert "edit_error=still_failing" in location
    assert f"edit_id={subscription_id}" in location
    assert new_ref in location
    row = await db.fetchone("SELECT canonical_id FROM subscriptions WHERE id = ?", (subscription_id,))
    assert row is not None
    assert str(row["canonical_id"]) == old_ref


async def test_edit_unresolved_junk_ref_reports_format(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    user_id = await seed_user(unique("edit-format"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Edit Format")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    page_id = int(page_row["id"])
    ids = await _seed_subscriptions(db, page_id, [("PL" + "x" * 32, "playlist")])
    response = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{ids[0]}/edit",
        data={"ref": "not a link", "csrf_token": token},
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert "edit_error=format" in location
    assert f"edit_id={ids[0]}" in location
    assert "ref=not+a+link" in location

    editor = await client.get(location)
    assert editor.status_code == 200
    soup = BeautifulSoup(editor.text, "html.parser")
    details = soup.select_one("details.yourss-inline-details")
    assert details is not None and details.has_attr("open")
    edit_input = soup.select_one(f"#edit-ref-{ids[0]}")
    assert edit_input is not None
    assert edit_input["value"] == "not a link"
    assert edit_input["aria-invalid"] == "true"
    assert edit_input["aria-describedby"] == f"edit-error-{ids[0]}"
    assert soup.select_one(f"#edit-error-{ids[0]}") is not None


async def test_editor_add_error_notices_and_open_page_encoding(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str
) -> None:
    username = unique("editor")
    user_id = await seed_user(username)
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Editor Page")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    editor_page = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert editor_page is not None
    page_id = int(editor_page["id"])
    ref = "UC" + "d" * 22

    added = await client.post(f"/account/pages/{quote(page)}/subscriptions", data={"ref": ref, "csrf_token": token})
    assert added.status_code == 303
    location = added.headers["location"]
    assert "?notice=added#subscription-" in location
    subscription = await db.fetchone("SELECT id FROM subscriptions WHERE page_id = ? AND ref = ?", (page_id, ref))
    assert subscription is not None

    editor = await client.get(f"/account/pages/{quote(page)}?add_error=format&ref=bad+ref")
    assert editor.status_code == 200
    soup = BeautifulSoup(editor.text, "html.parser")
    assert "Use @handle, UC..., PL... or a YouTube link." in editor.text
    ref_input = soup.select_one("input[name=ref]")
    assert ref_input is not None
    assert ref_input["value"] == "bad ref"
    assert ref_input["aria-invalid"] == "true"

    duplicate = await client.post(f"/account/pages/{quote(page)}/subscriptions", data={"ref": ref, "csrf_token": token})
    assert duplicate.status_code == 303
    assert "add_error=duplicate" in duplicate.headers["location"]

    required = await client.post(f"/account/pages/{quote(page)}/subscriptions", data={"ref": "", "csrf_token": token})
    assert required.status_code == 303
    assert "add_error=required" in required.headers["location"]

    bad_ref = await client.post(
        f"/account/pages/{quote(page)}/subscriptions", data={"ref": "not a ref", "csrf_token": token}
    )
    assert bad_ref.status_code == 303
    bad_location = bad_ref.headers["location"]
    assert "add_error=format" in bad_location and "ref=not+a+ref" in bad_location
    bad_editor = await client.get(bad_location)
    bad_input = BeautifulSoup(bad_editor.text, "html.parser").select_one("input[name=ref]")
    assert bad_input is not None
    assert bad_input["value"] == "not a ref"

    unknown_notice = await client.get(f"/account/pages/{quote(page)}?notice=bogus")
    assert "Added to this page." not in unknown_notice.text
    assert "Removed from this page." not in unknown_notice.text

    removed = await client.post(
        f"/account/pages/{quote(page)}/subscriptions/{int(subscription['id'])}/delete",
        data={"csrf_token": token},
    )
    assert removed.status_code == 303
    assert removed.headers["location"] == f"/account/pages/{quote(page)}?notice=removed#group-channels"
    notice = await client.get(f"/account/pages/{quote(page)}?notice=removed")
    assert "Removed from this page." in notice.text

    open_page = await client.get(f"/account/pages/{quote(page)}")
    open_link = BeautifulSoup(open_page.text, "html.parser").select_one(".yourss-account-head a.yourss-btn")
    assert open_link is not None
    assert open_link["href"] == f"/u/{username}/{quote(page)}"


async def test_editor_cap_warning_and_disabled_follow(
    client: AsyncClient, db: "Database", seed_user: SeedUser, secret_key: str, monkeypatch: MonkeyPatch
) -> None:
    user_id = await seed_user(unique("cap"))
    login(client, user_id, secret_key)
    token = await csrf(client)
    page = unique("Cap")
    assert (await client.post("/account/pages", data={"name": page, "csrf_token": token})).status_code == 303
    page_row = await db.fetchone("SELECT id FROM pages WHERE user_id = ? AND name = ?", (user_id, page))
    assert page_row is not None
    await db.execute(
        "INSERT INTO subscriptions (page_id, ref, kind, canonical_id, position, created_at) "
        "VALUES (?, ?, 'channel', ?, 0, ?)",
        (int(page_row["id"]), "UC" + "e" * 22, "UC" + "e" * 22, datetime.now(UTC).isoformat()),
    )
    await db.commit()
    monkeypatch.setattr(current_config, "max_page_subscriptions", 1)

    response = await client.get(f"/account/pages/{quote(page)}")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert "maximum of 1 channels and playlists" in response.text
    follow_button = soup.select_one(".yourss-follow-card button[type=submit]")
    assert follow_button is not None and follow_button.has_attr("disabled")
    assert soup.select_one("li.yourss-sub-row button[type=submit]") is not None

    blocked = await client.post(
        f"/account/pages/{quote(page)}/subscriptions",
        data={"ref": "UC" + "f" * 22, "csrf_token": token},
    )
    assert blocked.status_code == 303
    assert "add_error=cap" in blocked.headers["location"]
