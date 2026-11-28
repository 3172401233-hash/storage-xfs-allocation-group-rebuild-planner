"""XFS allocation group rebuild planner (simulation only).

This package plans the rebuild of corrupted XFS allocation groups (AGs)
while business I/O is still running. It NEVER touches a real filesystem;
all inputs are plain data structures and all outputs are a textual plan.
"""

from .models import (
    AllocationGroup,
    Extent,
    Inode,
    FreeSpace,
    JournalEntry,
    BusinessIO,
    FaultEvent,
)
from .planner import RebuildPlanner, RebuildPlan, AGPlan

__all__ = [
    "AllocationGroup",
    "Extent",
    "Inode",
    "FreeSpace",
    "JournalEntry",
    "BusinessIO",
    "FaultEvent",
    "RebuildPlanner",
    "RebuildPlan",
    "AGPlan",
]

__version__ = "0.1.0"
