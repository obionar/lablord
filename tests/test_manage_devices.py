"""Catalogue maintenance uses disposable shops, never an operator's records."""
import re
import sqlite3
from contextlib import closing

from helpers import Store, WebCase
from lablord import backup, core, db, devices, history, management


class Maintenance(Store):
    def setUp(self):
        super().setUp()
        self.cid = core.add_customer(self.con, "Demo")
        self.one = self.ticket("Stage", "North", "One", "001")
        self.two = self.ticket("Stage", "North", "Two", "002")
        self.mid = self.model(self.one)
        self.other = self.model(self.two)

    def ticket(self, kind, brand, model, serial):
        return core.create_ticket(self.con, self.cid, device_type=kind, brand=brand, model=model,
                                  serial=serial, reported_issue="No sound", diagnosis_report="Private")

    def model(self, tid):
        return self.con.execute("SELECT model_id FROM ticket_devices WHERE ticket_id=?", (tid,)).fetchone()[0]

    def change(self, operation, ids, value=""):
        args = (self.con, operation, ids, value)
        plan = management.preview(*args)
        management.apply(*args, expected=plan["revision"])
        return plan

    def test_move_preview_preserves_other_fields_and_groups_history(self):
        third = self.ticket("stage", "NORTH", " One ", "003")
        core.update_prices(self.con, self.two, 1000, 2570)
        core.set_status(self.con, self.two, "closed")
        core.set_toggle(self.con, self.two, "paid", 1)
        before = [dict(core.get_ticket(self.con, i)) for i in (self.one, self.two, third)]
        prior = self.con.total_changes
        args = (self.con, "move", [self.mid, self.other], "  Audio   gear ")
        plan = management.preview(*args)
        self.assertEqual(self.con.total_changes, prior)
        self.assertEqual(plan["count"], 3)
        management.apply(*args, expected=plan["revision"])
        actions = set()
        for row in before:
            tid = row["id"]
            new = dict(core.get_ticket(self.con, tid))
            row.update(device_type="Audio gear", updated_at=new["updated_at"])
            self.assertEqual(row, new)
            self.assertEqual(self.model(tid), self.other if tid == self.two else self.mid)
            event = history.page(self.con, "tickets", tid)["entries"][0]
            self.assertEqual(list(event["changes"]), ["device_type"])
            actions.add(event["action_id"])
        ledger = history.page(self.con, "devices", 0)["entries"]
        self.assertEqual(len(ledger), 2)
        self.assertEqual({e["action_id"] for e in ledger}, actions)
        self.assertEqual(len(actions), 1)
        backup._validate(self.con)

    def test_move_rejects_destination_created_by_other_intake_after_preview(self):
        other = self.enterContext(closing(db.connect(self.root, create=False)))
        args = (self.con, "move", [self.mid], "Studio")
        plan = management.preview(*args)
        core.create_ticket(other, self.cid, device_type="Studio", brand="North", model="Different")
        before = list(self.con.iterdump())
        with self.assertRaisesRegex(core.RuleError, "Preview the changes again"):
            management.apply(*args, expected=plan["revision"])
        self.assertEqual(list(self.con.iterdump()), before)

    def test_shared_renames_expand_the_scope_and_keep_model_identity(self):
        third = self.ticket("Studio", "North", "One", "003")
        parents = self.con.execute("SELECT id, type_id, brand_id FROM device_models ORDER BY id").fetchall()
        self.assertEqual(self.change("category", [self.mid], "Instruments")["count"], 2)
        self.assertEqual(self.change("brand", [self.mid], "NORTH")["count"], 3)
        self.assertEqual(self.change("model", [self.mid], "One XL")["count"], 1)
        self.assertEqual(devices.paths(self.con), [["Instruments", "NORTH", "One XL"],
                                                 ["Instruments", "NORTH", "Two"], ["Studio", "NORTH", "One"]])
        self.assertEqual(core.get_ticket(self.con, third)["brand"], "NORTH")
        self.assertEqual(self.model(self.one), self.mid)
        self.assertEqual(core.get_ticket(self.con, self.two)["model"], "Two")
        self.change("brand", [self.mid], "Polar")
        self.change("category", [self.mid], "INSTRUMENTS")
        self.assertEqual(core.get_ticket(self.con, self.two)["device_type"], "INSTRUMENTS")
        self.assertEqual(self.con.execute("SELECT id, type_id, brand_id FROM device_models ORDER BY id").fetchall(),
                         parents)
        backup._validate(self.con)

    def test_shared_rename_rejects_noncolliding_label_created_by_other_intake(self):
        other = self.enterContext(closing(db.connect(self.root, create=False)))
        for action, name, kind, brand in [("category", "Studio", "Studio", "South"),
                                          ("brand", "Polar", "Pedals", "Polar")]:
            args = (self.con, action, [self.mid], name)
            plan = management.preview(*args)
            core.create_ticket(other, self.cid, device_type=kind, brand=brand, model="Different")
            before = list(self.con.iterdump())
            with self.subTest(action=action, step="preview"), self.assertRaises(core.RuleError):
                management.preview(self.con, action, [self.mid], name.upper())
            with self.subTest(action=action, step="apply"):
                with self.assertRaises(core.RuleError):
                    management.apply(*args, expected=plan["revision"])
                self.assertEqual(list(self.con.iterdump()), before)

    def test_review_is_bound_to_the_actual_parent_even_if_text_is_unchanged(self):
        args = (self.con, "brand", [self.mid], "NORTH")
        review = management.preview(*args)
        with db.transaction(self.con):
            self.con.execute("PRAGMA defer_foreign_keys=ON")
            self.con.execute("UPDATE device_brands SET id=77 WHERE name='North'")
            self.con.execute("UPDATE device_models SET brand_id=77")
        before = list(self.con.iterdump())
        with self.assertRaises(core.RuleError):
            management.apply(*args, expected=review["revision"])
        self.assertEqual(list(self.con.iterdump()), before)

    def test_renames_reject_implicit_merges_and_invalid_scope(self):
        self.ticket("Studio", "North", "One", "003")
        blank = self.model(self.ticket("Stage", "", "Old", "004"))
        for action, ids, value in [("category", [self.mid], "Studio"), ("brand", [blank], "New"),
                                   ("model", [self.mid], "two"), ("model", [self.mid], "  "),
                                   ("model", [self.mid], "N" * 201), ("unknown", [self.mid], "value"),
                                   ("brand", [self.mid, self.other], "New"), ("move", [], "New"),
                                   ("move", [self.other] * 2, "New"), ("move", [self.mid], "Stage")]:
            with self.subTest(action=action, ids=ids, value=value), self.assertRaises(core.RuleError):
                management.preview(self.con, action, ids, value)

    def test_merge_keeps_destination_and_every_repair_and_can_restore_labels(self):
        cid = core.add_customer(self.con, "Second")
        dest = self.model(core.create_ticket(self.con, cid, device_type="Studio", brand="", model="A", serial="222"))
        plan = self.change("merge", [self.mid, self.other], str(dest))
        self.assertEqual(plan["count"], 2)
        self.assertEqual(plan["target"]["tickets"], 1)
        self.assertEqual(devices.paths(self.con), [["Studio", "", "A"]])
        self.assertEqual(devices.get_model(self.con, dest)["tickets"], 3)
        ledger = history.page(self.con, "devices", 0)["entries"]
        self.assertEqual(len(ledger), 2)
        for entry in ledger:
            self.assertIn(f"into #{dest}", entry["event"])
            self.assertIn("Stage / North /", entry["event"])
            self.assertEqual(entry["changes"], {"archived": [0, 1]})
        for tid, serial in [(self.one, "001"), (self.two, "002")]:
            row = core.get_ticket(self.con, tid)
            self.assertEqual((row["customer_id"], row["serial"], row["model"]), (self.cid, serial, "A"))
            self.assertFalse(row["brand"])
            self.assertEqual(self.model(tid), dest)
            edit = history.page(self.con, "tickets", tid)["entries"][0]
            self.assertEqual(edit["action_id"], ledger[0]["action_id"])
            self.assertEqual(edit["changes"], {"device_type": ["Stage", "Studio"], "brand": ["North", ""],
                                              "model": ["One" if tid == self.one else "Two", "A"]})
        self.assertEqual(self.change("restore", [self.mid])["count"], 0)
        self.assertEqual(devices.get_model(self.con, self.mid)["tickets"], 0)
        self.assertEqual(self.model(self.one), dest)
        self.change("archive", [self.mid])
        self.assertIsNone(devices.get_model(self.con, self.mid))
        with self.assertRaises(core.RuleError):
            self.ticket("Stage", "North", "One", "NEW")
        self.assertEqual(len(history.page(self.con, "devices", 0)["entries"]), 4)
        backup._validate(self.con)

    def test_merge_refuses_an_unused_destination_with_a_damaged_key(self):
        with db.transaction(self.con):
            dest = devices.resolve(self.con, "", "", "Spare")
        args = (self.con, "merge", [self.mid], str(dest))
        review = management.preview(*args)
        with db.transaction(self.con):
            self.con.execute("UPDATE device_models SET model_key='wrong' WHERE id=?", (dest,))
        before = list(self.con.iterdump())
        with self.assertRaises(core.RuleError):
            management.apply(*args, expected=review["revision"])
        self.assertEqual(list(self.con.iterdump()), before)
        with self.assertRaises(core.RuleError):
            management.preview(*args)

    def test_merge_refuses_an_unused_destination_with_a_damaged_parent(self):
        with db.transaction(self.con):
            dest = devices.resolve(self.con, "", "Spare", "")
            self.con.execute("UPDATE device_brands SET name_key='wrong' WHERE name='Spare'")
        with self.assertRaises(core.RuleError):
            management.preview(self.con, "merge", [self.mid], str(dest))

    def test_merge_refuses_a_completely_blank_destination(self):
        with db.transaction(self.con):
            dest = self.con.execute("INSERT INTO device_models(model, model_key) VALUES ('', '')").lastrowid
        with self.assertRaises(core.RuleError):
            management.preview(self.con, "merge", [self.mid], str(dest))

    def test_merge_rolls_back_every_change_if_a_repair_misses_the_reviewed_target(self):
        with db.transaction(self.con):
            dest = devices.resolve(self.con, "", "Spare", "")
        self.con.execute(f"""CREATE TEMP TRIGGER misroute AFTER UPDATE ON ticket_devices
                             WHEN NEW.ticket_id={self.two} AND NEW.model_id={dest}
                             BEGIN UPDATE ticket_devices SET model_id={self.mid} WHERE ticket_id=NEW.ticket_id; END""")
        before = list(self.con.iterdump())
        with self.assertRaises(core.RuleError):
            self.change("merge", [self.mid, self.other], str(dest))
        self.assertEqual(list(self.con.iterdump()), before)

    def test_unused_archives_follow_global_names_and_block_hidden_collisions(self):
        with db.transaction(self.con):
            spare = devices.resolve(self.con, "Stage", "North", "Spare")
        self.change("archive", [spare])
        self.assertEqual(len(self.change("category", [self.mid], "Studio")["changes"]), 3)
        self.assertEqual(devices.get_model(self.con, spare, include_archived=True)["device_type"], "Studio")
        for action, ids, value in [("archive", [self.mid], ""), ("restore", [self.mid], ""),
                                   ("merge", [self.mid], str(spare)), ("merge", [self.mid], str(self.mid)),
                                   ("merge", [self.mid], "9" * 5000), ("model", [self.mid], "Spare"),
                                   ("move", [spare], "Desks"), ("archive", [spare], "")]:
            with self.subTest(action=action, ids=ids), self.assertRaises(core.RuleError):
                management.preview(self.con, action, ids, value)
        self.change("restore", [spare])
        self.assertIn(["Studio", "North", "Spare"], devices.paths(self.con))

    def test_mid_batch_error_rolls_back_catalogue_history_and_tickets(self):
        self.con.execute("""CREATE TEMP TRIGGER fail_second BEFORE UPDATE ON tickets WHEN OLD.serial='002'
                            BEGIN SELECT RAISE(ABORT, 'cut'); END""")
        before = list(self.con.iterdump())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "cut"):
            self.change("move", [self.mid, self.other], "Desks")
        self.assertEqual(list(self.con.iterdump()), before)

    def test_changes_to_links_target_or_ticket_invalidate_confirmation(self):
        for action, value, edit in [
            ("brand", "New", lambda: self.ticket("Stage", "North", "New", "4")),
            ("move", "New", lambda: core.edit_ticket(self.con, self.one, reported_issue="Updated")),
            ("merge", str(self.other), lambda: core.edit_ticket(self.con, self.two, serial="Changed")),
        ]:
            args = (self.con, action, [self.mid], value)
            plan = management.preview(*args)
            edit()
            with self.assertRaisesRegex(core.RuleError, "changed"):
                management.apply(*args, expected=plan["revision"])
        self.assertFalse(history.page(self.con, "devices", 0)["entries"])


class ManageWeb(WebCase):
    url = "/devices/manage"

    def setUp(self):
        super().setUp()
        core.create_ticket(self.con, 1, device_type="Games", brand="Red", model="A", serial="DevicePrivate")
        self.mid = devices.catalogue(self.con, "games red")[0]["id"]
        self.data = {f"pick_{self.mid}": "1", "action": "move", "name": "Arcade"}

    def review(self, data):
        status, _, text = self.post(self.url + "/preview", data)
        self.assertEqual(status, 200)
        self.assertIn("Confirm changes", text)
        self.assertNotIn("DevicePrivate", text)
        self.assertIn('href="/tickets/7"', text)
        self.assertIn("Arcade", text)
        return {key: value for key, value in re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', text)}

    def test_review_and_confirmation_are_separate_and_replay_safe(self):
        self.assertIn('href="/devices/manage"', self.get("/devices/")[2])
        self.assertEqual(self.get(self.url)[0], 200)
        self.assertEqual(self.get(self.url + "/apply")[0], 405)
        confirm = self.review(self.data)
        self.assertEqual(core.get_ticket(self.con, 7)["device_type"], "Games")
        for altered in (self.data, dict(confirm, name="Other"), dict(confirm, proof=""),
                        dict(confirm, action="brand"), dict(confirm, _store="old")):
            self.assertEqual(self.post(self.url + "/apply", altered)[0], 409)
        self.assertEqual(self.post(self.url + "/apply", confirm)[0], 303)
        self.assertEqual(self.post(self.url + "/apply", confirm)[0], 409)
        self.assertEqual(core.get_ticket(self.con, 7)["device_type"], "Arcade")
        log = self.get("/history/devices/0")[2]
        for label in ("Move to category", "Games", "Arcade", "web"):
            self.assertIn(label, log)
        self.assertNotIn("DevicePrivate", log)

    def test_stale_review_fails_even_after_an_unrelated_field_changes(self):
        confirm = self.review(self.data)
        core.edit_ticket(self.con, 7, serial="Changed")
        status, _, failed = self.post(self.url + "/apply", confirm)
        self.assertEqual(status, 409)
        self.assertNotIn("Confirm changes", failed)
        self.assertEqual(core.get_ticket(self.con, 7)["device_type"], "Games")
        self.assertEqual(core.get_ticket(self.con, 7)["serial"], "Changed")

    def test_catalogue_history_identifies_unused_labels_and_escapes_text(self):
        with db.transaction(self.con):
            mid = devices.resolve(self.con, "Effects", "Maker", "<b>Tone</b>")
        data = {f"pick_{mid}": "1", "action": "archive"}
        status, _, text = self.post(self.url + "/preview", data)
        self.assertEqual(status, 200)
        self.assertIn("&lt;b&gt;Tone", text)
        self.assertNotIn("<b>Tone", text)
        confirm = dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', text))
        self.assertEqual(self.post(self.url + "/apply", confirm)[0], 303)
        log = self.get("/history/devices/0")[2]
        self.assertIn("&lt;b&gt;Tone", log)
        self.assertIn("Effects", log)
        self.assertIn("Maker", log)
        self.assertNotIn("<b>Tone", log)

    def test_review_needs_authentication_csrf_and_same_service_instance(self):
        confirm = self.review(self.data)
        self.assertEqual(self.post(self.url + "/apply", confirm, headers={"X-CSRF-Token": "wrong"})[0], 403)
        self.assertEqual(self.post(self.url + "/apply", confirm, headers={"Origin": "https://example.org"})[0], 403)
        other = self.new_client(self.root)
        confirm.pop("_csrf")
        self.assertEqual(other.post(self.url + "/apply", confirm)[0], 409)
        self.assertEqual(core.get_ticket(self.con, 7)["device_type"], "Games")
        self.client.cookie = ""
        self.assertEqual(self.get(self.url)[0], 303)
        self.assertEqual(self.get("/history/devices/0")[0], 303)
