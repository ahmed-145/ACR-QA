"""Static analysis fixture. There is no server or executable entry point."""


def lookup(cursor, item_name):
    return cursor.execute(f"SELECT id FROM items WHERE name = '{item_name}'")


def constant_expression():
    return eval("1 + 1")
