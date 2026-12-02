"""Fast tests on synthetic letter examples (letters = intervals; space = rest to the next beat; '|' = voices).
The expectations are the rules documented in motif_rules_examples.txt."""
from helpers import letters


def _one(spec, key):
    got = letters(spec)
    assert key in got, f'{spec!r}: motif {key} not found, got {sorted(got)}'
    return got[key]


# ── 1. what is one occurrence ───────────────────────────────────────────────────────────────────
def test_separate_figures():
    assert _one('abc abc abc', ('abc', 0)) == (3, 3, 0, 0)


def test_occurrences_may_not_share_a_note():
    assert ('abc', 0) not in letters('abcabc')


def test_connecting_step_is_enough():
    assert _one('abcjabcjabc', ('abc', 0)) == (3, 3, 0, 0)


def test_greedy_left_to_right():
    assert _one('aaaaaaa', ('aaa', 0)) == (2, 2, 0, 0)
    assert _one('aaaaaaaaaaaaaaa', ('aaaaaaa', 0)) == (2, 2, 0, 0)


def test_pattern_never_contains_a_rest():
    assert _one('abc abc', ('abc', 0)) == (2, 2, 0, 0)


def test_all_unison_pattern_is_not_a_motif():
    assert letters('0000000') == {}


# ── 2. metric phase ─────────────────────────────────────────────────────────────────────────────
def test_other_phase_is_another_motif():
    got = letters('abcjabcjjabc')
    assert got[('abc', 0)][0] == 2          # the third abc (phase 1) is alone, not added


# ── 3. voices and inversions ────────────────────────────────────────────────────────────────────
def test_same_onset_in_two_voices_counts_once():
    assert _one('abc abc|abc abc', ('abc', 0)) == (2, 2, 0, 0)


def test_inversion_is_merged():
    assert _one('abcjABC', ('abc', 0)) == (2, 1, 1, 0)
    assert _one('abcjabcjABC', ('abc', 0)) == (3, 2, 1, 0)


def test_coinciding_direct_and_inverted_are_counted_in_both_forms():
    """The rule restored 2026-12-02: union counts the onset once, each form counts it."""
    n, d, i, b = _one('abc abc|ABC ABC', ('abc', 0))
    assert (n, d, i, b) == (2, 0, 0, 2)
    n, d, i, b = _one('abc abc|ABC', ('abc', 0))          # only the first onset coincides
    assert (n, d, i, b) == (2, 1, 0, 1)
    assert d + b == 2 and i + b == 1                       # x2 direct, 1 inverted, union 2


def test_shared_turning_note_of_direct_and_inverted():
    n, d, i, b = _one('aaaaAAAA', ('aaaa', 0))
    assert n == 2 and (d, i) == (1, 1)                    # the apex belongs to both gestures


# ── 4. dictionary selection ─────────────────────────────────────────────────────────────────────
def test_subpattern_dominance():
    got = letters('abcd abcd abcd')
    assert ('abcd', 0) in got and ('abc', 0) not in got


def test_subpattern_with_own_occurrences_stays():
    got = letters('abcd abcd abcd abc abc')
    assert got[('abc', 0)][0] == 5 and got[('abcd', 0)][0] == 3


def test_linear_window_child_contained_in_parent_is_dropped():
    got = letters('aBBB aBBB aBBB aBB aBB')
    assert ('aBB', 0) in got and ('aBBB', 0) in got
    assert all(k[0] != 'BBB' for k in got)


def test_tiling_factor_three_folds_factor_four_does_not():
    k3 = letters('abcfabcgabc abcfabcgabc abcfabcgabc')
    assert ('abc', 0) not in k3
    k4 = letters('abcfabcgabchabc abcfabcgabchabc abcfabcgabchabc')
    assert k4[('abc', 0)][0] == 12


def test_periodic_line_keeps_the_known_windows():
    got = letters('abcdabcdabcd')
    assert {('abc', 0), ('cd', 2), ('abcd', 0), ('cda', 2)} <= set(got)
