"""Self-service account, pages and subscriptions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
from time import time
from typing import Annotated, Any, cast
from urllib.parse import parse_qs, quote, urlencode, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from httpx import HTTPError, HTTPStatusError, TimeoutException
from starlette.status import HTTP_303_SEE_OTHER, HTTP_403_FORBIDDEN, HTTP_404_NOT_FOUND

from .. import accounts
from ..async_utils import async_fetch
from ..settings import current_config
from ..subscriptions import (
    DuplicateError,
    LimitError,
    SubscriptionError,
    add_subscription,
    create_page,
    delete_page,
    delete_subscription,
    get_page,
    list_pages,
    list_subscriptions,
    move_subscription,
    rename_page,
    reorder_subscriptions,
    restore_subscription,
    set_publish,
    set_warmup,
    update_subscription,
)
from ..youtube import YoutubeApi, canonical_subscription
from .jinja import template_page

router = APIRouter()
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
NOTICE_MESSAGES = {
    "added": "Added to this page.",
    "removed": "Removed from this page.",
    "moved": "Order updated.",
    "saved": "Saved.",
    "reordered": "Order saved.",
    "restored": "Restored to this page.",
    "retried": "Name found; the subscription is resolved.",
    "updated": "Link updated; the subscription is resolved.",
}
UNDO_COOKIE = "yourss_undo"
UNDO_TTL = 300
ADD_ERROR_MESSAGES = {
    "required": "Paste a handle, a channel or playlist ID, or a YouTube link.",
    "format": "Use @handle, UC..., PL... or a YouTube link.",
    "not_found": "No channel or playlist matches that. Check the handle or the link.",
    "duplicate": "This page already follows that channel or playlist.",
    "cap": "This page already follows the maximum number of channels and playlists. Remove one to follow another.",
    "network": "YouTube did not answer. Try again in a moment.",
    "still_failing": "YouTube still does not return a name for that link. Try again later or change the link.",
}


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=HTTP_303_SEE_OTHER)


def _editor_path(name: str) -> str:
    return f"/account/pages/{quote(name, safe='')}"


def _editor_redirect(name: str, **params: str) -> RedirectResponse:
    query = urlencode({key: value for key, value in params.items() if value})
    return _redirect(f"{_editor_path(name)}?{query}" if query else _editor_path(name))


def _editor_row_redirect(name: str, subscription_id: int, **params: str) -> RedirectResponse:
    query = urlencode({key: value for key, value in params.items() if value})
    base = f"{_editor_path(name)}?{query}" if query else _editor_path(name)
    return _redirect(f"{base}#subscription-{subscription_id}")


def _undo_secret(request: Request) -> bytes:
    secret = str(getattr(request.app.state, "secret_key", "") or "")
    if not secret:
        raise HTTPException(HTTP_403_FORBIDDEN, "Session misconfigured")
    return secret.encode()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _sign_undo(request: Request, payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    signature = hmac.new(_undo_secret(request), raw, hashlib.sha256).digest()
    return f"{_b64(raw)}.{_b64(signature)}"


def _read_undo(request: Request, page_id: int, user_id: int, page_name: str) -> dict[str, Any] | None:
    value = request.cookies.get(UNDO_COOKIE)
    if not value or value.count(".") != 1:
        return None
    raw_b64, signature_b64 = value.split(".")
    try:
        raw = _unb64(raw_b64)
        signature = _unb64(signature_b64)
    except ValueError:
        return None
    expected = hmac.new(_undo_secret(request), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(raw)
        if int(payload["e"]) <= int(time()):
            return None
        if int(payload["p"]) != page_id or int(payload["u"]) != user_id:
            return None
        if payload.get("n") != page_name:
            return None
        if payload["k"] not in {"channel", "playlist"}:
            return None
        if not isinstance(payload["r"], str) or not isinstance(payload["c"], str) or not isinstance(payload["t"], str):
            return None
        int(payload["o"])
    except (KeyError, TypeError, ValueError):
        return None
    return cast(dict[str, Any], payload)


def _undo_secure(request: Request) -> bool:
    base = current_config.public_base_url or ""
    return request.url.scheme == "https" or base.startswith("https://")


def _error(request: Request, message: str, *, status: int = 400) -> HTMLResponse:
    return template_page(
        request,
        "pages/error.jinja-html",
        status_code=status,
        title="Account",
        message=message,
        home_link=True,
    )


def _parse_youtube_ref(ref: str) -> tuple[str, str] | None:
    """Return (kind, value) for a pasted YouTube URL; None when it is not one."""
    parsed = urlparse(ref if "://" in ref else f"https://{ref}")
    host = (parsed.hostname or "").lower()
    if host not in YOUTUBE_HOSTS:
        return None
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/")[0]
        return ("video", video_id) if len(video_id) == 11 else None
    parts = [part for part in parsed.path.split("/") if part]
    query = parse_qs(parsed.query)
    if not parts:
        if "list" in query:
            return "playlist", query["list"][0]
        if "v" in query:
            return "video", query["v"][0]
        return None
    head = parts[0]
    if head.startswith("@") and len(head) > 1:
        return "handle", head
    if head == "channel" and len(parts) > 1 and len(parts[1]) == 24 and parts[1].startswith("UC"):
        return "channel", parts[1]
    if head == "playlist" and "list" in query:
        return "playlist", query["list"][0]
    if head in {"watch", "shorts", "live", "embed"}:
        if "v" in query:
            return "video", query["v"][0]
        if len(parts) > 1:
            return "video", parts[1]
    return None


async def _resolve_ref(ref: str) -> tuple[str, str]:
    ref = ref.strip()
    parsed = _parse_youtube_ref(ref)
    if parsed is not None:
        kind, value = parsed
        if kind == "channel":
            return "channel", value
        if kind == "playlist":
            return "playlist", value
        if kind == "handle":
            channel = await YoutubeApi().get_channel(value)
            return "channel", channel.channel_id
        channel_id = await YoutubeApi().get_video_channel(value[:11])
        return "channel", channel_id
    if ref.startswith("PL"):
        return "playlist", ref
    if ref.startswith("UC") and len(ref) == 24:
        return "channel", ref
    if ref.startswith("@"):
        channel = await YoutubeApi().get_channel(ref)
        return "channel", channel.channel_id
    raise SubscriptionError("Use a channel id (UC…), a handle (@name), a playlist id (PL…) or a video URL")


@router.get("/account", response_class=HTMLResponse)
async def account_page(request: Request, user: accounts.Account = Depends(accounts.require_user)) -> HTMLResponse:
    db = request.app.state.db
    pages = await list_pages(db, user.id)
    watched = await db.fetchone("SELECT COUNT(*) FROM watched WHERE user_id = ?", (user.id,))
    notice = NOTICE_MESSAGES.get(request.query_params.get("notice", ""))
    return template_page(
        request,
        "pages/account.jinja-html",
        title="Account",
        account=user,
        pages=pages,
        watched_count=int(watched[0]) if watched is not None else 0,
        max_pages=current_config.max_pages_per_user,
        notice=notice,
    )


@router.post("/account", response_model=None)
async def update_account(
    request: Request,
    user: accounts.Account = Depends(accounts.require_user),
    username: Annotated[str, Form()] = "",
    display_name: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    username = username.strip().lower()
    if username and username != user.username:
        if username in accounts.RESERVED_USERNAMES or not accounts.USERNAME_RE.match(username):
            return _error(request, "That username is not available.")
        try:
            await db.execute("UPDATE users SET username = ? WHERE id = ?", (username, user.id))
            await db.commit()
        except sqlite3.IntegrityError:
            return _error(request, "That username is already taken.")
    await db.execute("UPDATE users SET display_name = ? WHERE id = ?", (display_name.strip()[:80], user.id))
    await db.commit()
    return _redirect("/account?notice=saved#yourss-profile-title")


@router.post("/account/logout-all")
async def logout_all(
    request: Request,
    user: accounts.Account = Depends(accounts.require_user),
    csrf_token: Annotated[str, Form()] = "",
) -> RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    await db.execute("UPDATE users SET session_version = session_version + 1 WHERE id = ?", (user.id,))
    await db.commit()
    out = _redirect("/login")
    out.delete_cookie(accounts.SESSION_COOKIE, path="/")
    return out


@router.get("/account/export")
async def export_account(request: Request, user: accounts.Account = Depends(accounts.require_user)) -> JSONResponse:
    db = request.app.state.db
    pages = await list_pages(db, user.id)
    created = await db.fetchone("SELECT created_at FROM users WHERE id = ?", (user.id,))
    payload: dict[str, object] = {
        "user": {
            "username": user.username,
            "email": user.email,
            "display_name": user.display_name,
            "created_at": str(created["created_at"]) if created is not None else None,
        },
        "pages": [],
    }
    page_payload: list[dict[str, object]] = []
    for page in pages:
        subscriptions = await list_subscriptions(db, int(page["id"]))
        page_payload.append(
            {
                "name": page["name"],
                "publish": page["publish"],
                "warmup": bool(page["warmup"]),
                "subscriptions": [
                    {"ref": row["ref"], "kind": row["kind"], "canonical_id": row["canonical_id"]}
                    for row in subscriptions
                ],
            }
        )
    payload["pages"] = page_payload
    watched = await db.fetchall("SELECT video_id, watched_at FROM watched WHERE user_id = ?", (user.id,))
    payload["watched"] = {str(row["video_id"]): int(row["watched_at"]) for row in watched}
    return JSONResponse(payload, headers={"Content-Disposition": 'attachment; filename="yourss-account.json"'})


@router.post("/account/delete", response_model=None)
async def delete_account(
    request: Request,
    user: accounts.Account = Depends(accounts.require_user),
    confirm: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    if confirm != "DELETE":
        return _error(request, "Type DELETE to confirm account deletion.")
    db = request.app.state.db
    admin_count = await db.fetchone("SELECT COUNT(*) FROM users WHERE role = 'admin'")
    if user.role == "admin" and admin_count is not None and int(admin_count[0]) <= 1:
        return _error(request, "The last admin cannot be deleted.")
    if user.email:
        await db.execute("DELETE FROM login_tokens WHERE email = ?", (user.email,))
    await db.execute("DELETE FROM users WHERE id = ?", (user.id,))
    await db.commit()
    out = _redirect("/login")
    out.delete_cookie(accounts.SESSION_COOKIE, path="/")
    return out


@router.post("/account/pages", response_model=None)
async def create_page_route(
    request: Request,
    user: accounts.Account = Depends(accounts.require_user),
    name: Annotated[str, Form()] = "",
    publish: Annotated[str, Form()] = "",
    warmup: Annotated[str, Form()] = "on",
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    try:
        page = await create_page(
            db,
            current_config,
            user.id,
            name,
            publish=publish.strip() or None,
            warmup=warmup == "on",
        )
    except SubscriptionError as error:
        return _error(request, str(error))
    return _redirect(f"/account/pages/{page['name']}")


def _subscription_target(subscription: Any) -> str:  # aiosqlite.Row is not a Mapping for mypy
    """The canonical id to ask Youtube for; repair legacy rows that stored the pasted URL."""
    return canonical_subscription(str(subscription["canonical_id"] or ""), str(subscription["ref"]))


@router.get("/account/pages/{name}", response_class=HTMLResponse)
async def page_editor(
    request: Request,
    name: str,
    user: accounts.Account = Depends(accounts.require_user),
) -> HTMLResponse:
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    subscriptions = await list_subscriptions(db, int(page["id"]))
    names = [_subscription_target(subscription) for subscription in subscriptions]
    statuses = await async_fetch(names, api=YoutubeApi())
    rows = [
        {
            "id": int(subscription["id"]),
            "ref": str(subscription["ref"]),
            "canonical": target,
            "kind": str(subscription["kind"]),
            "label": status.label,
            "channel": status.channel,
            "state": status.state,
            "reason": status.reason,
            "stale": status.stale,
            "failed": status.failed,
            "age": status.age,
        }
        for subscription, status, target in zip(subscriptions, statuses, names, strict=True)
    ]
    # WHY: a failed feed can still have a known name; only label-None rows are truly unresolved.
    channels = [row for row in rows if row["kind"] == "channel" and row["label"] is not None]
    playlists = [row for row in rows if row["kind"] == "playlist" and row["label"] is not None]
    unresolved = sorted((row for row in rows if row["label"] is None), key=lambda row: str(row["ref"]))
    notice = NOTICE_MESSAGES.get(request.query_params.get("notice", ""))
    add_error = ADD_ERROR_MESSAGES.get(request.query_params.get("add_error", ""))
    retry_error = ADD_ERROR_MESSAGES.get(request.query_params.get("retry_error", ""))
    edit_error = ADD_ERROR_MESSAGES.get(request.query_params.get("edit_error", ""))
    retry_raw = request.query_params.get("retry_id", "")
    edit_raw = request.query_params.get("edit_id", "")
    retry_id = int(retry_raw) if retry_raw.isdigit() else None
    edit_id = int(edit_raw) if edit_raw.isdigit() else None
    undo_available = _read_undo(request, int(page["id"]), user.id, name) is not None
    return template_page(
        request,
        "pages/account-page.jinja-html",
        title=f"Edit {page['name']}",
        account=user,
        page=page,
        rows=rows,
        channels=channels,
        playlists=playlists,
        unresolved=unresolved,
        total=len(rows),
        notice=notice,
        add_error=add_error,
        retry_error=retry_error,
        retry_id=retry_id,
        edit_error=edit_error,
        edit_id=edit_id,
        edit_ref=request.query_params.get("edit_ref", ""),
        undo_available=undo_available,
        add_ref=request.query_params.get("ref", ""),
        cap_reached=len(rows) >= current_config.max_page_subscriptions,
        max_subscriptions=current_config.max_page_subscriptions,
    )


@router.post("/account/pages/{name}", response_model=None)
async def update_page(
    request: Request,
    name: str,
    user: accounts.Account = Depends(accounts.require_user),
    new_name: Annotated[str, Form()] = "",
    publish: Annotated[str, Form()] = "",
    warmup: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    target = new_name.strip() or name
    try:
        if target != name:
            await rename_page(db, user.id, name, target)
        await set_publish(db, user.id, target, publish.strip() or None)
        await set_warmup(db, user.id, target, warmup == "on")
    except SubscriptionError as error:
        return _error(request, str(error))
    return _redirect(f"{_editor_path(target)}?notice=saved#yourss-settings-title")


@router.post("/account/pages/{name}/delete", response_model=None)
async def delete_page_route(
    request: Request,
    name: str,
    user: accounts.Account = Depends(accounts.require_user),
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    try:
        await delete_page(db, user.id, name)
    except SubscriptionError as error:
        return _error(request, str(error))
    return _redirect("/account")


@router.post("/account/pages/{name}/subscriptions", response_model=None)
async def add_subscription_route(
    request: Request,
    name: str,
    user: accounts.Account = Depends(accounts.require_user),
    ref: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    if not ref.strip():
        return _editor_redirect(name, add_error="required")
    try:
        kind, canonical = await _resolve_ref(ref)
        subscription = await add_subscription(db, current_config, int(page["id"]), ref, canonical, kind=kind)
    except DuplicateError:
        return _editor_redirect(name, add_error="duplicate", ref=ref)
    except LimitError:
        return _editor_redirect(name, add_error="cap", ref=ref)
    except HTTPStatusError as error:
        code = "not_found" if error.response.status_code == HTTP_404_NOT_FOUND else "network"
        return _editor_redirect(name, add_error=code, ref=ref)
    except (HTTPError, TimeoutException):
        return _editor_redirect(name, add_error="network", ref=ref)
    except (SubscriptionError, ValueError):
        return _editor_redirect(name, add_error="format", ref=ref)
    return _redirect(f"{_editor_path(name)}?notice=added#subscription-{int(subscription['id'])}")


@router.post("/account/pages/{name}/subscriptions/{subscription_id}/delete", response_model=None)
async def delete_subscription_route(
    request: Request,
    name: str,
    subscription_id: int,
    user: accounts.Account = Depends(accounts.require_user),
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    target = await db.fetchone(
        "SELECT ref, kind, canonical_id, position, created_at FROM subscriptions WHERE page_id = ? AND id = ?",
        (int(page["id"]), subscription_id),
    )
    if target is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Subscription not found")
    kind = str(target["kind"])
    try:
        await delete_subscription(db, int(page["id"]), subscription_id)
    except SubscriptionError as error:
        return _error(request, str(error))
    payload = {
        "p": int(page["id"]),
        "u": user.id,
        "n": name,
        "r": str(target["ref"]),
        "k": kind,
        "c": str(target["canonical_id"]),
        "o": int(target["position"]),
        "t": str(target["created_at"]),
        "e": int(time()) + UNDO_TTL,
    }
    response = _redirect(f"{_editor_path(name)}?notice=removed#group-{kind}s")
    response.set_cookie(
        UNDO_COOKIE,
        _sign_undo(request, payload),
        max_age=UNDO_TTL,
        path="/account",
        secure=_undo_secure(request),
        httponly=True,
        samesite="lax",
    )
    return response


@router.post("/account/pages/{name}/subscriptions/undo", response_model=None)
async def undo_subscription_route(
    request: Request,
    name: str,
    user: accounts.Account = Depends(accounts.require_user),
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    payload = _read_undo(request, int(page["id"]), user.id, name)
    if payload is None:
        return _error(request, "That undo is no longer available.", status=400)
    try:
        subscription = await restore_subscription(
            db,
            current_config,
            int(page["id"]),
            str(payload["r"]),
            str(payload["k"]),
            str(payload["c"]),
            int(payload["o"]),
            str(payload["t"]),
        )
    except LimitError as error:
        return _error(request, str(error), status=400)
    except (DuplicateError, SubscriptionError, sqlite3.IntegrityError):
        return _error(request, "That channel or playlist could not be restored.", status=400)
    response = _redirect(f"{_editor_path(name)}?notice=restored#subscription-{int(subscription['id'])}")
    response.delete_cookie(UNDO_COOKIE, path="/account")
    return response


@router.post("/account/pages/{name}/subscriptions/{subscription_id}/retry", response_model=None)
async def retry_subscription_route(
    request: Request,
    name: str,
    subscription_id: int,
    user: accounts.Account = Depends(accounts.require_user),
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    row = await db.fetchone(
        "SELECT ref FROM subscriptions WHERE page_id = ? AND id = ?",
        (int(page["id"]), subscription_id),
    )
    if row is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Subscription not found")
    ref = str(row["ref"])
    try:
        kind, canonical = await _resolve_ref(ref)
        statuses = await async_fetch([canonical], api=YoutubeApi(), refresh=True)
    except DuplicateError:
        return _editor_row_redirect(name, subscription_id, retry_error="duplicate", retry_id=str(subscription_id))
    except HTTPStatusError as error:
        code = "not_found" if error.response.status_code == HTTP_404_NOT_FOUND else "network"
        return _editor_row_redirect(name, subscription_id, retry_error=code, retry_id=str(subscription_id))
    except (HTTPError, TimeoutException):
        return _editor_row_redirect(name, subscription_id, retry_error="network", retry_id=str(subscription_id))
    except (SubscriptionError, ValueError):
        return _editor_row_redirect(name, subscription_id, retry_error="format", retry_id=str(subscription_id))
    status = statuses[0] if statuses else None
    if status is None or status.label is None:
        return _editor_row_redirect(name, subscription_id, retry_error="still_failing", retry_id=str(subscription_id))
    try:
        await update_subscription(db, int(page["id"]), subscription_id, ref, canonical, kind)
    except DuplicateError:
        return _editor_row_redirect(name, subscription_id, retry_error="duplicate", retry_id=str(subscription_id))
    except SubscriptionError:
        raise HTTPException(HTTP_404_NOT_FOUND, "Subscription not found") from None
    return _editor_row_redirect(name, subscription_id, notice="retried")


@router.post("/account/pages/{name}/subscriptions/{subscription_id}/edit", response_model=None)
async def edit_subscription_route(
    request: Request,
    name: str,
    subscription_id: int,
    user: accounts.Account = Depends(accounts.require_user),
    ref: Annotated[str, Form(max_length=2048)] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    row = await db.fetchone(
        "SELECT id FROM subscriptions WHERE page_id = ? AND id = ?",
        (int(page["id"]), subscription_id),
    )
    if row is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Subscription not found")
    if not ref.strip():
        return _editor_row_redirect(
            name, subscription_id, edit_error="required", edit_id=str(subscription_id), edit_ref=ref
        )
    try:
        kind, canonical = await _resolve_ref(ref)
        statuses = await async_fetch([canonical], api=YoutubeApi(), refresh=True)
    except DuplicateError:
        return _editor_row_redirect(
            name, subscription_id, edit_error="duplicate", edit_id=str(subscription_id), edit_ref=ref
        )
    except HTTPStatusError as error:
        code = "not_found" if error.response.status_code == HTTP_404_NOT_FOUND else "network"
        return _editor_row_redirect(name, subscription_id, edit_error=code, edit_id=str(subscription_id), edit_ref=ref)
    except (HTTPError, TimeoutException):
        return _editor_row_redirect(
            name, subscription_id, edit_error="network", edit_id=str(subscription_id), edit_ref=ref
        )
    except (SubscriptionError, ValueError):
        return _editor_row_redirect(
            name, subscription_id, edit_error="format", edit_id=str(subscription_id), edit_ref=ref
        )
    status = statuses[0] if statuses else None
    if status is None or status.label is None:
        return _editor_row_redirect(
            name, subscription_id, edit_error="still_failing", edit_id=str(subscription_id), edit_ref=ref
        )
    try:
        await update_subscription(db, int(page["id"]), subscription_id, ref, canonical, kind)
    except DuplicateError:
        return _editor_row_redirect(
            name, subscription_id, edit_error="duplicate", edit_id=str(subscription_id), edit_ref=ref
        )
    except SubscriptionError:
        raise HTTPException(HTTP_404_NOT_FOUND, "Subscription not found") from None
    return _editor_row_redirect(name, subscription_id, notice="updated")


@router.post("/account/pages/{name}/subscriptions/{subscription_id}/move", response_model=None)
async def move_subscription_route(
    request: Request,
    name: str,
    subscription_id: int,
    user: accounts.Account = Depends(accounts.require_user),
    direction: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    if direction not in {"up", "down"}:
        return _error(request, "direction must be up or down")
    try:
        moved = await move_subscription(db, int(page["id"]), subscription_id, direction)
    except SubscriptionError as error:
        raise HTTPException(HTTP_404_NOT_FOUND, "Subscription not found") from error
    if moved:
        return _redirect(f"{_editor_path(name)}?notice=moved#subscription-{subscription_id}")
    return _redirect(f"{_editor_path(name)}#subscription-{subscription_id}")


@router.post("/account/pages/{name}/subscriptions/reorder", response_model=None)
async def reorder_subscriptions_route(
    request: Request,
    name: str,
    user: accounts.Account = Depends(accounts.require_user),
    ids: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    accounts.validate_csrf(request, csrf_token)
    db = request.app.state.db
    page = await get_page(db, user.id, name)
    if page is None:
        raise HTTPException(HTTP_404_NOT_FOUND, "Page not found")
    try:
        order = [int(value) for value in ids.split(",") if value.strip()]
        await reorder_subscriptions(db, int(page["id"]), order)
    except (SubscriptionError, ValueError) as error:
        return _error(request, str(error))
    return _redirect(f"{_editor_path(name)}?notice=reordered#yourss-page-title")
