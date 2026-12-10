"""Parameterized equivalent used as the clean control."""


def lookup(cursor, item_name):
    return cursor.execute("SELECT id FROM items WHERE name = ?", (item_name,))
