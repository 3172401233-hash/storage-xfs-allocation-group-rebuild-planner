"""Data models for the XFS AG rebuild planner.

Everything here is a plain in-memory description of filesystem state.
No real device, mount point or file is ever accessed.
"""

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class Extent:
    """A physical extent inside an allocation group."""

    start_block: int
    length: int
    owner_ino: Optional[int] = None
    # True when the extent belongs to metadata that was already rebuilt
    # but is still referenced by old inodes (stale reference).
    stale: bool = False
    # True when the extent is shared (reflink) and must not be freed
    # while other owners exist.
    shared: bool = False

    @property
    def end_block(self):
        return self.start_block + self.length

    def overlaps(self, other):
        return self.start_block < other.end_block and other.start_block < self.end_block


@dataclass
class Inode:
    """A file inode living in one AG."""

    ino: int
    ag_id: int
    extents: List[Extent] = field(default_factory=list)
    path: str = ""

    def display_name(self):
        return self.path or "ino:%d" % self.ino


@dataclass
class AllocationGroup:
    """One XFS allocation group."""

    ag_id: int
    total_blocks: int
    free_blocks: int
    corrupt: bool = False
    # 0.0 (healthy) .. 1.0 (fully destroyed) corruption severity.
    severity: float = 0.0
    # AG frozen by xfs_freeze / admin: must not be rebuilt now.
    frozen: bool = False
    # Metadata checksum (e.g. crc32c) of the AG header still verifies.
    checksum_ok: bool = True
    # Set when a previous rebuild attempt was interrupted mid-way.
    rebuild_interrupted: bool = False

    @property
    def used_blocks(self):
        return self.total_blocks - self.free_blocks


@dataclass
class FreeSpace:
    """A free extent recorded in the AG free-space trees."""

    ag_id: int
    start_block: int
    length: int


@dataclass
class JournalEntry:
    """A pending (not yet checkpointed) log transaction."""

    seq: int
    ag_id: int
    committed: bool
    description: str = ""


@dataclass
class BusinessIO:
    """Current business workload I/O pressure."""

    read_iops: int = 0
    write_iops: int = 0
    # Hard platform ceiling the storage can sustain.
    max_iops: int = 1000
    # Fraction of headroom that must stay reserved for the business.
    reserve_ratio: float = 0.2


@dataclass
class FaultEvent:
    """An observed fault: corruption, repair failure or interruption."""

    kind: str  # "corruption" | "repair_failure" | "interruption"
    ag_id: int
    seq: int = 0
    detail: str = ""
