"""Constants and the stable exceptions every storage failure is raised as."""

EMBEDDING_MODEL = "openai/text-embedding-3-large"
DIMENSION = 3072
COLLECTION = "knowledge"
FIELDS = ("source", "id", "title", "text", "url", "updated_at")


class StoreError(Exception):
    """A storage failure. Messages are fixed and content-free; the cause is never chained."""


class StoreBusy(StoreError):
    """Another writer holds this source."""


class StoreInvalid(StoreError, ValueError):
    """An argument or document broke the storage contract."""
