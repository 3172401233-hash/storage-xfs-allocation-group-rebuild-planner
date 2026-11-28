"""Rebuild planning logic for corrupted XFS allocation groups.

The planner is pure: it consumes snapshots of AG/inode/extent/free-space/
journal/business-IO/fault state and produces a RebuildPlan. It performs
no I/O and never modifies any real filesystem.
"""

from dataclasses import dataclass, field
from typing import Dict, List

from .models import (
    AllocationGroup,
    BusinessIO,
    FaultEvent,
    FreeSpace,
    Inode,
    JournalEntry,
)


@dataclass
class AGPlan:
    """Per-AG decision produced by the planner."""

    ag_id: int
    action: str  # "rebuild" | "resume" | "defer_frozen" | "rollback" | "skip"
    reason: str
    checkpoints: List[str] = field(default_factory=list)
    rollback_steps: List[str] = field(default_factory=list)


@dataclass
class RebuildPlan:
    """Full planning result."""

    repairable_ag_ids: List[int] = field(default_factory=list)
    rebuild_order: List[int] = field(default_factory=list)
    ag_plans: Dict[int, AGPlan] = field(default_factory=dict)
    affected_files: List[str] = field(default_factory=list)
    safe_io_budget_iops: int = 0
    rollback_steps: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


class RebuildPlanner(object):
    """Plans AG rebuilds given a filesystem state snapshot."""

    def __init__(self, allocation_groups, inodes, free_space, journal,
                 business_io, fault_events):
        # type: (List[AllocationGroup], List[Inode], List[FreeSpace], List[JournalEntry], BusinessIO, List[FaultEvent]) -> None
        self.ags = {ag.ag_id: ag for ag in allocation_groups}
        self.inodes = list(inodes)
        self.free_space = list(free_space)
        self.journal = list(journal)
        self.business_io = business_io
        self.fault_events = list(fault_events)

    # ------------------------------------------------------------------
    # I/O budget
    # ------------------------------------------------------------------
    def safe_io_budget(self):
        """IOPS the rebuild may consume without starving the business."""
        io = self.business_io
        current = io.read_iops + io.write_iops
        headroom = max(0, io.max_iops - current)
        budget = int(headroom * (1.0 - io.reserve_ratio))
        return max(0, budget)

    # ------------------------------------------------------------------
    # Journal helpers
    # ------------------------------------------------------------------
    def _uncommitted_journal_ags(self):
        return {e.ag_id for e in self.journal if not e.committed}

    def _journal_covers(self, ag_id):
        return any(e.ag_id == ag_id and e.committed for e in self.journal)

    def _failed_ags(self):
        return {f.ag_id for f in self.fault_events if f.kind == "repair_failure"}

    # ------------------------------------------------------------------
    # Repairable scope
    # ------------------------------------------------------------------
    def repairable_scope(self):
        """AG ids that can be rebuilt online right now."""
        failed = self._failed_ags()
        scope = []
        for ag in sorted(self.ags.values(), key=lambda a: a.ag_id):
            if not ag.corrupt:
                continue
            if ag.frozen:
                continue
            if ag.ag_id in failed:
                continue
            if not ag.checksum_ok and not self._journal_covers(ag.ag_id):
                # Metadata checksum broken and no committed journal
                # coverage: online rebuild cannot trust anything here.
                continue
            scope.append(ag.ag_id)
        return scope

    # ------------------------------------------------------------------
    # Rebuild order
    # ------------------------------------------------------------------
    def rebuild_order(self, scope):
        """Order AGs: interrupted resumes first, then by severity desc."""
        uncommitted = self._uncommitted_journal_ags()

        def key(ag_id):
            ag = self.ags[ag_id]
            # Lower tuple sorts earlier.
            return (
                0 if ag.rebuild_interrupted else 1,
                0 if ag_id in uncommitted else 1,
                -ag.severity,
                ag_id,
            )

        return sorted(scope, key=key)

    # ------------------------------------------------------------------
    # Affected files
    # ------------------------------------------------------------------
    def affected_files(self):
        """Files in corrupt AGs or still referencing stale extents."""
        corrupt_ids = {ag.ag_id for ag in self.ags.values() if ag.corrupt}
        names = []
        for ino in self.inodes:
            in_corrupt_ag = ino.ag_id in corrupt_ids
            has_stale = any(ex.stale for ex in ino.extents)
            if in_corrupt_ag or has_stale:
                names.append(ino.display_name())
        return sorted(set(names))

    # ------------------------------------------------------------------
    # Per-AG plan
    # ------------------------------------------------------------------
    def _checkpoints_for(self, ag):
        steps = [
            "freeze AG %d metadata (xfs_freeze semantics)" % ag.ag_id,
            "verify AG header/AGF/AGI checksums",
            "replay committed journal entries for AG %d" % ag.ag_id,
            "rebuild free-space B+trees from extent scan",
            "re-point stale extent references to rebuilt metadata",
            "verify rebuilt metadata checksums",
            "unfreeze AG %d and resume business I/O" % ag.ag_id,
        ]
        if ag.rebuild_interrupted:
            # Resume from the first checkpoint that is not durable yet.
            return ["resume from checkpoint: %s" % steps[3]] + steps[3:]
        return steps

    def _rollback_for(self, ag):
        return [
            "quiesce rebuild worker for AG %d" % ag.ag_id,
            "discard partially rebuilt metadata for AG %d" % ag.ag_id,
            "restore old extent references from pre-rebuild snapshot",
            "re-run journal replay to re-establish consistent metadata",
            "unfreeze AG %d" % ag.ag_id,
            "notify operator: AG %d requires offline xfs_repair" % ag.ag_id,
        ]

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------
    def plan(self):
        # type: () -> RebuildPlan
        result = RebuildPlan()
        result.safe_io_budget_iops = self.safe_io_budget()
        result.affected_files = self.affected_files()

        failed = self._failed_ags()
        uncommitted = self._uncommitted_journal_ags()
        scope = self.repairable_scope()
        result.repairable_ag_ids = scope
        result.rebuild_order = self.rebuild_order(scope)

        for ag in sorted(self.ags.values(), key=lambda a: a.ag_id):
            if not ag.corrupt:
                continue
            if ag.ag_id in failed:
                ag_plan = AGPlan(
                    ag_id=ag.ag_id,
                    action="rollback",
                    reason="previous repair failed; roll back partial state",
                    rollback_steps=self._rollback_for(ag),
                )
                result.rollback_steps.extend(ag_plan.rollback_steps)
            elif ag.frozen:
                ag_plan = AGPlan(
                    ag_id=ag.ag_id,
                    action="defer_frozen",
                    reason="AG is frozen; rebuild deferred until unfreeze",
                )
            elif not ag.checksum_ok and not self._journal_covers(ag.ag_id):
                ag_plan = AGPlan(
                    ag_id=ag.ag_id,
                    action="skip",
                    reason="checksum invalid and no journal coverage; "
                           "needs offline xfs_repair",
                )
            else:
                action = "resume" if ag.rebuild_interrupted else "rebuild"
                reason = "resume interrupted rebuild from checkpoint" \
                    if ag.rebuild_interrupted else "online rebuild"
                if ag.ag_id in uncommitted:
                    reason += "; uncommitted journal entries must replay first"
                ag_plan = AGPlan(
                    ag_id=ag.ag_id,
                    action=action,
                    reason=reason,
                    checkpoints=self._checkpoints_for(ag),
                    rollback_steps=self._rollback_for(ag),
                )
            result.ag_plans[ag.ag_id] = ag_plan

        if self.business_io.write_iops > 0 and scope:
            result.notes.append(
                "business writes in flight: throttle rebuild to %d IOPS"
                % result.safe_io_budget_iops
            )
        stale_owners = [i for i in self.inodes
                        if any(ex.stale for ex in i.extents)]
        if stale_owners:
            result.notes.append(
                "%d inode(s) still reference stale extents from "
                "partially rebuilt AGs" % len(stale_owners)
            )
        return result
