"""Deterministic guards before and after the optional outline-review model call."""
import difflib
import re
import unicodedata


def markdown_headings(text: str, min_level: int = 3) -> list[tuple[int, str]]:
    headings = []
    fence = None
    for line in (text or "").splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = (token[0], len(token))
            elif token[0] == fence[0] and len(token) >= fence[1]:
                fence = None
            continue
        if fence:
            continue
        match = re.match(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$", line)
        if match and len(match.group(1)) >= min_level:
            headings.append((len(match.group(1)), match.group(2).strip()))
    return headings


def _normalized(text: str) -> str:
    # Image paths, line wrapping and inline Markdown are presentation changes.
    text = re.sub(r"!\[[^\]]*\]\([^\n]*\)", "", text or "")
    text = re.sub(r"(?m)^ {0,3}##[ \t]+.*$", "", text)
    return re.sub(r"[\s*_`]", "", unicodedata.normalize("NFKC", text))


def outline_review_reason(baseline: str | None, current: str) -> str | None:
    """First confirmation establishes a baseline; review only material later edits.

    A structural addition/removal/reorder qualifies even when short. Otherwise
    require >=300 changed characters AND >=15% of the chapter, not minor polishing.
    """
    if baseline is None or not baseline.strip() or not current.strip():
        return None
    before, after = _normalized(baseline), _normalized(current)
    if before == after:
        return None
    old_headings = markdown_headings(baseline)
    new_headings = markdown_headings(current)
    if old_headings != new_headings:
        small_renames = len(old_headings) == len(new_headings) and all(
            a[0] == b[0] and difflib.SequenceMatcher(None, _normalized(a[1]), _normalized(b[1])).ratio() >= 0.8
            for a, b in zip(old_headings, new_headings)
        )
        reordered = old_headings != new_headings and sorted(old_headings) == sorted(new_headings)
        if not small_renames or reordered:
            return "章节内部小标题的数量、层级、顺序或主题发生实质变化"
    # Trim common edges before diffing: small edits in long chapters remain cheap.
    prefix = 0
    while prefix < min(len(before), len(after)) and before[prefix] == after[prefix]:
        prefix += 1
    old_tail, new_tail = before[prefix:], after[prefix:]
    suffix = 0
    while suffix < min(len(old_tail), len(new_tail)) and old_tail[-suffix - 1] == new_tail[-suffix - 1]:
        suffix += 1
    if suffix:
        old_tail, new_tail = old_tail[:-suffix], new_tail[:-suffix]
    # Disable autojunk for normal chapters (repeated Chinese characters are meaningful).
    matcher = difflib.SequenceMatcher(None, old_tail, new_tail, autojunk=max(len(old_tail), len(new_tail)) > 20000)
    changed = sum(max(b - a, d - c) for op, a, b, c, d in matcher.get_opcodes() if op != "equal")
    size = max(len(before), len(after), 1)
    if changed >= 300 and changed / size >= 0.15:
        return f"正文累计变更约 {changed} 字，占本段约 {changed / size:.0%}"
    return None


def valid_local_outline(suggestion: str | None, content: str) -> bool:
    """A local outline must retain every real subsection heading, in order."""
    if not suggestion or not suggestion.strip() or suggestion.strip() == "无":
        return False
    if any(level <= 2 for level, _ in markdown_headings(suggestion, min_level=1)):
        return False
    return markdown_headings(suggestion) == markdown_headings(content)
