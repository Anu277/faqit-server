"""Faqit question-bank API.

Every device running the app pushes its generated questions here, so one shared bank
accumulates across all of them. Sync is two steps by design:

    1. POST /sync/check  — "here are my fingerprints, which are you missing?"
    2. POST /sync/push   — send bodies for exactly those

Sending everything every time would waste bandwidth and grow linearly with the device's
history; the check is cheap because fingerprints are 24 characters and the server can
answer it with a single indexed query.
"""

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Query, Request
from pymongo import UpdateOne
from pymongo.errors import BulkWriteError

from . import db
from .models import (
    CheckRequest,
    RegisterRequest,
    RegisterResponse,
    ReviewIn,
    ReviewResponse,
    CheckResponse,
    PushRequest,
    PushResponse,
    QuestionOut,
)
from .security import push_rate_limit, rate_limit, require_admin, require_push


@asynccontextmanager
async def lifespan(_: FastAPI):
    """
    Start even if Mongo is not reachable yet.

    Index creation used to run unguarded here, so an Atlas blip during a deploy took
    the whole process down and the platform restart-looped it. A server that boots and
    reports `/health: mongo down` is far easier to diagnose than one that never starts,
    and indexes are re-attempted on the next request that needs them.
    """
    try:
        await db.ensure_indexes()
    except db.MongoNotConfigured as exc:
        print(f"[startup] {exc}")
    except Exception as exc:  # noqa: BLE001 — startup must not depend on the DB
        print(f"[startup] index creation deferred, Mongo unreachable: {exc}")
    yield
    db.client().close()


app = FastAPI(
    title="Faqit question bank",
    version="1.0",
    summary="Collects generated interview questions from every Faqit install.",
    lifespan=lifespan,
)


@app.get("/health", tags=["ops"])
async def health() -> dict:
    """
    Unauthenticated on purpose: platform health checks run before any key exists.

    Reports WHY it is down, not just that it is — the difference between "unset
    variable" and "wrong password" is the whole diagnosis.
    """
    ok, reason = await db.ping()
    return {"ok": ok, "mongo": "up" if ok else "down", "detail": reason}


@app.post(
    "/users/register",
    response_model=RegisterResponse,
    dependencies=[Depends(require_push), Depends(rate_limit)],
    tags=["users"],
)
async def register(body: RegisterRequest) -> RegisterResponse:
    """
    Record an install and its chosen name.

    Called once at first run and again whenever the name changes, so `first_seen` is
    preserved with $setOnInsert while everything else is refreshed. The upsert is on
    device_id, which is what makes the total a count of installs rather than of calls.
    """
    now = datetime.now(timezone.utc)
    existing = await db.users().find_one({"_id": body.device_id}, {"_id": 1})

    await db.users().update_one(
        {"_id": body.device_id},
        {
            "$set": {
                "username": body.username,       # the name in use right now
                "app_version": body.app_version,
                "manufacturer": body.manufacturer,
                "model": body.model,
                "android": body.android,
                "sdk": body.sdk,
                "last_seen": now,
            },
            "$setOnInsert": {"first_seen": now},
            # Every name this device has ever used, kept. A reinstall under a new name
            # appends rather than replaces, so one device with three names over time is
            # visibly one device — not three users.
            "$addToSet": {"usernames": body.username},
            "$inc": {"sessions": 1},
        },
        upsert=True,
    )

    return RegisterResponse(
        username=body.username,
        device_id=body.device_id,
        returning=existing is not None,
        total_users=await db.users().estimated_document_count(),
    )


@app.get(
    "/users",
    dependencies=[Depends(require_admin), Depends(rate_limit)],
    tags=["users"],
)
async def list_users(limit: int = Query(100, ge=1, le=1000)) -> dict:
    """Who is using it, most recently active first."""
    cursor = db.users().find({}, {"username": 1, "usernames": 1, "first_seen": 1,
                                  "last_seen": 1, "sessions": 1, "app_version": 1,
                                  "manufacturer": 1, "model": 1, "android": 1}) \
        .sort("last_seen", -1).limit(limit)
    people = [
        {
            "device_id": doc["_id"],
            "username": doc.get("username", ""),
            # Every name seen on this device, oldest first.
            "usernames": doc.get("usernames", []),
            "sessions": doc.get("sessions", 0),
            "app_version": doc.get("app_version", ""),
            "device": " ".join(
                x for x in (doc.get("manufacturer", ""), doc.get("model", "")) if x
            ),
            "android": doc.get("android", ""),
            "first_seen": doc.get("first_seen"),
            "last_seen": doc.get("last_seen"),
        }
        async for doc in cursor
    ]
    return {
        # Devices, not registrations: one device that reinstalled under three names is
        # one row here, with three entries in its usernames list.
        "total_devices": await db.users().estimated_document_count(),
        "users": people,
    }


@app.post(
    "/reviews",
    response_model=ReviewResponse,
    dependencies=[Depends(require_push), Depends(rate_limit)],
    tags=["reviews"],
)
async def submit_review(body: ReviewIn) -> ReviewResponse:
    """
    Append this device's review to its history.

    Pushed to an array rather than overwritten: a reinstall prompts for a rating again,
    and the earlier opinion is still worth having — you can see whether someone who rated
    it 2 came back later and rated it 4.

    The average uses each device's LATEST rating only, so one person reinstalling five
    times counts once. History is kept; influence is not multiplied.
    """
    now = datetime.now(timezone.utc)
    existed = await db.reviews().find_one({"_id": body.device_id}, {"_id": 1})

    entry = {
        "rating": body.rating,
        "text": body.text.strip(),
        "app_version": body.app_version,
        "at": now,
    }

    await db.reviews().update_one(
        {"_id": body.device_id},
        {
            "$push": {"reviews": entry},
            "$set": {
                "username": body.username,
                # Denormalised so the average is one indexed pass, not an unwind.
                "latest_rating": body.rating,
                "latest_text": entry["text"],
                "updated_at": now,
            },
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )

    agg = [{"$group": {"_id": None, "avg": {"$avg": "$latest_rating"}, "n": {"$sum": 1}}}]
    rows = [r async for r in db.reviews().aggregate(agg)]
    avg = round(rows[0]["avg"], 2) if rows else 0.0
    total = rows[0]["n"] if rows else 0

    return ReviewResponse(saved=True, updated=existed is not None, average=avg, total=total)


@app.get(
    "/reviews",
    dependencies=[Depends(require_admin), Depends(rate_limit)],
    tags=["reviews"],
)
async def list_reviews(limit: int = Query(200, ge=1, le=1000)) -> dict:
    """Every review, newest first, with the rating distribution."""
    cursor = db.reviews().find({}).sort("updated_at", -1).limit(limit)
    items = [
        {
            "device_id": doc["_id"],
            "username": doc.get("username", ""),
            "latest_rating": doc.get("latest_rating", 0),
            "latest_text": doc.get("latest_text", ""),
            # Every rating this device has ever left, oldest first.
            "history": doc.get("reviews", []),
            "times_reviewed": len(doc.get("reviews", [])),
            "created_at": doc.get("created_at"),
            "updated_at": doc.get("updated_at"),
        }
        async for doc in cursor
    ]
    dist = {r["_id"]: r["n"] async for r in db.reviews().aggregate(
        [{"$group": {"_id": "$latest_rating", "n": {"$sum": 1}}}]
    )}
    agg = [{"$group": {"_id": None, "avg": {"$avg": "$latest_rating"}, "n": {"$sum": 1}}}]
    rows = [r async for r in db.reviews().aggregate(agg)]
    return {
        # Devices that have reviewed, not the number of reviews left.
        "total_reviewers": rows[0]["n"] if rows else 0,
        "average": round(rows[0]["avg"], 2) if rows else 0.0,
        "distribution": {str(k): dist.get(k, 0) for k in range(5, 0, -1)},
        "reviews": items,
    }


@app.post(
    "/sync/check",
    response_model=CheckResponse,
    dependencies=[Depends(require_push), Depends(rate_limit)],
    tags=["sync"],
)
async def sync_check(body: CheckRequest) -> CheckResponse:
    """
    Step one. Returns exactly which fingerprints the bank does not yet hold.

    The device sends what it has; anything absent here is what it should push. This is
    what makes the push a delta rather than a full upload.
    """
    sent = list(dict.fromkeys(body.fingerprints))  # de-dupe, preserve order
    held: set[str] = set()

    if sent:
        cursor = db.questions().find({"_id": {"$in": sent}}, {"_id": 1})
        held = {doc["_id"] async for doc in cursor}

    missing = [f for f in sent if f not in held]
    total = await db.questions().estimated_document_count()

    return CheckResponse(
        up_to_date=not missing,
        held=len(held),
        missing=missing,
        total_in_bank=total,
    )


@app.post(
    "/sync/push",
    response_model=PushResponse,
    dependencies=[Depends(require_push), Depends(push_rate_limit)],
    tags=["sync"],
)
async def sync_push(body: PushRequest) -> PushResponse:
    """
    Step two. Upserts the questions the check reported as missing.

    Duplicates are tolerated rather than rejected: two devices can generate the same
    question, and a client retrying after a dropped connection must not fail. The
    fingerprint is the primary key, so a repeat is a no-op write.
    """
    if not body.questions:
        total = await db.questions().estimated_document_count()
        return PushResponse(accepted=0, duplicates=0, rejected=0, total_in_bank=total)

    operations = [
        UpdateOne(
            {"_id": q.fingerprint},
            {"$setOnInsert": q.to_document(body.device_id)},
            upsert=True,
        )
        for q in body.questions
    ]

    accepted = duplicates = rejected = 0
    try:
        result = await db.questions().bulk_write(operations, ordered=False)
        accepted = result.upserted_count
        duplicates = len(operations) - result.upserted_count
    except BulkWriteError as exc:
        # ordered=False means the good writes already landed; count what did not.
        details = exc.details or {}
        rejected = len(details.get("writeErrors", []))
        accepted = details.get("nUpserted", 0)
        duplicates = len(operations) - accepted - rejected

    total = await db.questions().estimated_document_count()
    return PushResponse(
        accepted=accepted,
        duplicates=duplicates,
        rejected=rejected,
        total_in_bank=total,
    )


@app.get(
    "/questions",
    response_model=list[QuestionOut],
    dependencies=[Depends(require_admin), Depends(rate_limit)],
    tags=["bank"],
)
async def list_questions(
    tags: str | None = Query(None, description="Comma-separated; matches ANY of them"),
    topic: str | None = None,
    tier: int | None = Query(None, ge=1, le=3),
    faq: bool | None = None,
    limit: int = Query(50, ge=1, le=500),
    skip: int = Query(0, ge=0),
) -> list[QuestionOut]:
    """Read the bank back out, filtered by tag, track, tier or FAQ mode."""
    query: dict = {}
    if tags:
        wanted = [t.strip().lower() for t in tags.split(",") if t.strip()]
        if wanted:
            query["tags"] = {"$in": wanted}
    if topic:
        query["topic"] = topic
    if tier is not None:
        query["tier"] = tier
    if faq is not None:
        query["faq"] = faq

    cursor = db.questions().find(query).sort("created_at", -1).skip(skip).limit(limit)
    return [QuestionOut.from_document(doc) async for doc in cursor]


@app.get(
    "/stats",
    dependencies=[Depends(require_admin), Depends(rate_limit)],
    tags=["bank"],
)
async def stats() -> dict:
    """What the bank actually contains, by track and tier."""
    pipeline = [
        {"$group": {
            "_id": {"topic": "$topic", "tier": "$tier"},
            "count": {"$sum": 1},
        }},
        {"$sort": {"count": -1}},
    ]
    rows = [r async for r in db.questions().aggregate(pipeline)]
    devices = await db.questions().distinct("device_id")
    return {
        "total": await db.questions().estimated_document_count(),
        "devices": len(devices),
        "users": await db.users().estimated_document_count(),
        "by_track": [
            {"topic": r["_id"]["topic"], "tier": r["_id"]["tier"], "count": r["count"]}
            for r in rows
        ],
    }
