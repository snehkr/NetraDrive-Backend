import logging

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.config import settings

logger = logging.getLogger(__name__)

# tz_aware makes every datetime come back as UTC-aware, so the API emits an
# explicit offset and browsers don't misread the timestamps as local time.
client = AsyncIOMotorClient(settings.mongo_uri, tz_aware=True)
db = client[settings.db_name]

# Collections
user_collection = db["users"]
file_collection = db["files"]
folder_collection = db["folders"]
progress_collection = db["progress"]
upload_job_collection = db["upload_jobs"]
shared_link_collection = db["shared_links"]
thumbnail_collection = db["thumbnails"]


# Indexes Initialization
async def init_indexes():
    """Create indexes to speed up queries."""
    # 1. Files: Frequent lookups by folder, owner, and hash (deduplication)
    await file_collection.create_index([("folder_id", 1), ("owner_id", 1)])
    await file_collection.create_index([("owner_id", 1), ("is_deleted", 1)])
    await file_collection.create_index([("owner_id", 1), ("created_at", -1)])
    await file_collection.create_index("hash")
    try:
        await file_collection.create_index(
            [("owner_id", 1), ("hash", 1)], unique=True,
            partialFilterExpression={"hash": {"$type": "string"}},
        )
    except DuplicateKeyError:
        # Preserve legacy copies. The serialized insert check still prevents new ones.
        logger.warning("Existing duplicate files prevent the owner/hash index. Review before deduplicating.")


    # 2. Folders: Parent lookup and preventing duplicate names in same folder
    await folder_collection.create_index([("parent_id", 1), ("owner_id", 1)])
    await folder_collection.create_index([("owner_id", 1), ("is_deleted", 1)])
    # Unique constraint: No two folders with same name in the same parent folder
    await folder_collection.create_index(
        [("name", 1), ("parent_id", 1), ("owner_id", 1)],
        unique=True,
        partialFilterExpression={"is_deleted": False},
    )

    # 3. Users: Ensure usernames are unique
    await user_collection.create_index("username", unique=True)
    try:
        await user_collection.create_index("email", unique=True)
    except PyMongoError as e:
        # Accounts created before this index existed may share an address.
        # Signup still checks, so don't stop the server from starting.
        logger.warning("Could not create the unique email index: %s", e)

    # 4. Shared Links: Fast lookups by file and by owner
    await shared_link_collection.create_index("file_id")
    await shared_link_collection.create_index("owner_id")

    # 5. Transfers
    await progress_collection.create_index("task_id")
    await progress_collection.create_index([("user_id", 1), ("updated_at", -1)])
    await upload_job_collection.create_index("job_id")

    logger.info("Database indexes initialized.")


async def fail_interrupted_transfers():
    """
    Transfers live in memory, so anything still marked as running belongs to a
    previous process and will never finish. Close those records on startup.
    """
    reason = "Interrupted by a server restart"
    await upload_job_collection.update_many(
        {"status": {"$in": ["pending", "downloading", "processing"]}},
        {"$set": {"status": "failed", "error_message": reason}},
    )
    await progress_collection.update_many(
        {"status": {"$in": ["queued", "downloading", "in_progress"]}},
        {"$set": {"status": "failed", "error": reason}},
    )
