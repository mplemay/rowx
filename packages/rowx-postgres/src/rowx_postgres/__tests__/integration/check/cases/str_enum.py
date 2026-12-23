from dataclasses import dataclass
from enum import StrEnum, auto

from rowx import query


class Mood(StrEnum):
    SAD = "sad"
    OK = auto()
    HAPPY = "happy"


# a member the database has no label for is fine for a result
class Wide(StrEnum):
    SAD = "sad"
    OK = "ok"
    HAPPY = "happy"
    CALM = "calm"


class Narrow(StrEnum):
    SAD = "sad"


@dataclass
class Row:
    c_mood: Mood | None
    c_mood_array: list[Mood] | None


def queries() -> None:
    query[Row](t"SELECT c_mood, c_mood_array FROM all_types")
    query[Wide | None](t"SELECT c_mood FROM all_types")
    query[str | None](t"SELECT c_mood FROM all_types")
    query[Narrow | None](t"SELECT c_mood FROM all_types")  # error: [type-mismatch]
    query[list[Narrow] | None](t"SELECT c_mood_array FROM all_types")  # error: [type-mismatch]
    query[Mood](t"SELECT name FROM users")  # error: [type-mismatch]
    query[Mood | None](t"SELECT c_mood_array FROM all_types")  # error: [type-mismatch]
    query[list[Mood] | None](t"SELECT c_mood FROM all_types")  # error: [type-mismatch]
