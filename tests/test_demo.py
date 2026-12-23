"""Exercise the actual demo policy without the multi-version fixture harness."""
from contextlib import closing, redirect_stderr
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app
import backup
import demo_paths
import demo_seed
from inventory import InventoryStore, HistoryReader
from receipts import ReceiptStore
from suppliers import SupplierStore
import schema


class DemoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="demo-")
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        env = patch.dict(os.environ, LOCALAPPDATA=str(self.folder))
        env.start()
        self.addCleanup(env.stop)
        self.path = demo_paths.database()

    def test_denies_all_path_arguments_before_io(self):
        opts = ("--db-kind", "--db-path", "--backup-dir", "--secondary-backup-dir", "--other")
        with redirect_stderr(io.StringIO()), patch("sqlite3.connect") as connect:
            for opt in opts:
                self.assertEqual(app.main([opt, "production"]), 2)
            self.assertEqual(app.main([str(self.folder / "other.sqlite3")]), 2)
            connect.assert_not_called()
        self.assertFalse(demo_paths.root().exists())

    def test_wrong_or_missing_profile_does_not_fall_back(self):
        with patch("sqlite3.connect") as connect:
            for value in ("", "relative", r"\\server\share", str(self.folder / "..")):
                with patch.dict(os.environ, LOCALAPPDATA=value), self.assertRaises(ValueError):
                    demo_seed.prepare_database()
            connect.assert_not_called()

    def test_external_database_denied_for_every_reader(self):
        other = self.folder / "other.sqlite3"
        other.write_bytes(b"unrelated test file")
        with patch("sqlite3.connect") as connect:
            for opener in (InventoryStore, HistoryReader, ReceiptStore, SupplierStore, backup.validate_database):
                with self.subTest(opener=opener), self.assertRaises(ValueError):
                    opener(other)
            connect.assert_not_called()
        self.assertEqual(other.read_bytes(), b"unrelated test file")

    def test_unmarked_v4_is_denied_before_connect(self):
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            for _, statement in schema.schema_definitions(4):
                db.execute(statement)
            db.execute("PRAGMA user_version = 4")
        before = self.path.read_bytes()
        with patch("sqlite3.connect") as connect, self.assertRaises(ValueError):
            demo_seed.prepare_database()
        connect.assert_not_called()
        self.assertEqual(before, self.path.read_bytes())

    def test_broken_existing_file_not_replaced(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            demo_seed.prepare_database()
        self.assertEqual(self.path.read_bytes(), b"invalid")

    def test_sidecars_prevent_first_creation(self):
        self.path.parent.mkdir(parents=True)
        for ext in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.path) + ext)
            sidecar.write_bytes(b"reserved")
            with self.assertRaises(ValueError):
                demo_seed.prepare_database()
            self.assertFalse(self.path.exists())
            self.assertEqual(sidecar.read_bytes(), b"reserved")
            sidecar.unlink()

    def test_hardlink_denied_before_connection(self):
        self.path.parent.mkdir(parents=True)
        foreign = self.folder / "protected.sqlite3"
        foreign.write_bytes(b"untouched")
        os.link(foreign, self.path)
        with patch("sqlite3.connect") as connect, self.assertRaises(ValueError):
            demo_seed.prepare_database()
        connect.assert_not_called()
        self.assertEqual(foreign.read_bytes(), b"untouched")

    def test_csv_protects_other_files(self):
        demo_paths.check_csv(self.folder / "example.csv")
        other = self.folder / "other.sqlite3"
        other.write_bytes(b"not csv")
        link = self.folder / "link.csv"
        os.link(other, link)
        for p in (other, link, self.folder / "demo.sqlite3-wal", self.folder / "other.db"):
            with self.assertRaises(OSError):
                demo_paths.check_csv(p)

    def test_failed_seed_is_never_published(self):
        with patch("demo_seed.seed", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            demo_seed.prepare_database()
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_seed_history_and_sales(self):
        self.assertEqual(demo_seed.prepare_database(), self.path)
        with closing(InventoryStore(self.path)) as store:
            db = store._connection
            self.assertEqual(schema.validate_schema(db), 4)
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], demo_paths.APP_ID)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(len(store.list_products()), 29)
            products = store.list_products(include_inactive=True)
            self.assertEqual(len(products), 30)
            self.assertTrue(all(p.name.startswith("架空・") for p in products))
            self.assertTrue(any(p.needs_reorder for p in products))
            self.assertTrue(any(p.stock == 0 for p in products))
            self.assertEqual(db.execute("SELECT count(*) FROM suppliers WHERE name LIKE '架空仕入先・%'").fetchone()[0], 5)
            self.assertEqual(db.execute("SELECT count(*) FROM stock_movements").fetchone()[0], 90)
            self.assertEqual(db.execute("SELECT count(*) FROM stock_movements WHERE reversal_of_id IS NOT NULL").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM receipt_procurement_revisions").fetchone()[0], 28)
            self.assertEqual(db.execute("SELECT count(*) FROM shipment_revisions").fetchone()[0], 31)
            self.assertEqual(store.sales_summary(), dict(month=schema.current_timestamps()[0][:7],
                             total_yen=44380, pending_count=3, pending_quantity=6))
        backup.validate_database(self.path)

    def test_restart_keeps_changes_and_never_reseeds(self):
        with closing(InventoryStore(demo_seed.prepare_database())) as store:
            store.add_product("QZ9999", "架空・再起動", 6, 1)
            store.receive("QZ9999", 1, 2)
            store.ship("QZ9999", 3, shipment_kind="SALE", sale_unit_price_yen=100)
        with patch("demo_seed.seed", side_effect=AssertionError), closing(InventoryStore(demo_seed.prepare_database())) as store:
            self.assertEqual(store.get_product("QZ9999").stock, 5)
            self.assertEqual(store.sales_summary()["total_yen"], 44680)
        backup.validate_database(self.path)

    def test_real_gui_and_backup_cycle(self):
        errors = []
        def exercise(gui):
            gui.report_callback_exception = lambda *args: errors.append(args)
            gui.update()
            self.assertEqual(gui.db_kind, "デモ")
            self.assertTrue(gui._lifecycle_enabled and gui._sales_enabled and gui._procurement_enabled)
            self.assertEqual(len(gui.tree.get_children()), 29)
            gui.search_var.set("DM0001")
            gui.update()
            self.assertEqual(len(gui.tree.get_children()), 1)
            gui.refresh_products(preferred_code="DM0001")
            gui.update()
            gui.shipment_kind_var.set("販売")
            gui.shipment_price_var.set("150")
            gui.ship_quantity_var.set("1")
            gui.ship_button.invoke()
            self.assertEqual(gui.store.sales_summary()["total_yen"], 44530)
            gui.manual_backup()
            gui.request_close()
        with patch.object(app.InventoryApp, "mainloop", exercise), patch("app.messagebox.showinfo"), \
                patch("app.messagebox.showwarning") as warning, patch("app.messagebox.showerror") as error, \
                patch.object(app.InventoryApp, "_ask_shutdown_retry", return_value=False) as retry:
            self.assertEqual(app.main([]), 0)
            warning.assert_not_called()
            error.assert_not_called()
            retry.assert_not_called()
        self.assertEqual(errors, [])
        base = demo_paths.root()
        files = list((base / "backups").rglob("*.sqlite3"))
        self.assertTrue(any("-manual-" in f.name for f in files))
        self.assertTrue(any("-auto-" in f.name for f in files))
        for f in files:
            backup.validate_database(f)
        self.assertTrue(list((base / "backup-status").rglob("backup-state.json")))
        self.assertEqual(list(self.folder.iterdir()), [base])

    def test_demo_junction_refused_before_write(self):
        import _winapi
        outside = self.folder / "other"
        outside.mkdir()
        link = demo_paths.root()
        _winapi.CreateJunction(str(outside), str(link))
        try:
            with self.assertRaises(ValueError), patch("sqlite3.connect", side_effect=AssertionError):
                demo_seed.prepare_database()
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            os.rmdir(link)

    def test_restore_verifies_source_and_refuses_overwrite(self):
        from restore_demo import restore
        path = demo_seed.prepare_database()
        root = demo_paths.root()
        manager = backup.BackupManager(path, root / "backups", state_root=root / "backup-status")
        result = manager.run(manual=True)
        self.assertTrue(result.success, result.message)
        before = backup.validate_database(path)
        with self.assertRaises(ValueError):
            restore(result.path.name)
        path.rename(self.folder / "previous.sqlite3")
        for name in (str(result.path), "../" + result.path.name, "unknown.sqlite3"):
            with self.assertRaises(ValueError):
                restore(name)
        self.assertFalse(path.exists())
        restore(result.path.name)
        self.assertEqual(before, backup.validate_database(path))

    def test_catalog_and_receipt_suppliers(self):
        with closing(InventoryStore(demo_seed.prepare_database())) as store:
            db = store._connection
            rows = db.execute("""
                SELECT m.product_code, r.supplier_name_snapshot
                FROM stock_movements m JOIN receipt_procurement_revisions r
                    ON m.id = r.receipt_movement_id
                WHERE m.kind = 'receipt' AND r.revision_no = 0
                ORDER BY m.product_code
            """).fetchall()
            expected = (["青葉文具卸"] * 5 + ["日和生活雑貨"] * 5 + ["花雲台所用品"] * 5
                        + ["星庭オフィス用品"] * 5 + ["風音店舗資材"] * 7)
            self.assertEqual([(code, name) for code, name in rows],
                             [(f"DM{i:04}", "架空仕入先・" + name)
                              for i, name in enumerate(expected, 1)])
            self.assertEqual(store.get_product("DM0001").stock, 12)
            self.assertEqual(store.get_product("DM0001").name, "架空・方眼ノート A5")
            self.assertEqual(store.get_product("DM0010").case_size, 1)

    def test_separate_demo_and_backup_identity(self):
        self.assertEqual(demo_paths.APP_NAME, "InventorySalesManager")
        self.assertEqual(demo_paths.APP_TITLE, "在庫・入出荷・売上管理システム")
        previous = self.folder / "PreviousDemo"
        files = [previous / "data" / "demo.sqlite3", previous / "backups" / "saved.sqlite3",
                 previous / "backup-status" / "backup-state.json"]
        for file in files:
            file.parent.mkdir(parents=True)
            file.write_bytes(b"previous data")
        root = self.folder / "InventorySalesManagerDemo"
        path = demo_seed.prepare_database()
        self.assertEqual(path, root / "data" / "demo.sqlite3")
        manager = backup.BackupManager(path, root / "backups", state_root=root / "backup-status")
        result = manager.run(manual=True)
        self.assertTrue(result.success, result.message)
        self.assertTrue(result.path.name.startswith("inventory-"))
        self.assertTrue(result.path.is_relative_to(root / "backups"))
        with self.assertRaises(ValueError):
            demo_paths.check_db(files[0], "ro")
        for file in files:
            self.assertEqual(file.read_bytes(), b"previous data")

    def new_empty_database(self):
        # 単位・CSVの検証は、デモ商品や生成月に依存させない。
        self.path.parent.mkdir(parents=True)
        with tempfile.TemporaryDirectory(dir=self.path.parent, prefix=".seed-") as folder:
            staged = Path(folder) / self.path.name
            schema.create_v4_database(staged, demo=True)
            staged.rename(self.path)
        return self.path

    def test_units_restock_history_sales_and_cancellation(self):
        from inventory import SHIPMENT_KINDS
        self.assertEqual(SHIPMENT_KINDS["VENDING_RESTOCK"], "補充用出荷（非販売）")
        with closing(InventoryStore(self.new_empty_database())) as store:
            start = store.sales_summary()
            for size in (1, 10):
                code = f"UT{size}"
                store.add_product(code, "架空・封筒", size, 2, sale_unit_price_yen=180)
                store.receive(code, 2, 3)
                qty = 2 * size + 3
                self.assertEqual(store.get_product(code).stock, qty)
                for kind in ("VENDING_RESTOCK", "OTHER", "SALE"):
                    with self.subTest(size=size, kind=kind):
                        store.ship(code, 2, shipment_kind=kind, sale_unit_price_yen=180 if kind == "SALE" else None,
                                   other_reason="店頭展示" if kind == "OTHER" else None)
                        self.assertEqual(store.get_product(code).stock, qty - 2)
                        row = store.list_stock_history(product_code=code, kind="shipment",
                                                       shipment_kind=kind, limit=1).items[0]
                        self.assertEqual(row.shipment_kind, kind)
                        delta = 360 if kind == "SALE" else 0
                        self.assertEqual(store.sales_summary(), dict(start, total_yen=start["total_yen"] + delta))
                        store.cancel_shipment(row.id)
                        self.assertEqual(store.get_product(code).stock, qty)
                        self.assertEqual(store.sales_summary(), start)
        backup.validate_database(self.path)

    def test_csv_legacy_and_current_round_trip(self):
        import csv_import
        from inventory import CsvImportError
        file = self.folder / "retail.csv"
        header = "商品コード,商品名,ケース入数,発注点,初期在庫数"
        price = "販売単価（税込円/個）"
        for writer, options, columns in (
                (csv_import.write_csv_template, {}, header),
                (csv_import.write_csv_template, {"include_sale_price": True}, header + "," + price),
                (csv_import.write_sale_price_update_template, {}, f"商品コード,{price},処理")):
            buf = io.StringIO()
            writer(buf, **options)
            self.assertEqual(buf.getvalue().strip(), columns)
        with closing(InventoryStore(self.new_empty_database())) as store:
            file.write_text(header + "\nAA00,架空・小箱,1,2,8\n", encoding="utf-8")
            store.import_products(csv_import.read_product_csv(file, allow_sale_price=True))
            self.assertIsNone(store.get_product("AA00").sale_unit_price_yen)
            for code, column, encoding in (("AA01", price, "utf-8"),
                                           ("AA02", "販売単価（税込円/本）", "utf-8-sig")):
                file.write_text(f"{header},{column}\n{code},架空・紙袋,10,2,21,140\n", encoding=encoding)
                store.import_products(csv_import.read_product_csv(file, allow_sale_price=True))
                self.assertEqual(store.get_product(code).sale_unit_price_yen, 140)
                store.ship(code, 1, shipment_kind="SALE", sale_unit_price_yen=140)
                for value, operation, expected in (("210", "設定", 210), ("", "維持", 210), ("", "未設定化", None)):
                    file.write_text(f"商品コード,{column},処理\n{code},{value},{operation}\n", encoding=encoding)
                    plan = store.prepare_sale_price_update(csv_import.read_sale_price_update_csv(file))
                    store.update_sale_prices(plan)
                    self.assertEqual(store.get_product(code).sale_unit_price_yen, expected)
                    self.assertEqual(store.get_product(code).stock, 20)
            for invalid in ("商品コード,販売単価,処理", f"商品コード,処理,{price}"):
                file.write_text(invalid + "\nAA01,100,設定\n", encoding="utf-8")
                with self.assertRaises(CsvImportError):
                    csv_import.read_sale_price_update_csv(file)
            self.assertEqual(store.sales_summary()["total_yen"], 280)
        backup.validate_database(self.path)

    def test_startup_after_first_paint_once_with_shutdown_request(self):
        path = self.new_empty_database()
        store = InventoryStore(path)
        self.addCleanup(store.close)
        base = demo_paths.root()
        manager = backup.BackupManager(path, base / "backups", state_root=base / "backup-status")
        real_run = manager.run
        order = []
        gui = app.InventoryApp(store, backup_manager=manager, db_kind="demo")
        self.addCleanup(lambda: gui.destroy() if not order or order[-1] != "shutdown" else None)
        gui.tree.bind("<Expose>", lambda e: order.append("paint") if "paint" not in order else None, add="+")
        errors = []
        gui.report_callback_exception = lambda *info: errors.append(info)

        def run(*, manual, trigger):
            self.assertFalse(manual)
            self.assertTrue(gui._backup_active)
            self.assertTrue(gui._stock_operation_active)
            self.assertTrue(gui.backup_button.instate(["disabled"]))
            order.append(trigger)
            if trigger == "startup":
                gui.manual_backup()
                gui.request_close()
                gui.request_close()
            return real_run(manual=manual, trigger=trigger)

        with patch.object(manager, "run", side_effect=run), \
                patch.object(app.startup, "present", side_effect=lambda root: order.append("present")), \
                patch("app.messagebox.showwarning") as warning:
            self.assertEqual(order, [])
            gui.manual_backup()
            self.assertEqual(order, [])
            gui.update()
        self.assertEqual(errors, [])
        self.assertEqual(order, ["paint", "present", "startup", "shutdown"])
        warning.assert_not_called()
        self.assertEqual(len(list((base / "backups").rglob("*.sqlite3"))), 1)
        backup.validate_database(path)

    def test_withdrawn_window_waits_for_actual_drawing(self):
        path = self.new_empty_database()
        store = InventoryStore(path)
        self.addCleanup(store.close)
        base = demo_paths.root()
        manager = backup.BackupManager(path, base / "backups", state_root=base / "backup-status")
        gui = app.InventoryApp(store, backup_manager=manager, db_kind="demo")
        self.addCleanup(gui.destroy)
        with patch.object(manager, "run", wraps=manager.run) as run, patch.object(app.startup, "present") as present:
            gui.withdraw()
            gui.update()
            self.assertFalse(gui.winfo_ismapped())
            run.assert_not_called()
            present.assert_not_called()
            gui.deiconify()
            gui.update()
            self.assertTrue(gui.tree.winfo_viewable())
            self.assertFalse(gui.attributes("-topmost"))
            for size in ("940x560", "960x600"):
                gui.geometry(size)
                gui.update()
                gui.tree.event_generate("<Expose>")
                gui.update()
                self.assertEqual((gui.winfo_width(), gui.winfo_height()), tuple(map(int, size.split("x"))))
                self.assertTrue(gui.backup_button.instate(["!disabled"]))
            run.assert_called_once_with(manual=False, trigger="startup")
            present.assert_called_once_with(gui)

    def test_startup_console_reports_stages_in_order(self):
        path = self.new_empty_database()
        output = io.StringIO()
        def exercise(gui):
            gui.update()
            gui.request_close()
        with patch("app.prepare_database", return_value=path), patch("app.sys.stdout", output), \
                patch.object(app.InventoryApp, "mainloop", exercise), patch("app.startup.identify") as identify, \
                patch("app.startup.present") as present:
            self.assertEqual(app.main([]), 0)
        identify.assert_called_once_with()
        present.assert_called_once()
        log = output.getvalue()
        labels = ("デモDB準備開始", "デモDB準備完了", "画面初期化開始", "画面初期化完了",
                  "初回表示開始", "初回表示完了", "起動時バックアップ開始", "起動時バックアップ完了")
        positions = [log.index(label) for label in labels]
        self.assertEqual(positions, sorted(positions))
        self.assertTrue(all(log.count(label) == 1 for label in labels))
        self.assertNotIn(str(path), log)
        self.assertNotIn("架空・", log)

    def test_startup_errors_do_not_disclose_exception_content(self):
        token = str(self.path) + " 架空・非表示商品"
        for target, stage, error in (("app.prepare_database", "デモDB準備", PermissionError(token)),
                                     ("app.InventoryApp", "画面初期化", app.tk.TclError(token)),
                                     ("app.startup.present", "初回表示", OSError(token)),
                                     ("app.BackupManager.run", "起動時バックアップ", sqlite3.Error(token))):
            with self.subTest(stage=stage), patch(target, side_effect=error), \
                    patch("app.sys.stdout", new_callable=io.StringIO) as out, \
                    redirect_stderr(io.StringIO()) as err:
                if target != "app.prepare_database" and not self.path.exists():
                    self.new_empty_database()
                self.assertEqual(app.main([]), 1)
                log = out.getvalue() + err.getvalue()
                self.assertIn(stage + "に失敗", err.getvalue())
                self.assertIn(type(error).__name__, err.getvalue())
                self.assertNotIn(str(self.path), log)
                self.assertNotIn("非表示商品", log)

    def test_backup_warning_and_safe_diagnostic(self):
        from types import SimpleNamespace
        result = SimpleNamespace(success=False, stage="validation", message="検証失敗 " + str(self.path))
        with closing(InventoryStore(self.new_empty_database())) as store:
            base = demo_paths.root()
            manager = backup.BackupManager(self.path, base / "backups", state_root=base / "backup-status")
            gui = app.InventoryApp(store, backup_manager=manager, db_kind="demo")
            try:
                with patch.object(manager, "run", return_value=result) as run, \
                        patch("app.messagebox.showwarning") as warn, redirect_stderr(io.StringIO()) as err:
                    gui.update()
                    run.assert_called_once_with(manual=False, trigger="startup")
                    warn.assert_called_once()
                    self.assertIn("起動時バックアップの警告", warn.call_args.args)
                    self.assertIn("データ検証", err.getvalue())
                    self.assertNotIn(str(self.path), err.getvalue())
                    self.assertFalse(gui._backup_active)
                    self.assertFalse(gui._stock_operation_active)
            finally:
                gui.destroy()

    def test_windows_identity_and_single_foreground_request(self):
        self.assertEqual(app.startup.APP_USER_MODEL_ID, "InventorySalesManager.Demo")
        for foreground in (True, False):
            with self.subTest(foreground=foreground), patch("windows_startup.ctypes.windll") as win:
                api = win.user32
                api.GetAncestor.return_value = 1234
                api.GetForegroundWindow.return_value = 1234 if foreground else 999
                root = unittest.mock.Mock()
                root.winfo_id.return_value = 456
                app.startup.present(root)
                api.SetForegroundWindow.assert_called_once_with(1234)
                self.assertEqual(api.FlashWindowEx.call_count, int(not foreground))
