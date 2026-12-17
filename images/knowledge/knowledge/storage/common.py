"""Constants, the stable exceptions every storage failure is raised as, and vector normalization."""

import array
import math

EMBEDDING_MODEL = "openai/text-embedding-3-large"
DIMENSION = 3072
COLLECTION = "knowledge"
FIELDS = ("source", "id", "title", "text", "url", "updated_at")


class StoreError(Exception):
    """A storage failure. Messages are fixed and content-free; the cause is never chained."""


class StoreBusy(StoreError):
    """Another writer holds this source, or a search kept crossing publishes."""


class StoreCleanupError(StoreError):
    """Publish was acknowledged, but deleting older vectors failed."""


class StoreInvalid(StoreError, ValueError):
    """An argument or document broke the storage contract."""


def unit_vector(value) -> list[float] | None:
    """`value` scaled to unit length in binary64, then narrowed to binary32 (Qdrant's width).

    None unless it is DIMENSION finite real numbers, not all zero. Dividing by the largest
    magnitude first means no finite input overflows to infinity or underflows to all zeros, and
    cosine similarity, the only use of the vector, does not depend on its length.
    """
    if (not isinstance(value, (list, tuple)) or len(value) != DIMENSION
            or not all(type(x) in (int, float) for x in value)):
        return None
    try:
        floats = [float(x) for x in value]
    except OverflowError:
        return None
    if not all(map(math.isfinite, floats)):
        return None
    scale = max(map(abs, floats))
    if not scale:
        return None
    scaled = [x / scale for x in floats]
    norm = math.sqrt(math.fsum(x * x for x in scaled))
    return array.array("f", [x / norm for x in scaled]).tolist()
