import io
import json
import re

from PIL import Image

from lablord import core, photos
from helpers import Client, WebCase


URL = "/tickets/1/photos"


class PhotoWeb(WebCase):
    def test_gallery_and_dedicated_page(self):
        status, _, page = self.get(URL)
        self.assertEqual(status, 200)
        for text in ("Repair #1", "Ada Lovelace", "Acme X1", 'enctype="multipart/form-data"',
                     'value="intake" selected', 'capture="environment"', 'multiple'):
            self.assertIn(text, page)
        repair = self.get("/tickets/1")[2]
        self.assertIn('href="/tickets/1/photos" target="_blank"', repair)
        self.assertIn('form="delete-repair"', repair)
        self.assertNotIn('photo-upload', repair.split('id="repair-work"')[1].split('</form>')[0])
        self.assertEqual(self.get("/tickets/999/photos")[0], 404)

    def image(self, color="blue"):
        data = io.BytesIO()
        Image.new("RGB", (6, 8), color).save(data, "PNG")
        return data.getvalue()

    def upload(self, *files, url=URL, ajax=False, token=None, caption="café <b>"):
        def multipart(env, start):
            env["CONTENT_TYPE"] = "multipart/form-data; boundary=example"
            if not ajax:
                env.pop("HTTP_X_CSRF_TOKEN")
            return self.app(env, start)

        client = Client(multipart)
        client.cookie, client.csrf = self.client.cookie, self.client.csrf
        fields = {"_store": self.client.store, "_csrf": token if token is not None else client.csrf, "stage": "final", "caption": caption}
        body = b"".join(f'--example\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                        for k, v in fields.items())
        for data in files:
            body += (b'--example\r\nContent-Disposition: form-data; name="photo"; filename="../board.png"\r\n'
                     b'Content-Type: image/png\r\n\r\n' + data + b'\r\n')
        return client.post(url, raw_body=body + b"--example--\r\n",
                           headers={"Accept": "application/json"} if ajax else {})

    def test_plain_batch_over_bottle_memory_threshold(self):
        images = []
        for color in ('red', 'green', 'blue', 'white'):
            out = io.BytesIO()
            Image.new('RGB', (160, 160), color).save(out, 'PNG', compress_level=0)
            images.append(out.getvalue())
        status, _, page = self.upload(*images)
        self.assertEqual(status, 200, page[:240])
        self.assertEqual(self.con.execute('SELECT count(*) FROM ticket_photos').fetchone()[0], 4)

    def test_partial_batch_retry_and_closed_ticket(self):
        before = core.get_ticket(self.con, 3)
        url = "/tickets/3/photos"
        status, _, page = self.upload(self.image(), b"bad", url=url)
        self.assertEqual(status, 200)
        self.assertIn("1: Saved", page)
        self.assertIn("2: Failed", page)
        self.assertIn("café &lt;b&gt;", page)
        status, _, body = self.upload(self.image(), url=url, ajax=True)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["count"], 1)
        self.assertEqual(core.get_ticket(self.con, 3), before)

    def test_duplicate_feedback_and_caption_conflict(self):
        data = self.image()
        new = json.loads(self.upload(data, ajax=True)[2])
        self.assertIn("Saved as photo #1", new["messages"][0])
        before = self.con.execute("SELECT count(*) FROM record_history").fetchone()[0]
        same = json.loads(self.upload(data, ajax=True, caption=" café <b> ")[2])
        self.assertFalse(same["failed"])
        self.assertIn("unchanged", same["messages"][0])
        self.assertEqual((new["created"], same["created"]), (1, 0))
        conflict = json.loads(self.upload(data, ajax=True, caption="draft")[2])
        self.assertTrue(conflict["failed"])
        self.assertIn("caption", conflict["messages"][0])
        self.assertIn("Edit photo #1", conflict["messages"][0])
        page = self.upload(data, caption="draft")[2]
        self.assertIn('value="draft"', page)
        self.assertIn("1: Failed", page)
        self.assertEqual(photos.get_photo(self.con, 1, 1)["caption"], "café <b>")
        self.assertEqual(self.con.execute("SELECT count(*) FROM record_history").fetchone()[0], before)

    def test_duplicate_bad_original_is_a_per_file_failure(self):
        data = self.image()
        self.upload(data)
        path = photos.path_for(self.con, photos.get_photo(self.con, 1, 1))
        path.rename(self.root / "held")
        status, _, page = self.upload(data, self.image("red"))
        self.assertEqual(status, 200)
        self.assertIn("1: Failed", page)
        self.assertIn("2: Saved", page)
        path.write_bytes(data[:-1])
        result = json.loads(self.upload(data, ajax=True)[2])
        self.assertTrue(result["failed"])
        self.assertIn("damaged", result["messages"][0])
        self.assertEqual(path.read_bytes(), data[:-1])

    def test_upload_limits_and_csrf(self):
        self.assertEqual(self.upload(self.image(), token="bad")[0], 403)
        self.assertEqual(self.upload(*([self.image()] * 5))[0], 400)
        self.assertEqual(self.upload()[0], 400)
        self.assertEqual(self.con.execute("SELECT count(*) FROM ticket_photos").fetchone()[0], 0)

    def test_private_files_and_review(self):
        data = self.image()
        self.assertEqual(self.upload(data, self.image("red"))[0], 200)
        for kind in ("thumb", "preview", "original", "download"):
            path = f"{URL}/1/{kind}"
            self.assertEqual(Client(self.app).get(path)[0], 303)
            self.assertEqual(self.get(path.replace("tickets/1", "tickets/2"))[0], 404)
            status, headers, body = self.get(path)
            self.assertEqual(status, 200)
            self.assertEqual(headers["cache-control"], "no-store")
            self.assertEqual(headers["x-content-type-options"], "nosniff")
            if kind in ("original", "download"):
                self.assertEqual(headers["content-type"], "image/png")
                self.assertEqual(body.encode("latin-1"), data)
            else:
                self.assertEqual(headers["content-type"], "image/jpeg")
        self.assertIn("attachment", headers["content-disposition"])
        status, _, page = self.get(URL + "/view?photo=1&photo=2")
        self.assertEqual(status, 200)
        for text in ("/1/preview", "/2/preview", "/1/original", "/2/download", "GPS"):
            self.assertIn(text, page)
        self.assertEqual(self.get(URL + "/view?photo=1&photo=1")[0], 400)
        self.assertEqual(self.get(URL + "/view?photo=1&photo=99")[0], 404)
        self.assertIn("Next", self.get(URL + "/view?photo=1")[2])
        self.assertIn("Previous", self.get(URL + "/view?photo=2")[2])
        page = self.get("/tickets/1")[2]
        self.assertNotIn("café", page.split('class="repair-print"')[1].split('</article>')[0])

    def test_delete_retention_warnings(self):
        gallery = self.upload(self.image())[2]
        ticket = self.get("/tickets/1")[2].split('id="delete-repair"')[1].split('</form>')[0]
        customer = self.get("/customers/1")[2].split('id="customer-repair-management"')[1]
        for page in (ticket, customer):
            with self.subTest(page=page[:30]):
                self.assertIn("photo references", page)
                self.assertIn("files remain", page)
                self.assertIn("photos-cleanup", page)
                self.assertIn("backups", page)
        self.assertIn("may still identify", customer)
        self.assertIn("ticket history", gallery)
        self.assertIn("backups", gallery)
        self.assertNotIn("Permanently delete", gallery)

    def test_edit_snapshot_and_explicit_deletion(self):
        page = self.upload(self.image())[2]
        self.assertIn('name="expected"', page)
        expected = re.search(r'name="expected" value="([^"]+)"', page)[1]
        edit, delete = URL + "/1/edit", URL + "/1/delete"
        self.assertIn("Confirm delete photo", page)
        self.assertIn('/1/preview', page)
        self.assertEqual(self.post(delete, {"expected": expected})[0], 400)
        draft = dict(stage="during", caption="board & flex", expected=expected)
        status, _, body = self.post(edit, draft, headers={"Accept": "application/json"})
        self.assertEqual(status, 200)
        gallery = json.loads(body)["html"]
        self.assertIn("board &amp; flex", gallery)
        self.assertIn("During repair (1)", gallery)
        self.assertIn(f'name="expected_photos" value="{core.ticket_photo_scope(self.con, 1)[1]}"', gallery)
        self.assertEqual(self.post(delete, dict(confirm="yes", expected=expected))[0], 409)
        draft["caption"] = "pending edit"
        status, _, body = self.post(edit, draft)
        self.assertEqual(status, 409)
        self.assertIn("pending edit", body)
        current = re.search(r'name="expected" value="([^"]+)"', gallery)[1]
        self.assertNotEqual(expected, current)
        self.assertEqual(self.post(delete, dict(confirm="yes", expected=current))[0], 200)
        self.assertEqual(core.ticket_photo_scope(self.con, 1), (0, ""))
        self.assertEqual(self.get(URL + "/1/original")[0], 404)

    def test_bad_session_origin_and_request_limit(self):
        self.assertEqual(self.post(URL, headers={"Origin": "http://elsewhere.test"})[0], 403)
        self.assertEqual(Client(self.app).post(URL)[0], 401)

        def oversized(env, start):
            env["CONTENT_LENGTH"] = str(68 * 1024**2 + 1)
            env["wsgi.input"] = None  # The guard must not start reading this body.
            return self.app(env, start)

        client = Client(oversized)
        client.cookie = self.client.cookie
        self.assertEqual(client.post(URL)[0], 413)

    def test_failed_mixed_ajax_batch_updates_scope(self):
        status, _, body = self.upload(self.image(), b"bad", ajax=True)
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertTrue(result["failed"])
        self.assertIn("html", result)
        self.assertIn(core.ticket_photo_scope(self.con, 1)[1], result["html"])
        self.assertEqual(result["count"], 1)

    def test_photo_intake_redirect(self):
        status, headers, _ = self.post("/tickets/new", {"customer": "1", "add_photos": "1"})
        self.assertEqual(status, 303)
        self.assertRegex(headers["location"], r"^/tickets/[0-9]+/photos")
