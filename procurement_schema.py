"""The two procurement tables and their write rules for an opt-in v2 database.

A managed writer uses foreign_keys=ON, ordinary INSERT, and a transaction
covering stock and its movement. The future API strips input before binding it.
"""

MAX_PURCHASE_TOTAL_YEN = 9_999_999

# Same whitespace as Python str.strip(), without a connection-local SQL function.
_EDGE_WHITESPACE = (9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760,
                    8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201,
                    8202, 8232, 8233, 8239, 8287, 12288)
_LINE_BREAKS = (10, 11, 12, 13, 28, 29, 30, 133, 8232, 8233)


def _text_check(column, maximum):
    whitespace = "char(" + ", ".join(map(str, _EDGE_WHITESPACE)) + ")"
    return (f"typeof({column}) = 'text' AND instr({column}, char(0)) = 0 "
            f"AND length({column}) BETWEEN 1 AND {maximum} "
            f"AND {column} = trim({column}, {whitespace})")


def definitions():
    one_line = " AND ".join(f"instr(reason, char({code})) = 0" for code in _LINE_BREAKS)
    yield "suppliers", f"""
        CREATE TABLE suppliers (
            id INTEGER PRIMARY KEY AUTOINCREMENT CHECK(id > 0),
            name TEXT NOT NULL UNIQUE CHECK({_text_check('name', 100)}),
            is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1))
        )
    """
    yield "receipt_procurement_revisions", f"""
        CREATE TABLE receipt_procurement_revisions (
            receipt_movement_id INTEGER NOT NULL REFERENCES stock_movements(id),
            revision_no INTEGER NOT NULL CHECK(typeof(revision_no) = 'integer' AND revision_no >= 0),
            supplier_id INTEGER REFERENCES suppliers(id),
            supplier_name_snapshot TEXT CHECK(
                supplier_name_snapshot IS NULL OR ({_text_check('supplier_name_snapshot', 100)})),
            purchase_total_yen INTEGER CHECK(purchase_total_yen IS NULL OR
                (typeof(purchase_total_yen) = 'integer' AND purchase_total_yen BETWEEN 0 AND {MAX_PURCHASE_TOTAL_YEN})),
            reason TEXT CHECK(reason IS NULL OR ({_text_check('reason', 200)} AND {one_line})),
            business_date TEXT NOT NULL CHECK(typeof(business_date) = 'text' AND length(business_date) > 0),
            recorded_at TEXT NOT NULL CHECK(typeof(recorded_at) = 'text' AND length(recorded_at) > 0),
            PRIMARY KEY(receipt_movement_id, revision_no),
            CHECK(receipt_movement_id > 0),
            CHECK((supplier_id IS NULL) = (supplier_name_snapshot IS NULL))
        ) WITHOUT ROWID
    """
    yield "suppliers_no_delete", """
        CREATE TRIGGER suppliers_no_delete BEFORE DELETE ON suppliers
        BEGIN SELECT RAISE(ABORT, 'suppliers must be deactivated'); END
    """
    for action in ("update", "delete"):
        yield f"receipt_procurement_no_{action}", f"""
            CREATE TRIGGER receipt_procurement_no_{action}
            BEFORE {action.upper()} ON receipt_procurement_revisions
            BEGIN SELECT RAISE(ABORT, 'procurement history is append-only'); END
        """
    yield "receipt_procurement_guard_insert", """
        CREATE TRIGGER receipt_procurement_guard_insert
        BEFORE INSERT ON receipt_procurement_revisions
        BEGIN
            SELECT RAISE(ABORT, 'procurement target must be a receipt')
            WHERE NOT EXISTS(SELECT 1 FROM stock_movements
                             WHERE id = NEW.receipt_movement_id AND kind = 'receipt');
            SELECT RAISE(ABORT, 'cancelled receipt cannot be revised')
            WHERE EXISTS(SELECT 1 FROM stock_movements WHERE reversal_of_id = NEW.receipt_movement_id);
            SELECT RAISE(ABORT, 'procurement versions must be consecutive')
            WHERE NEW.revision_no IS NOT (
                SELECT COALESCE(MAX(revision_no), -1) + 1 FROM receipt_procurement_revisions
                WHERE receipt_movement_id = NEW.receipt_movement_id);
            SELECT RAISE(ABORT, 'initial procurement must match its receipt')
            WHERE NEW.revision_no = 0 AND NOT EXISTS(
                SELECT 1 FROM stock_movements
                WHERE id = NEW.receipt_movement_id
                  AND supplier IS NEW.supplier_name_snapshot
                  AND purchase_total_yen IS NEW.purchase_total_yen
                  AND business_date IS NEW.business_date
                  AND recorded_at IS NEW.recorded_at AND NEW.reason IS NULL);
            SELECT RAISE(ABORT, 'new supplier must be active with its current name')
            WHERE NEW.supplier_id IS NOT NULL AND NEW.supplier_id IS NOT (
                SELECT supplier_id FROM receipt_procurement_revisions
                WHERE receipt_movement_id = NEW.receipt_movement_id AND revision_no = NEW.revision_no - 1)
                AND NOT EXISTS(SELECT 1 FROM suppliers
                    WHERE id = NEW.supplier_id AND is_active = 1 AND name = NEW.supplier_name_snapshot);

            -- Compare with the previous version. Clearing and re-entry count as
            -- corrections once the changed field has held a value.
            SELECT CASE
                WHEN p.supplier_id IS NEW.supplier_id
                     AND p.supplier_name_snapshot IS NOT NEW.supplier_name_snapshot
                THEN RAISE(ABORT, 'unchanged supplier snapshot must be preserved')
                WHEN p.supplier_id IS NEW.supplier_id AND p.purchase_total_yen IS NEW.purchase_total_yen
                THEN RAISE(ABORT, 'unchanged procurement cannot be appended')
                WHEN NEW.reason IS NULL AND EXISTS(
                    SELECT 1 FROM receipt_procurement_revisions h
                    WHERE h.receipt_movement_id = NEW.receipt_movement_id AND (
                        (p.supplier_id IS NOT NEW.supplier_id AND h.supplier_id IS NOT NULL)
                        OR (p.purchase_total_yen IS NOT NEW.purchase_total_yen AND h.purchase_total_yen IS NOT NULL)))
                THEN RAISE(ABORT, 'procurement correction requires a reason')
            END
            FROM receipt_procurement_revisions p
            WHERE p.receipt_movement_id = NEW.receipt_movement_id AND p.revision_no = NEW.revision_no - 1;
        END
    """
    yield "stock_movements_procurement_initial", """
        CREATE TRIGGER stock_movements_procurement_initial
        AFTER INSERT ON stock_movements WHEN NEW.kind = 'receipt'
        BEGIN
            INSERT INTO receipt_procurement_revisions
                (receipt_movement_id, revision_no, supplier_id, supplier_name_snapshot,
                 purchase_total_yen, reason, business_date, recorded_at)
            VALUES (NEW.id, 0, (SELECT id FROM suppliers WHERE name = NEW.supplier AND is_active = 1),
                    NEW.supplier, NEW.purchase_total_yen, NULL, NEW.business_date, NEW.recorded_at);
            SELECT RAISE(ABORT, 'initial procurement was not saved') WHERE changes() != 1;
        END
    """
