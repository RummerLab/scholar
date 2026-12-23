"""Format Scholar author strings as "Surname, I. I., Surname, I."."""

# Lower-case words that belong to the surname after them ("de Boer", "van der Meer")
_PARTICLES = frozenset("al bin da das de del den der di do dos du la le ten ter van von".split())
# A longer run of capitals is read as a name, not as initials
_MAX_COMPACT_INITIALS = 3


def _initials_of(word: str, mixed_case: bool) -> list[str]:
    """Initials of one given name: "John" is J, while "JL", "J.L." and "J-L" are J and L."""
    initials = []
    for part in word.split("."):
        letters = "".join(char for char in part if char.isalpha())
        if mixed_case and letters.isupper() and len(letters) <= _MAX_COMPACT_INITIALS:
            initials.extend(letters)
        elif letters:
            initials.append(letters[0].upper())
    return initials


def _surname_start(words: list[str]) -> int:
    start = len(words) - 1
    while start > 0 and words[start - 1] in _PARTICLES:
        start -= 1
    # "Anna Van der Meer": the capitalised particle belongs to the surname too
    if start < len(words) - 1 and start > 1 and words[start - 1].lower() in _PARTICLES:
        start -= 1
    return start


# Based on https://stackoverflow.com/questions/41005700/function-that-returns-capitalized-initials-of-name
def initialize(fullname: str | None) -> str:
    """Return one name as "Surname, I. I.", keeping the surname's capitals if it has any."""
    if not fullname or not isinstance(fullname, str):
        return ""
    words = fullname.split()
    if not words:
        return ""
    start = _surname_start(words)
    last = words[-1]
    if last.isupper() or last.islower():
        last = last.title()
    surname = " ".join([*words[start:-1], last])
    mixed_case = any(char.islower() for char in fullname)
    initials = [i for word in words[:start] for i in _initials_of(word, mixed_case)]
    return f"{surname}, " + " ".join(f"{initial}." for initial in initials)


def format_name(family: str, given: str) -> str:
    """One name as "Surname, I. I." when family and given names are already separate."""
    if family.isupper() or family.islower():
        family = family.title()
    mixed_case = any(char.islower() for char in f"{given} {family}")
    initials = [i for word in given.split() for i in _initials_of(word, mixed_case)]
    return f"{family}, {' '.join(f'{i}.' for i in initials)}".rstrip(", ")


def standardise_authors(authors: str | None) -> str:
    """Format a Scholar author list, whose names are separated by " and "."""
    if authors is None:
        return ""
    # A name without initials must not leave ", , " in the list
    names = (initialize(name).rstrip(", ") for name in authors.split(" and "))
    return ", ".join(name for name in names if name)
