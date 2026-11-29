from typing import TypedDict


class State(TypedDict):
    messages: list[dict]
    iterations: int
    done: bool
    answer: str
