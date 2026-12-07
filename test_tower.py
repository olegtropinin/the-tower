"""Specification of the tower math. Run: python3 -m unittest test_tower"""

import unittest

import tower
from tower import Move, Refusal

N = 64
LAST = 2**64 - 1


def simulate(disks):
    """Reference: the textbook recursive solution, A -> C via B. Yields (disk, src, dst)."""
    def solve(k, src, dst, via):
        if k == 0:
            return
        yield from solve(k - 1, src, via, dst)
        yield k, src, dst
        yield from solve(k - 1, via, dst, src)
    yield from solve(disks, "A", "C", "B")


class ClosedFormMatchesRecursion(unittest.TestCase):
    """Prevents: a wrong closed form silently showing an impossible tower to everyone."""

    def test_every_move_and_every_position_match_the_recursive_simulation_for_1_to_10_disks(self):
        for disks in range(1, 11):
            pegs = {"A": list(range(disks, 0, -1)), "B": [], "C": []}
            self.assertEqual(tower.pegs(0, disks), pegs)
            for k, (disk, src, dst) in enumerate(simulate(disks), start=1):
                self.assertEqual(tower.move_at(k, disks), Move(k, disk, src, dst), f"disks={disks} k={k}")
                pegs[dst].append(pegs[src].pop())
                self.assertEqual(tower.pegs(k, disks), pegs, f"disks={disks} k={k}")
            self.assertEqual(k, tower.total_moves(disks))
            self.assertIsNone(tower.next_move(k, disks))


class SixtyFourDiskEdges(unittest.TestCase):
    """Prevents: precision or off-by-one bugs at the numbers the legend actually reaches."""

    def test_move_0_has_every_disk_on_A_and_the_first_move_is_disk_1_A_to_B(self):
        self.assertEqual(tower.pegs(0), {"A": list(range(64, 0, -1)), "B": [], "C": []})
        self.assertEqual(tower.next_move(0), Move(1, 1, "A", "B"))

    def test_move_1_is_disk_1_A_to_B_and_move_2_is_disk_2_A_to_C(self):
        self.assertEqual(tower.move_at(1), Move(1, 1, "A", "B"))
        self.assertEqual(tower.move_at(2), Move(2, 2, "A", "C"))
        self.assertEqual(tower.pegs(2), {"A": list(range(64, 2, -1)), "B": [1], "C": [2]})

    def test_move_2_pow_63_is_the_largest_disks_only_move_A_to_C(self):
        half = 2**63
        self.assertEqual(tower.pegs(half - 1), {"A": [64], "B": list(range(63, 0, -1)), "C": []})
        self.assertEqual(tower.move_at(half), Move(half, 64, "A", "C"))
        self.assertEqual(tower.pegs(half), {"A": [], "B": list(range(63, 0, -1)), "C": [64]})

    def test_move_2_pow_64_minus_1_finishes_with_every_disk_on_C(self):
        self.assertEqual(tower.total_moves(), LAST)
        self.assertEqual(tower.move_at(LAST).disk, 1)
        self.assertEqual(tower.pegs(LAST), {"A": [], "B": [], "C": list(range(64, 0, -1))})
        self.assertIsNone(tower.next_move(LAST))

    def test_out_of_range_move_numbers_are_rejected_not_wrapped(self):
        for bad in (0, LAST + 1):
            with self.assertRaises(ValueError):
                tower.move_at(bad)
        for bad in (-1, LAST + 1):
            with self.assertRaises(ValueError):
                tower.pegs(bad)


class Decide(unittest.TestCase):
    """The rules of a move request. Prevents: a move that breaks the legend getting through."""

    def test_no_arguments_makes_the_next_move(self):
        self.assertEqual(tower.decide(0), Move(1, 1, "A", "B"))
        self.assertEqual(tower.decide(5), tower.move_at(6))

    def test_the_explicit_next_move_is_accepted(self):
        self.assertEqual(tower.decide(0, "A", "B"), Move(1, 1, "A", "B"))

    def test_a_legal_move_that_is_not_next_is_not_next_and_names_the_real_next_move(self):
        result = tower.decide(0, "A", "C")
        self.assertEqual(result.code, "not_next")
        self.assertIn("disk 1 from A to B", result.message)

    def test_move_numbers_in_messages_have_thousands_separators(self):
        # after 1,633 moves the next move is 1,634: disk 2 from A to C
        self.assertEqual(tower.decide(1633, "B", "A").message,
                         "Legal, but not the legend's next move. Move 1,634 is disk 2 from A to C.")
        self.assertEqual(tower.decide(1633, expect=1000).message,
                         "You expected move 1,000, but the next move is 1,634. Nothing was moved; refresh and try again.")
        self.assertEqual(tower.decide(LAST).message,
                         "The tower is finished: all 18,446,744,073,709,551,615 moves are made.")

    def test_moving_from_an_empty_peg_is_illegal(self):
        self.assertEqual(tower.decide(0, "B", "C").code, "illegal")

    def test_putting_a_larger_disk_on_a_smaller_one_is_illegal(self):
        # after move 1: disk 1 on B, disk 2 on top of A
        result = tower.decide(1, "A", "B")
        self.assertEqual(result.code, "illegal")
        self.assertIn("Disk 2 cannot go onto smaller disk 1", result.message)

    def test_from_equal_to_to_is_illegal(self):
        self.assertEqual(tower.decide(0, "A", "A").code, "illegal")

    def test_expect_equal_to_the_next_move_number_is_accepted(self):
        self.assertEqual(tower.decide(7, expect=8), tower.move_at(8))

    def test_expect_that_is_not_the_next_move_is_stale_and_wins_over_other_checks(self):
        self.assertEqual(tower.decide(7, expect=7).code, "stale")
        self.assertEqual(tower.decide(7, "B", "B", expect=3).code, "stale")

    def test_any_request_on_a_finished_tower_is_finished(self):
        for args in ((), ("A", "C"), (None, None, LAST)):
            result = tower.decide(LAST, *args)
            self.assertIsInstance(result, Refusal)
            self.assertEqual(result.code, "finished")


if __name__ == "__main__":
    unittest.main()
