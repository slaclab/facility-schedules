import re

# Schedules print L-10136 or l10136 for L10136.
PRINTED = r"(?<!\d)\d{7}|[LXP]-?\d{5}|[LXP]\d{3}|L[A-Z]\d{2}"
# UED numbers like U110 never reach calendar titles.
IN_TITLE = re.compile(
    rf"(?<![A-Z0-9])(?:{PRINTED})(?![A-Z0-9])", re.ASCII | re.IGNORECASE
)
# Grid labels touch their neighbors: "LW07X392", "D1019223".
IN_GRID = re.compile(rf"(?:{PRINTED}|U\d{{3}})(?!\d)", re.ASCII)


def normalize(number: str) -> str:
    return number.upper().replace("-", "")


def title_proposal(title: str) -> str | None:
    """The one proposal a calendar title names; None for several."""
    numbers = {normalize(number) for number in IN_TITLE.findall(title)}
    return numbers.pop() if len(numbers) == 1 else None


def proposal_number(text: str) -> str | None:
    """The proposal number that is the whole text."""
    return normalize(text) if IN_GRID.fullmatch(text.upper()) else None


def glued_proposals(text: str) -> list[tuple[int, str]]:
    """Each proposal number in a grid label, with its position."""
    return [
        (match.start(), normalize(match.group()))
        for match in IN_GRID.finditer(text.upper())
    ]
