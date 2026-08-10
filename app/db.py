"""MongoDB connection and indexes.

Motor rather than PyMongo because FastAPI is async: a blocking driver would pin the
event loop for the duration of every query, which shows up as latency the moment more
than one device syncs at once.
"""

import os

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

# No default host. The previous fallback was "mongodb://mongo:27017" — a Docker
# Compose service name from before this deployed to Railway. An unset variable then
# surfaced as "mongo:27017 Name or service not known", which reads like a DNS fault
# rather than what it is: a missing config value.
MONGO_URL = os.getenv("MONGO_URL", "")
DB_NAME = os.getenv("MONGO_DB", "faqit")

_client: AsyncIOMotorClient | None = None


class MongoNotConfigured(RuntimeError):
    """Raised instead of connecting to nothing, so the cause is unambiguous."""


def client() -> AsyncIOMotorClient:
    global _client
    if not MONGO_URL:
        raise MongoNotConfigured(
            "MONGO_URL is not set. In Railway, add it under your service -> Variables. "
            "Atlas gives you a mongodb+srv:// string; URL-encode any special characters "
            "in the password."
        )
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


async def ping() -> tuple[bool, str]:
    """Returns (ok, reason). The reason is what makes /health worth calling."""
    if not MONGO_URL:
        return False, "MONGO_URL is not set in the environment"
    try:
        await client().admin.command("ping")
        return True, "connected"
    except Exception as exc:
        return False, str(exc)[:200]
