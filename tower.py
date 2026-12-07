"""Pure math of the shared Tower of Hanoi. No I/O, no clock, no globals that change.

The whole state of the tower is one integer `n`: how many moves of the optimal
(legend) sequence have been made. Every disk position is a closed-form function of
`n`, so nothing but `n` ever needs to be stored.

Closed form, for a tower of `disks` disks moving from peg A (0) to peg C (2):
- move k (1-based) moves disk d = ctz(k) + 1;
- disk d has moved t(d, k) = (k + 2^(d-1)) >> d times after k moves;
- disk d steps s = 2 if (disks - d) is even else 1 pegs (mod 3) per move,
  so it sits on peg (s * t) % 3 after k moves.
test_tower.py checks this against a recursive simulation for 1..10 disks.
"""

from typing import NamedTuple, Optional

DISKS = 64
PEGS = ("A", "B", "C")


class Move(NamedTuple):
    move: int  # 1-based number of the move in the legend sequence
    disk: int  # 1 is the smallest disk
    src: str   # "A" | "B" | "C"
    dst: str

    def as_dict(self) -> dict:
        return {"move": self.move, "disk": self.disk, "from": self.src, "to": self.dst}


class Refusal(NamedTuple):
    """Why a requested move was not made. `code` is the API error code."""
    code: str     # "finished" | "stale" | "illegal" | "not_next"
    message: str


def total_moves(disks: int = DISKS) -> int:
    return (1 << disks) - 1


def disk_for_move(k: int) -> int:
    """Disk moved by move k: the number of trailing zero bits of k, plus one."""
    return (k & -k).bit_length()


def times_moved(disk: int, k: int) -> int:
    """How many times `disk` has moved after the first k moves."""
    return (k + (1 << (disk - 1))) >> disk


def _step(disk: int, disks: int) -> int:
    return 2 if (disks - disk) % 2 == 0 else 1


def peg_of(disk: int, n: int, disks: int = DISKS) -> int:
    """Index (0, 1, 2) of the peg `disk` sits on after n moves."""
    return (_step(disk, disks) * times_moved(disk, n)) % 3


def _check_n(n: int, disks: int) -> None:
    if not 0 <= n <= total_moves(disks):
        raise ValueError(f"n must be in 0..{total_moves(disks)}, got {n}")


def move_at(k: int, disks: int = DISKS) -> Move:
    """The k-th move (1-based) of the legend sequence."""
    if not 1 <= k <= total_moves(disks):
        raise ValueError(f"move must be in 1..{total_moves(disks)}, got {k}")
    d = disk_for_move(k)
    s = _step(d, disks)
    t = times_moved(d, k)
    return Move(k, d, PEGS[(s * (t - 1)) % 3], PEGS[(s * t) % 3])


def next_move(n: int, disks: int = DISKS) -> Optional[Move]:
    """The move that follows n moves, or None when the tower is finished."""
    _check_n(n, disks)
    return None if n == total_moves(disks) else move_at(n + 1, disks)


def pegs(n: int, disks: int = DISKS) -> dict:
    """Disks on each peg after n moves, bottom to top (largest first)."""
    _check_n(n, disks)
    out = {p: [] for p in PEGS}
    for d in range(disks, 0, -1):
        out[PEGS[peg_of(d, n, disks)]].append(d)
    return out


def decide(n: int, src: Optional[str] = None, dst: Optional[str] = None,
           expect: Optional[int] = None, disks: int = DISKS):
    """Decide what a move request does to a tower that has made n moves.

    Returns the Move to make, or a Refusal. Precedence: finished, then stale
    (the caller's view is out of date, so its explicit move means nothing), then
    illegal (breaks the rules), then not_next (legal, but not the legend's move).
    `src`/`dst` are both None (make the next move) or both peg letters.
    """
    nxt = next_move(n, disks)
    if nxt is None:
        return Refusal("finished", f"The tower is finished: all {total_moves(disks):,} moves are made.")
    if expect is not None and expect != nxt.move:
        return Refusal("stale", f"You expected move {expect:,}, but the next move is {nxt.move:,}. "
                                "Nothing was moved; refresh and try again.")
    if src is None and dst is None:
        return nxt
    if src == dst:
        return Refusal("illegal", f"From and to are the same peg ({src}).")
    state = pegs(n, disks)
    if not state[src]:
        return Refusal("illegal", f"Peg {src} is empty.")
    top = state[src][-1]
    if state[dst] and state[dst][-1] < top:
        return Refusal("illegal", f"Disk {top} cannot go onto smaller disk {state[dst][-1]}.")
    if (src, dst) != (nxt.src, nxt.dst):
        return Refusal("not_next", f"Legal, but not the legend's next move. Move {nxt.move:,} is "
                                   f"disk {nxt.disk} from {nxt.src} to {nxt.dst}.")
    return nxt
