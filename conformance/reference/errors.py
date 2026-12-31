"""The one kind of error a request can cause."""


class Refused(Exception):
    """A request Hemolith won't carry out. `at` is where in the text, counted from 0. `misfits` says which saved rows
    don't fit a structure change. If a list of changes only turned out to be wrong when it ended, `since` is where it starts."""
    since = None

    def __init__(self, code, message, at=None, blockers=None, misfits=None):
        super().__init__(message)
        self.code, self.message, self.at, self.blockers, self.misfits = code, message, at, blockers, misfits


def place(text, at):
    """Turns a position into a line and a column, both counted from 1."""
    before = text[:at]
    return before.count("\n") + 1, at - (before.rfind("\n") + 1) + 1
