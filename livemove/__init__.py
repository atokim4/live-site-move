"""livemove: move a live PHP/MySQL site, its domain records and its mailboxes to another host."""


class MoveError(Exception):
    """Something the person running the move has to know about. The message says what and what to do."""
