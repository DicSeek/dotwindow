"""Bounded regex admission shared by strict and non-strict schema validators."""

import re

__all__ = [
    "MAX_PATTERN_CHARS",
    "MAX_REPEAT_BOUND",
    "_check_safe_regex",
    "check_safe_regex",
]

MAX_PATTERN_CHARS = 256
MAX_REPEAT_BOUND = 256


def _check_safe_regex(pattern, on_error):
    """Accept bounded valid regexes while rejecting ReDoS/backtracking hazards."""
    if type(pattern) is not str or len(pattern) > MAX_PATTERN_CHARS or "\x00" in pattern:
        on_error("Unsupported or oversized schema pattern.")
    try:
        pattern.encode("utf-8")
        re.compile(pattern)
    except (UnicodeError, re.error):
        on_error("Invalid regex pattern in function schema.")
    try:
        import re._parser as sre_parser
    except ImportError:
        import sre_parse as sre_parser
    try:
        parsed = sre_parser.parse(pattern)
    except re.error:
        on_error("Invalid regex pattern in function schema.")

    ignore_case = bool(parsed.state.flags & re.IGNORECASE)
    op_names = {
        sre_parser.MAX_REPEAT,
        sre_parser.MIN_REPEAT,
    }
    if hasattr(sre_parser, "POSSESSIVE_REPEAT"):
        op_names.add(sre_parser.POSSESSIVE_REPEAT)
    forbidden = {
        sre_parser.GROUPREF,
        sre_parser.GROUPREF_EXISTS,
        sre_parser.ASSERT,
        sre_parser.ASSERT_NOT,
    }

    def expand_char(code, icase):
        if not icase:
            return {code}
        ch = chr(code)
        return {code, ord(ch.lower()), ord(ch.upper())}

    def chars_overlap(a, b):
        # tuple: (exact_set, cat_set, any_flag)
        if a[2] or b[2]:
            return True
        if a[0] & b[0]:
            return True
        if a[1] & b[1]:
            return True
        if ("word" in a[1] and "digit" in b[1]) or ("digit" in a[1] and "word" in b[1]):
            return True

        def cat_hits_exact(cats, exact):
            for c in exact:
                ch = chr(c)
                if "digit" in cats and ch.isdigit():
                    return True
                if "space" in cats and ch.isspace():
                    return True
                if "word" in cats and (ch.isalnum() or ch == "_"):
                    return True
            return False

        return cat_hits_exact(a[1], b[0]) or cat_hits_exact(b[1], a[0])

    def merge_chars(parts):
        exact, cats, any_flag = set(), set(), False
        for e, c, a in parts:
            if a:
                return (frozenset(), frozenset(), True)
            exact.update(e)
            cats.update(c)
            if len(exact) > 512:
                return (frozenset(), frozenset(), True)
        return (frozenset(exact), frozenset(cats), any_flag)

    def next_icase(icase, add_flags, del_flags):
        if del_flags & re.IGNORECASE:
            icase = False
        if add_flags & re.IGNORECASE:
            icase = True
        return icase

    def char_info(op, av, icase):
        if op == sre_parser.LITERAL:
            return (frozenset(expand_char(av, icase)), frozenset(), False)
        if op == sre_parser.RANGE:
            lo, hi = av
            if hi - lo > 256:
                return (frozenset(), frozenset(), True)
            chars = set()
            for code in range(lo, hi + 1):
                chars.update(expand_char(code, icase))
            return (frozenset(chars), frozenset(), False)
        if op == sre_parser.CATEGORY:
            if av == sre_parser.CATEGORY_DIGIT:
                return (frozenset(), frozenset({"digit"}), False)
            if av == sre_parser.CATEGORY_SPACE:
                return (frozenset(), frozenset({"space"}), False)
            if av == sre_parser.CATEGORY_WORD:
                return (frozenset(), frozenset({"word"}), False)
            return (frozenset(), frozenset(), True)
        if op == sre_parser.IN:
            if av and av[0][0] == sre_parser.NEGATE:
                return (frozenset(), frozenset(), True)
            return merge_chars(char_info(sub_op, sub_av, icase) for sub_op, sub_av in av)
        if op in (sre_parser.ANY, sre_parser.NOT_LITERAL):
            return (frozenset(), frozenset(), True)
        if op == sre_parser.SUBPATTERN:
            return seq_chars(av[3], next_icase(icase, av[1], av[2]))
        if op == sre_parser.BRANCH:
            return merge_chars(seq_chars(branch, icase) for branch in av[1])
        if op in op_names:
            return seq_chars(av[2], icase)
        if op == sre_parser.AT:
            return (frozenset(), frozenset(), False)
        return (frozenset(), frozenset(), True)

    def seq_chars(seq, icase):
        return merge_chars(char_info(op, av, icase) for op, av in seq)

    def is_nullable(op, av):
        if op in op_names:
            return av[0] == 0 or all(is_nullable(so, sa) for so, sa in av[2])
        if op == sre_parser.SUBPATTERN:
            return all(is_nullable(so, sa) for so, sa in av[3])
        if op == sre_parser.BRANCH:
            return any(all(is_nullable(so, sa) for so, sa in branch) for branch in av[1])
        if op == sre_parser.AT:
            return True
        return False

    def is_variable(op, av):
        if op in op_names:
            return av[0] != av[1] or any(is_variable(so, sa) for so, sa in av[2])
        if op == sre_parser.SUBPATTERN:
            return any(is_variable(so, sa) for so, sa in av[3])
        if op == sre_parser.BRANCH:
            return True
        return False

    def walk(seq, in_repeat, icase):
        prev_var_chars = None
        for op, av in seq:
            if op in forbidden:
                on_error("Unsupported backtracking construct in schema pattern.")
            if op in op_names:
                lo, hi, sub = av
                if lo > MAX_REPEAT_BOUND or (
                    hi != sre_parser.MAXREPEAT and hi > MAX_REPEAT_BOUND
                ):
                    on_error("Excessive repetition bound in schema pattern.")
                variable = lo != hi
                if in_repeat and variable:
                    on_error("Nested variable repetition in schema pattern is not supported.")
                walk(sub, in_repeat or hi > 1 or hi == sre_parser.MAXREPEAT, icase)
            elif op == sre_parser.SUBPATTERN:
                walk(av[3], in_repeat, next_icase(icase, av[1], av[2]))
            elif op == sre_parser.BRANCH:
                if in_repeat:
                    on_error("Alternation inside repetition in schema pattern is not supported.")
                for branch in av[1]:
                    walk(branch, in_repeat, icase)
            if op == sre_parser.AT:
                prev_var_chars = None
                continue
            if is_variable(op, av):
                cur_chars = char_info(op, av, icase)
                if prev_var_chars is not None and chars_overlap(prev_var_chars, cur_chars):
                    on_error("Ambiguous adjacent repetition in schema pattern is not supported.")
                if prev_var_chars is not None and is_nullable(op, av):
                    prev_var_chars = merge_chars((prev_var_chars, cur_chars))
                else:
                    prev_var_chars = cur_chars
            elif not is_nullable(op, av):
                prev_var_chars = None

    walk(parsed, False, ignore_case)


check_safe_regex = _check_safe_regex
