"""MongoDB connection and indexes.

Motor rather than PyMongo because FastAPI is async: a blocking driver would pin the
event loop for the duration of every query, which shows up as latency the moment more
than one device syncs at once.
"""

import os

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

MONGO_URL = os.getenv("MONGO_URL", "mongodb://mongo:27017")
DB_NAME = os.getenv("MONGO_DB", "faqit")

_client: AsyncIOMotorClient | None = None


def client() -> AsyncIOMotorClient:
    global _client
    if _client is None:
        _client = AsyncIOMotorClient(MONGO_URL, serverSelectionTimeoutMS=5000)
    return _client


def db() -> AsyncIOMotorDatabase:
    return client()[DB_NAME]


def questions():
    return db()["questions"]


def users():
    return db()["users"]


def reviews():
    return db()["reviews"]


async def ensure_indexes() -> None:
    """
    Called once at startup.

    `_id` is the fingerprint, so duplicate submissions are rejected by the primary key
    rather than by an application-level check — two devices generating the same question
    cannot race each other into two rows.
    """
    await questions().create_index("tags")
    await questions().create_index([("topic", 1), ("tier", 1)])
    await questions().create_index("created_at")
    await questions().create_index("device_id")
    # _id is the device_id, so re-registering the same install updates rather than
    # duplicating — the user count stays honest without a de-dupe pass.
    await users().create_index("username")
    await users().create_index("last_seen")
    # _id is the device id here too: one review per device, updated rather than appended.
    await reviews().create_index("latest_rating")
    await reviews().create_index("updated_at")


_indexes_ready = False


async def ensure_indexes_once() -> None:
    """Retry index creation lazily, so a cold Mongo recovers without a redeploy."""
    global _indexes_ready
    if _indexes_ready:
        return
    try:
        await ensure_indexes()
        _indexes_ready = True
    except Exception:
        pass


async def ping() -> bool:
    try:
        await client().admin.command("ping")
        return True
    except Exception:
        return False
