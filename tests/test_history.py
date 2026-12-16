import sqlite3
from contextlib import closing

from helpers import Client, Scratch, Store, WebCase
from lablord import backup, core, db, inventory


class Upgrade(Scratch):
    def test_v6_backup_gets_a_tracking_boundary_not_invented_edits(self):
        with closing(sqlite3.connect(self.root / db.FILENAME)) as old:
            old.executescript(db.SCHEMA + db.MIGRATE_4_TO_5 + db.MIGRATE_5_TO_6)
            old.execute("INSERT INTO customers(name) VALUES ('Ada')")
            old.execute("INSERT INTO tickets(customer_id, serial) VALUES (1, '007')")
            old.commit()
            backup.create(old, self.root / 'before')
        target = self.root / 'trial'
        backup.restore(self.root / 'before', target)
        for _ in range(2):
            with closing(db.connect(target, create=False)) as con:
                self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)
                self.assertEqual(core.get_ticket(con, 1)['customer_id'], 1)
                self.assertEqual(core.get_ticket(con, 1)['serial'], '007')
                self.assertEqual(con.execute('SELECT count(*) FROM record_history').fetchone()[0], 1)
                self.assertEqual(con.execute('SELECT event FROM record_history').fetchone()[0], 'Tracking started')
        with closing(db.connect(target, create=False)) as con:
            backup.create(con, self.root / 'after')
        backup.restore(self.root / 'after', self.demo)
        with closing(db.connect(self.demo, create=False)) as con:
            self.assertEqual(con.execute('SELECT count(*) FROM record_history').fetchone()[0], 1)
            self.assertEqual(core.get_ticket(con, 1)['serial'], '007')

    def test_interrupted_upgrade_leaves_the_v6_store_intact(self):
        path = self.root / db.FILENAME
        with closing(sqlite3.connect(path)) as old:
            old.executescript(db.SCHEMA + db.MIGRATE_4_TO_5 + db.MIGRATE_5_TO_6)
            old.execute("INSERT INTO customers(name) VALUES ('Ada')")
            old.execute('CREATE INDEX history_record ON customers(id)')
            old.commit()
        with self.assertRaises(sqlite3.OperationalError):
            db.connect(self.root, create=False)
        with closing(sqlite3.connect(path)) as raw:
            self.assertEqual(raw.execute('PRAGMA user_version').fetchone()[0], 6)
            self.assertEqual(raw.execute('SELECT name FROM customers').fetchone()[0], 'Ada')
            self.assertIsNone(raw.execute("SELECT 1 FROM sqlite_master WHERE name='record_history'").fetchone())


class RecordHistory(Store):
    def events(self, kind, rid):
        from lablord import history
        return history.page(self.con, kind, rid)['entries']

    def test_one_save_retains_each_change_and_no_op_adds_nothing(self):
        cid = core.add_customer(self.con, 'Ada', phone='007')
        core.edit_customer(self.con, cid, name='Anna', phone='009')
        core.edit_customer(self.con, cid, name='Anna')
        self.assertEqual(self.con.execute("SELECT count(*) FROM record_history WHERE kind='customers'").fetchone()[0], 2)
        changed, created = self.events('customers', cid)
        self.assertEqual(changed['changes'], {'name': ['Ada', 'Anna'], 'phone': ['007', '009']})
        self.assertTrue(changed['occurred_at'].endswith('Z'))
        self.assertNotEqual(created['action_id'], changed['action_id'])
        self.assertEqual(created['changes']['name'], [None, 'Ada'])
        core.edit_customer(self.con, cid, phone=None)
        self.assertEqual(self.events('customers', cid)[0]['changes'], {'phone': ['009', None]})

    def test_ticket_and_customer_links_and_automatic_status_reset(self):
        cid = core.add_customer(self.con, 'Ada')
        tid = core.create_ticket(self.con, cid, model='Switch 2')
        self.assertEqual(self.events('customers', cid)[0]['related_id'], tid)
        core.set_status(self.con, tid, 'waiting')
        with db.transaction(self.con):
            core.set_status(self.con, tid, 'closed')
            for field in ('repaired', 'paid', 'picked_up'):
                core.set_toggle(self.con, tid, field, 1)
        core.set_toggle(self.con, tid, 'picked_up', 0)
        entries = self.events('tickets', tid)
        self.assertEqual(set(entries[0]['changes']), {'closed', 'picked_up', 'picked_up_at', 'repaired'})
        self.assertEqual(len({x['action_id'] for x in entries[1:5]}), 1)
        self.assertEqual(entries[4]['changes']['waiting_parts'], [1, 0])
        self.assertEqual(entries[5]['changes']['waiting_parts'], [0, 1])
        core.delete_customer(self.con, cid)
        self.assertEqual(self.events('tickets', tid)[0]['changes'], {'customer_id': [cid, None]})
        self.assertFalse(any(row['changes'] for row in self.events('customers', cid)))

    def test_status_dates_have_a_zone_in_human_output_without_changing_raw_values(self):
        from lablord import history
        tid = core.create_ticket(self.con, core.add_customer(self.con, 'Sam'))
        core.set_status(self.con, tid, 'closed')
        for field in ('paid', 'picked_up'):
            core.set_toggle(self.con, tid, field, 1)
            row = self.events('tickets', tid)[0]
            stamp = core.get_ticket(self.con, tid)[field + '_at']
            self.assertEqual(row['changes'][field + '_at'], [None, stamp])
            self.assertIn(history.local_time(stamp + 'Z'), [v for _, _, v in history.fields(row)])

    def test_inventory_movement_and_ticket_share_one_action(self):
        pid = inventory.create_component(self.con, 'USB-C', quantity=9)
        cid = core.add_customer(self.con, 'Ada')
        tid = core.create_ticket(self.con, cid)
        inventory.adjust_quantity(self.con, pid, 1)
        core.add_ticket_part(self.con, tid, pid, 3)
        stock = self.events('parts', pid)
        self.assertEqual(len(stock), 3)
        line = self.events('tickets', tid)[0]
        self.assertEqual(line['action_id'], stock[0]['action_id'])
        self.assertEqual(line['related_id'], pid)
        self.assertEqual(line['changes'], {'used': [0, 3]})
        self.assertEqual(stock[0]['changes'], {'quantity': [10, 7]})
        self.assertEqual(stock[0]['related_id'], tid)
        self.assertIsNone(stock[1]['related_id'])
        core.set_ticket_part_qty(self.con, tid, pid, 1)
        core.remove_ticket_part(self.con, tid, pid)
        self.assertEqual([x['changes']['quantity'] for x in self.events('parts', pid)[:2]], [[9, 10], [7, 9]])
        core.add_ticket_part(self.con, tid, pid, 2)
        core.delete_ticket(self.con, tid)
        restock = self.events('parts', pid)[0]
        self.assertEqual(restock['changes']['quantity'], [8, 10])
        self.assertEqual(restock['related_id'], tid)
        closed = core.create_ticket(self.con, cid)
        core.add_ticket_part(self.con, closed, pid, 1)
        core.set_status(self.con, closed, 'closed')
        before = self.events('parts', pid)
        core.delete_ticket(self.con, closed)
        self.assertEqual(self.events('parts', pid), before)

    def test_part_tracks_shelf_names_including_rename_and_unlink(self):
        lid = inventory.create_location(self.con, 'Drawer B')
        pid = inventory.create_component(self.con, 'Jack', location=lid)
        inventory.update_location(self.con, lid, name='Bench bin')
        _, snapshot = inventory.location_delete_scope(self.con, lid)
        inventory.delete_location(self.con, lid, expected=snapshot)
        rows = self.events('parts', pid)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]['changes']['location'], ['Drawer B', 'Bench bin'])
        self.assertEqual(rows[0]['changes']['location'], ['Bench bin', None])
        self.assertEqual(rows[0]['changes']['location_id'], [lid, None])

    def test_photo_metadata_only_no_duplicate_upload(self):
        import io
        from PIL import Image
        from lablord import photos

        tid = core.create_ticket(self.con, core.add_customer(self.con, 'Sam'))
        image = io.BytesIO()
        Image.new('RGB', (40, 40)).save(image, 'PNG')
        for _ in range(2):
            row = photos.add_photo(self.con, tid, io.BytesIO(image.getvalue()), 'intake', 'Intake')
        row = photos.edit_photo(self.con, tid, row['id'], 'final', 'Fixed', photos.snapshot(row))
        photos.delete_photo(self.con, tid, row['id'], photos.snapshot(row))
        entries = self.events('tickets', tid)
        self.assertEqual(len(entries), 4)
        self.assertEqual(entries[1]['changes']['caption'], ['Intake', 'Fixed'])
        self.assertNotIn(row['storage_key'], str(entries))
        self.assertNotIn(row['sha256'], str(entries))

    def test_cli_changes_and_private_timeline(self):
        cid = core.add_customer(self.con, 'Ada')
        self.command('customers', 'edit', str(cid), '--phone', '007')
        self.assertEqual(self.events('customers', cid)[0]['source'], 'cli')
        data = self.cli_json('history', 'customers', str(cid))
        self.assertEqual(data['entries'][0]['changes'], {'phone': [None, '007']})
        self.assertIn('Phone', self.command('history', 'customers', str(cid)))
        self.assertIn('No such record', self.command('history', 'parts', '999', status=1))

    def test_failed_movement_logs_nothing_and_audit_failure_cannot_commit(self):
        pid = inventory.create_component(self.con, 'Jack', quantity=1)
        tid = core.create_ticket(self.con, core.add_customer(self.con, 'Kai'))
        part, ticket = self.events('parts', pid), self.events('tickets', tid)
        with self.assertRaises(inventory.ValidationError):
            core.add_ticket_part(self.con, tid, pid, 2)
        self.con.execute("CREATE TEMP TRIGGER fail_log BEFORE INSERT ON record_history "
                         "WHEN NEW.kind='tickets' BEGIN SELECT RAISE(ABORT, 'log full'); END")
        with self.assertRaises(sqlite3.Error):
            core.add_ticket_part(self.con, tid, pid)
        self.assertEqual(self.events('parts', pid), part)
        self.assertEqual(self.events('tickets', tid), ticket)
        self.assertEqual(inventory.get_component(self.con, pid)['quantity'], 1)
        self.assertEqual(core.list_ticket_parts(self.con, tid), [])

    def test_cascade_redacts_private_text_but_keeps_stock_trail_and_status(self):
        cid = core.add_customer(self.con, 'Private contact', phone='private phone')
        pid = inventory.create_component(self.con, 'Jack', quantity=5)
        tid = core.create_ticket(self.con, cid, serial='private serial')
        core.add_ticket_part(self.con, tid, pid, 2)
        core.set_status(self.con, tid, 'waiting')
        _, expected = core.customer_cascade_scope(self.con, cid)
        core.delete_customer(self.con, cid, cascade=True, expected_cascade=expected)
        trail = self.events('tickets', tid)
        self.assertNotIn('private serial', str(trail))
        self.assertTrue(any(x['changes'].get('waiting_parts') == [0, 1] for x in trail))
        self.assertTrue(any(x['changes'].get('used') == [0, 2] for x in trail))
        self.assertEqual(self.events('parts', pid)[0]['changes'], {'quantity': [3, 5]})
        self.assertEqual(self.events('parts', pid)[0]['action_id'], trail[0]['action_id'])
        self.assertFalse(any(x['changes'] for x in self.events('customers', cid)))

    def test_paged_record_is_stable_across_new_saves_and_restore(self):
        from lablord import history
        cid = core.add_customer(self.con, 'Søren')
        for n in range(35):
            core.edit_customer(self.con, cid, notes=f'Check {n}')
        newest = history.timeline(self.con, 'customers', cid)
        self.assertEqual(len(newest['entries']), 30)
        core.edit_customer(self.con, cid, notes='Θ')
        older = history.timeline(self.con, 'customers', cid, before=newest['next'])
        all_rows = newest['entries'] + older['entries']
        self.assertEqual(len({x['id'] for x in all_rows}), 36)
        self.assertEqual(all_rows[-1]['changes']['name'], [None, 'Søren'])
        self.assertIsNone(older['next'])
        archive = self.root / 'archive'
        backup.create(self.con, archive)
        backup.restore(archive, self.demo)
        with closing(db.connect(self.demo, create=False)) as restored:
            self.assertEqual(history.timeline(restored, 'customers', cid),
                             history.timeline(self.con, 'customers', cid))


class HistoryWeb(WebCase):
    def test_on_demand_private_history_on_all_saved_records(self):
        core.edit_customer(self.con, 1, notes='<b>private customer</b>')
        core.edit_customer(self.con, 1, notes='new note')
        with self.con:
            self.con.execute("UPDATE tickets SET import_history='private import' WHERE id=1")
        inventory.update_component(self.con, 1, notes='private component')
        inventory.update_component(self.con, 1, notes=None)
        for kind, marker in [('customers', 'private customer'), ('tickets', 'private import'),
                             ('parts', 'private component')]:
            url = f'/history/{kind}/1'
            body = self.get(f'/{kind}/1')[2]
            self.assertIn('id="record-history"', body, kind)
            self.assertIn(f'href="{url}"', body, kind)
            self.assertNotIn(marker, body)
            status, headers, history = self.get(url)
            self.assertEqual(status, 200)
            self.assertEqual(headers['cache-control'], 'no-store')
            self.assertIn(marker, history)
            self.assertNotIn('<b>private customer</b>', history)
            self.assertNotIn('private customer' if kind != 'customers' else 'private import', history)
            self.assertNotEqual(Client(self.app).get(url)[0], 200)
        self.assertEqual(self.get('/history/parts/999999')[0], 404)
        self.assertEqual(self.get('/history/other/1')[0], 404)
        self.assertEqual(self.get('/history/tickets/1?before=-1')[0], 400)

    def test_fragment_preserves_web_source_links_and_excludes_other_records(self):
        data = self.edit_snapshot('/customers/1')
        data.update(name='Renamed', phone='Secret € contact')
        self.post('/customers/1', data)
        status, _, body = self.get('/history/customers/1', headers={'HX-Request': 'true', 'HX-Target': 'history-results'})
        self.assertEqual(status, 200)
        self.assertNotIn('<html', body)
        self.assertIn('Secret € contact', body)
        self.assertIn('>web<', body)
        self.assertIn('href="/tickets/1"', body)
        self.assertNotIn('Secret € contact', self.get('/history/customers/2')[2])

    def test_ticket_changes_and_print_privacy(self):
        core.edit_ticket(self.con, 1, diagnosis_report='historical-private-text')
        core.edit_ticket(self.con, 1, diagnosis_report='new internal text')
        core.update_prices(self.con, 1, 2000, 3000, 400)
        body = self.get('/history/tickets/1')[2]
        self.assertIn('historical-private-text', body)
        self.assertIn('new internal text', body)
        self.assertIn('30.00', body)
        self.assertIn('href="/parts/15"', body)
        self.assertNotIn('historical-private-text', self.get('/tickets/1')[2])

    def test_saving_an_unchanged_form_does_not_log_missing_optional_fields(self):
        from lablord import history
        cid = core.add_customer(self.con, 'Sam')
        url = f'/customers/{cid}'
        data = dict.fromkeys(core.CUSTOMER_FIELDS, '')
        data.update(self.edit_snapshot(url), name='Sam')
        self.post(url, data)
        self.assertEqual(len(history.timeline(self.con, 'customers', cid)['entries']), 1)
        data.update(self.edit_snapshot(url), phone='007')
        self.post(url, data)
        data.update(self.edit_snapshot(url), phone='')
        self.post(url, data)
        changes = history.timeline(self.con, 'customers', cid)['entries']
        self.assertEqual(len(changes), 3)
        self.assertEqual(changes[0]['changes'], {'phone': ['007', '']})
