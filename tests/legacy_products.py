"""Seed products saved before the new-code policy, only in disposable test DBs.

These rows reproduce the previous version's zero-stock product and create
revision. They deliberately do not call or relax any current creation API.
Normal SQLite constraints and the store's transaction remain active.
"""


def seed_legacy_product(store, code, name, case_size, reorder_point):
    with store._history_write():
        store._connection.execute(
            "INSERT INTO products (code, name, case_size, reorder_point, stock) VALUES (?, ?, ?, ?, 0)",
            (code, name, case_size, reorder_point),
        )
        product = store.get_product(code)
        store._record_product_revision(product, "create")
    return product
