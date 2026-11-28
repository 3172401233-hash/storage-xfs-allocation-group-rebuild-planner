"""Unit tests for the XFS AG rebuild planner (simulation only)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xfs_ag_planner import (  # noqa: E402
    AllocationGroup,
    BusinessIO,
    Extent,
    FaultEvent,
    FreeSpace,
    Inode,
    JournalEntry,
    RebuildPlanner,
)


def make_base_state():
    ags = [
        AllocationGroup(ag_id=0, total_blocks=1000, free_blocks=400),
        AllocationGroup(ag_id=1, total_blocks=1000, free_blocks=100,
                        corrupt=True, severity=0.8),
        AllocationGroup(ag_id=2, total_blocks=1000, free_blocks=500,
                        corrupt=True, severity=0.3),
    ]
    inodes = [
        Inode(ino=10, ag_id=1, path="/data/a.db",
              extents=[Extent(start_block=100, length=10, owner_ino=10)]),
        Inode(ino=11, ag_id=0, path="/data/b.db",
              extents=[Extent(start_block=10, length=5, owner_ino=11)]),
    ]
    free = [FreeSpace(ag_id=1, start_block=900, length=100)]
    journal = [JournalEntry(seq=1, ag_id=1, committed=True)]
    io = BusinessIO(read_iops=100, write_iops=100, max_iops=1000,
                    reserve_ratio=0.2)
    faults = [FaultEvent(kind="corruption", ag_id=1)]
    return ags, inodes, free, journal, io, faults


class TestRepairableScope(unittest.TestCase):
    def test_partial_corruption_scope(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        self.assertEqual(plan.repairable_ag_ids, [1, 2])
        # AG 1 is more corrupt so it is rebuilt first.
        self.assertEqual(plan.rebuild_order, [1, 2])
        self.assertEqual(plan.ag_plans[0].action if 0 in plan.ag_plans else "absent", "absent")

    def test_frozen_ag_deferred(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        ags[1].frozen = True
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        self.assertEqual(plan.repairable_ag_ids, [2])
        self.assertEqual(plan.ag_plans[1].action, "defer_frozen")

    def test_bad_checksum_without_journal_skipped(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        ags[2].checksum_ok = False  # no committed journal covers AG 2
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        self.assertEqual(plan.repairable_ag_ids, [1])
        self.assertEqual(plan.ag_plans[2].action, "skip")
        self.assertIn("xfs_repair", plan.ag_plans[2].reason)

    def test_bad_checksum_with_journal_repairable(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        ags[2].checksum_ok = False
        journal.append(JournalEntry(seq=2, ag_id=2, committed=True))
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        self.assertIn(2, plan.repairable_ag_ids)


class TestConcurrentWrites(unittest.TestCase):
    def test_safe_io_budget_respects_business_writes(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        io.write_iops = 500
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        # headroom = 1000 - 600 = 400; budget = 400 * 0.8 = 320
        self.assertEqual(plan.safe_io_budget_iops, 320)
        self.assertTrue(any("throttle" in n for n in plan.notes))

    def test_budget_never_negative_when_saturated(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        io.read_iops = 900
        io.write_iops = 500
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        self.assertEqual(planner.plan().safe_io_budget_iops, 0)

    def test_uncommitted_journal_prioritised(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        journal.append(JournalEntry(seq=3, ag_id=2, committed=False))
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        # AG 2 has pending journal work, so it jumps ahead of AG 1.
        self.assertEqual(plan.rebuild_order[0], 2)
        self.assertIn("uncommitted", plan.ag_plans[2].reason)


class TestStaleExtentsAndAffectedFiles(unittest.TestCase):
    def test_stale_extent_marks_file_affected(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        inodes[1].extents.append(
            Extent(start_block=200, length=4, owner_ino=11, stale=True))
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        self.assertIn("/data/a.db", plan.affected_files)
        self.assertIn("/data/b.db", plan.affected_files)
        self.assertTrue(any("stale" in n for n in plan.notes))

    def test_healthy_ag_file_not_affected(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        self.assertNotIn("/data/b.db", plan.affected_files)


class TestRepairFailureAndInterruption(unittest.TestCase):
    def test_repair_failure_triggers_rollback(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        faults.append(FaultEvent(kind="repair_failure", ag_id=1,
                                 detail="btree rebuild crashed"))
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        self.assertEqual(plan.repairable_ag_ids, [2])
        self.assertEqual(plan.ag_plans[1].action, "rollback")
        self.assertTrue(plan.rollback_steps)
        self.assertTrue(any("restore old extent references" in s
                            for s in plan.rollback_steps))

    def test_interrupted_rebuild_resumes_from_checkpoint(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        ags[1].rebuild_interrupted = True
        faults.append(FaultEvent(kind="interruption", ag_id=1))
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        self.assertEqual(plan.ag_plans[1].action, "resume")
        self.assertTrue(plan.ag_plans[1].checkpoints[0].startswith("resume"))
        # Interrupted AG is resumed before the fresh rebuild of AG 2.
        self.assertEqual(plan.rebuild_order[0], 1)

    def test_every_rebuild_ag_has_rollback_steps(self):
        ags, inodes, free, journal, io, faults = make_base_state()
        planner = RebuildPlanner(ags, inodes, free, journal, io, faults)
        plan = planner.plan()
        for ag_id in plan.rebuild_order:
            self.assertTrue(plan.ag_plans[ag_id].rollback_steps)
            self.assertTrue(plan.ag_plans[ag_id].checkpoints)


if __name__ == "__main__":
    unittest.main()
