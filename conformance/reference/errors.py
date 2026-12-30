"""The one kind of error a request can cause."""


class Refused(Exception):
    """A request Hemolith won't carry out. `at` is where in the text, counted from 0."""

    def __init__(self, code, message, at=None, blockers=None):
        super().__init__(message)
        self.code, self.message, self.at, self.blockers = code, message, at, blockers


def place(text, at):
    """Turns a position into a line and a column, both counted from 1."""
    before = text[:at]
    return before.count("\n") + 1, at - (before.rfind("\n") + 1) + 1
