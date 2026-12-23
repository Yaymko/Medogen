"""Быстродействие при большом числе пакетов: список «Пакеты» не перечитывает с диска пакеты,
которые не менялись; папка OUT не разбирает заново неизменившиеся пакеты; журнал маршрутизации
читается с конца, а не целиком."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.environ.get("MEDOGEN_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from medogen_core import exchange, webui  # noqa: E402


def touch_later(path):
    """Время изменения заведомо новее прежнего, даже на ФС с грубыми отметками времени."""
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


class PackageListCache(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.root = self.box.name
        os.makedirs(os.path.join(self.root, "orgs"))
        shutil.copy(os.path.join(ROOT, "orgs", "default.json"), os.path.join(self.root, "orgs", "default.json"))
        self.app = webui.App(self.root)
        r = self.app.build({"stand": "default.json", "scenario": {
            "format": "2.7.1", "type": "document", "from": "pravit_mo", "to": ["mo_duma"]}})
        self.assertIsNone(r["error"], r.get("log"))
        self.doc = r["packages"][0]
        r = self.app.build({"stand": "default.json", "scenario": {"packages": [
            {"type": "receipt", "reply_to": "ui:" + self.doc["id"], "receipt": {"accepted": True}}]}})
        self.assertIsNone(r["error"], r.get("log"))
        self.receipt = r["packages"][0]
        # входящий пакет без манифеста (как забранный из OUT)
        self.inc = os.path.join(self.app.incoming, "inc1")
        shutil.copytree(self.doc["folder"], self.inc)

    def tearDown(self):
        self.box.cleanup()

    def cards(self):
        return {c["id"]: c for c in self.app.packages()}

    def test_second_listing_does_not_reread_unchanged_packages(self):
        self.cards()
        with mock.patch.object(webui, "read_package", side_effect=AssertionError("read_package")), \
                mock.patch.object(webui.App, "file_tree", side_effect=AssertionError("file_tree")):
            cards = self.cards()
        self.assertEqual(len(cards), 3)

    def test_links_are_not_duplicated_by_cache(self):
        for _ in range(3):
            cards = self.cards()
        self.assertEqual(cards[self.doc["id"]]["children"], [self.receipt["id"]])
        self.assertEqual(cards[self.receipt["id"]]["parent_id"], self.doc["id"])

    def test_new_file_in_package_shows_up(self):
        self.cards()
        with open(os.path.join(self.doc["folder"], "extra.txt"), "w") as f:
            f.write("x")
        names = [f["name"] for f in self.cards()[self.doc["id"]]["files"]]
        self.assertIn("extra.txt", names)

    def test_changed_file_in_package_shows_new_size(self):
        self.cards()
        p = os.path.join(self.doc["folder"], "envelope.ini")
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n; дописано\n")
        touch_later(p)
        size = {f["name"]: f["size"] for f in self.cards()[self.doc["id"]]["files"]}["envelope.ini"]
        self.assertEqual(size, os.path.getsize(p))

    def test_manifest_change_shows_up(self):
        self.cards()
        exchange.mark_sent(self.doc["folder"], "in", "/somewhere/IN/x")
        touch_later(exchange.manifest_path(self.doc["folder"]))
        self.assertTrue(self.cards()[self.doc["id"]].get("sent_in"))

    def test_taken_info_shows_up(self):
        self.cards()
        self.app._write_taken(self.inc, {"stand": "Стенд 1", "out": "/x/OUT", "at": "now"})
        self.assertEqual(self.cards()["_incoming/inc1"]["taken_from"]["stand"], "Стенд 1")

    def test_deleted_package_disappears(self):
        self.cards()
        self.app.delete_package({"id": self.receipt["id"]})
        cards = self.cards()
        self.assertNotIn(self.receipt["id"], cards)
        self.assertEqual(cards[self.doc["id"]]["children"], [])

    def test_open_package_still_validates(self):
        self.cards()
        card = self.app.package_card(self.doc["folder"])
        self.assertIn("errors", card)


class OutListCache(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        root = self.box.name
        os.makedirs(os.path.join(root, "orgs"))
        shutil.copy(os.path.join(ROOT, "orgs", "default.json"), os.path.join(root, "orgs", "default.json"))
        app = webui.App(root)
        r = app.build({"stand": "default.json", "scenario": {
            "format": "2.7.1", "type": "document", "from": "pravit_mo", "to": ["mo_duma"]}})
        self.assertIsNone(r["error"], r.get("log"))
        self.out = os.path.join(root, "OUT")
        self.pkg = os.path.join(self.out, "p1")
        shutil.copytree(r["packages"][0]["folder"], self.pkg)

    def tearDown(self):
        self.box.cleanup()

    def test_unchanged_out_package_is_not_parsed_again(self):
        first = exchange.list_out(self.out)
        with mock.patch.object(exchange, "read_package", side_effect=AssertionError("read_package")):
            second = exchange.list_out(self.out)
        self.assertEqual(first, second)

    def test_rewritten_out_package_is_parsed_again(self):
        exchange.list_out(self.out)
        p = os.path.join(self.pkg, "envelope.ini")
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n")
        touch_later(p)
        calls = []
        real = exchange.read_package
        with mock.patch.object(exchange, "read_package", side_effect=lambda f: calls.append(f) or real(f)):
            exchange.list_out(self.out)
        self.assertEqual(len(calls), 1)


class JournalTail(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.box.name, "orgs"))
        self.app = webui.App(self.box.name)
        os.makedirs(os.path.dirname(self.app.journal))

    def tearDown(self):
        self.box.cleanup()

    def write(self, n, tail=""):
        with open(self.app.journal, "w", encoding="utf-8") as f:
            for i in range(n):
                f.write(json.dumps({"name": f"пакет {i}", "pad": "я" * 200}, ensure_ascii=False) + "\n")
            f.write(tail)

    def test_newest_first_and_limited(self):
        self.write(5000)
        items = self.app.route_journal(limit=200)["items"]
        self.assertEqual(len(items), 200)
        self.assertEqual(items[0]["name"], "пакет 4999")
        self.assertEqual(items[-1]["name"], "пакет 4800")

    def test_short_journal_and_broken_tail(self):
        self.write(3, tail='{"name": "недописан')
        items = self.app.route_journal(limit=200)["items"]
        self.assertEqual([i["name"] for i in items], ["пакет 2", "пакет 1", "пакет 0"])

    def test_big_journal_is_not_read_whole(self):
        self.write(20000)
        size = os.path.getsize(self.app.journal)
        t = time.perf_counter()
        read = []
        real_open = open

        class Spy:
            def __init__(self, f):
                self.f = f

            def __getattr__(self, k):
                return getattr(self.f, k)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

            def read(self, n=-1):
                data = self.f.read(n)
                read.append(len(data))
                return data

            def readlines(self):
                data = self.f.readlines()
                read.append(sum(len(x) for x in data))
                return data

        with mock.patch("builtins.open", lambda *a, **k: Spy(real_open(*a, **k))):
            self.app.route_journal(limit=200)
        self.assertLess(sum(read), size / 10, "журнал прочитан почти целиком")
        self.assertLess(time.perf_counter() - t, 1)


if __name__ == "__main__":
    unittest.main()
