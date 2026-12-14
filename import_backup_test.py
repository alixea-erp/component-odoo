# Tests of import_backup.py: python3 -B -m unittest import_backup_test.py
import fcntl
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import import_backup as loader  # noqa: E402

SHA = "ab" + "c" * 38
IMPORT_ID = "0b6b8c34-5a8e-4f53-9d2b-3f1e2a9c7d10"
DUMP = (
    b"--\n-- PostgreSQL database dump\n--\n\n-- Dumped from database version 18.7\n\n"
    b"CREATE TABLE public.ir_module_module (\n    id integer NOT NULL,\n    name character varying\n);\n"
)
SQL = DUMP + b"COPY public.ir_module_module (id, name) FROM stdin;\n1\tbase\n\\.\n\nCREATE INDEX x ON public.ir_module_module (name);\n"


def info(name, flag_bits=0, compress_type=zipfile.ZIP_DEFLATED, link=False):
    zip_info = zipfile.ZipInfo(name)
    zip_info.flag_bits = flag_bits
    zip_info.compress_type = compress_type
    zip_info.file_size = 10
    if link:
        zip_info.external_attr = 0o120777 << 16
    return zip_info


def module_files(plan):
    return {name: sorted(path for path, _ in files) for name, files in plan.modules.items()}


class PlanTests(unittest.TestCase):
    def test_backup_from_odoo(self):
        plan = loader.plan_members(
            [info("dump.sql"), info("manifest.json"), info(f"filestore/ab/{SHA}"), info(f"filestore/checklist/ab/{SHA}")]
        )
        self.assertEqual(plan.sql.filename, "dump.sql")
        self.assertEqual(plan.manifest.filename, "manifest.json")
        self.assertEqual([path for path, _ in plan.files], [f"ab/{SHA}"])
        self.assertEqual(plan.modules, {})
        self.assertEqual(plan.notes, [])

    def test_backup_in_a_folder_with_modules(self):
        plan = loader.plan_members(
            [
                info("backup/"),
                info("backup/db.sql"),
                info(f"backup/filestore/prod/ab/{SHA}"),
                info(f"backup/filestore/prod/abc/{SHA[:2]}c{SHA[3:]}"),
                info("backup/addons/my_module/__manifest__.py"),
                info("backup/addons/my_module/models/sale.py"),
                info("backup/addons/my_module/__pycache__/sale.cpython-312.pyc"),
                info("backup/addons/README.md"),
                info("__MACOSX/backup/._db.sql"),
                info("backup/.DS_Store"),
            ]
        )
        self.assertEqual(plan.sql.filename, "backup/db.sql")
        self.assertEqual([path for path, _ in plan.files], [f"ab/{SHA}", f"abc/{SHA[:2]}c{SHA[3:]}"])
        self.assertEqual(module_files(plan), {"my_module": ["__manifest__.py", "models/sale.py"]})
        self.assertEqual(plan.notes, ["1 other files in the backup were left out, such as backup/addons/README.md."])

    def test_what_is_left_out(self):
        plan = loader.plan_members(
            [
                info("dump.sql"),
                info("../evil.py"),
                info("addons/bad name/__manifest__.py"),
                info("addons/outer/__manifest__.py"),
                info("addons/outer/inner/__manifest__.py"),
                info("other/outer/__manifest__.py"),
                info("addons/linked/__manifest__.py", link=True),
                info(f"filestore/zz/{SHA}"),
            ]
        )
        self.assertEqual(module_files(plan), {"outer": ["__manifest__.py", "inner/__manifest__.py"]})
        self.assertIn("The folder addons/bad name has a name Odoo cannot load, so it was left out.", plan.notes)
        self.assertIn("Module outer is in the backup twice. The copy in other/outer was left out.", plan.notes)
        self.assertRegex(plan.notes[-1], r"^5 other files .* such as \.\./evil\.py")

    def test_refused(self):
        cases = [
            ([info(f"filestore/ab/{SHA}")], "no .sql file"),
            ([info("a.sql"), info("b.sql")], "more than one .sql file at its top: a.sql, b.sql"),
            ([info("dump.sql", flag_bits=0x1)], "password"),
            ([info("dump.sql", compress_type=9)], "Deflate64"),
            ([info("dump.sql", compress_type=93)], "compression this import cannot read"),
        ]
        for infos, words in cases:
            with self.subTest(words), self.assertRaisesRegex(loader.LoadError, re.escape(words)):
                loader.plan_members(infos)


class SqlTests(unittest.TestCase):
    def test_header_of_an_odoo_dump(self):
        header, rows_start = loader.read_header(io.BytesIO(SQL))
        self.assertEqual(header, SQL)
        self.assertEqual(header[:rows_start], DUMP[:-1])
        loader.check_sql_header(header[:rows_start], 18)

    def test_header_refused(self):
        cases = [
            (b"PGDMP\x01\x0f", "binary pg_dump"),
            (b"-- MySQL dump 10.13\n" + DUMP, "MySQL"),
            (DUMP + b"\\connect odoo\n", "makes databases or roles"),
            (b"CREATE DATABASE odoo WITH TEMPLATE = template0;\n" + DUMP, "makes databases or roles"),
            (b"CREATE ROLE odoo;\n" + DUMP, "makes databases or roles"),
            (DUMP.replace(b"18.7", b"19.1"), "PostgreSQL 19, newer than this deployment's 18"),
            (b"-- PostgreSQL database dump\nCREATE TABLE public.res_partner (\n);\n", "not a dump of an Odoo database"),
        ]
        for header, words in cases:
            with self.subTest(words), self.assertRaisesRegex(loader.LoadError, re.escape(words)):
                loader.check_sql_header(header, 18)

    def test_errors_without_the_harmless_ones(self):
        errors = loader.SqlErrors()
        errors.read(
            io.BytesIO(
                b'psql:<stdin>:3: ERROR:  role "prod" does not exist\n'
                b"psql:<stdin>:4: ERROR:  must be owner of extension plpgsql\n"
                b"psql:<stdin>:5: ERROR:  permission denied for function pg_replication_origin_advance\n"
                b'psql:<stdin>:9: ERROR:  relation "x" does not exist\n'
                b"LINE 1: COPY x FROM stdin;\n"
            )
        )
        self.assertEqual(errors.count, 1)
        self.assertEqual(errors.first, ['line 9: ERROR:  relation "x" does not exist'])

    def test_odoo_series(self):
        self.assertEqual(loader.odoo_series("19.0.1.3"), "19.0")
        self.assertEqual(loader.odoo_series("saas~18.3.1.0"), "saas~18.3")
        self.assertIsNone(loader.odoo_series(""))


class RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        if "sig=old" in parts.query:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with open(os.path.join(self.server.root, parts.path.lstrip("/")), "rb") as file:
            data = file.read()
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
        start, end = int(match[1]), min(int(match[2]), len(data) - 1)
        body = data[start : end + 1]
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class FakePostgres:
    """Answers the queries the worker makes, and keeps the databases it made with their comments"""

    has_admin = True

    def __init__(self, psql_path, out, base_version="19.0.1.3", installed=("base", "web", "my_module")):
        self.psql_path = psql_path
        self.out = out
        self.base_version = base_version
        self.installed = installed
        self.databases = {}
        self.statements = []

    def query(self, sql, params=(), database="postgres", admin=False):
        self.statements.append(sql)
        name = (re.search(r'"([^"]+)"', sql) or [None, None])[1]
        if sql.startswith("SELECT shobj_description"):
            return [(self.databases[params[0]],)] if params[0] in self.databases else []
        if sql.startswith("DROP DATABASE"):
            self.databases.pop(name)
        elif sql.startswith("CREATE DATABASE"):
            self.databases[name] = None
        elif sql.startswith("COMMENT ON DATABASE"):
            self.databases[name] = loader.MARK
        elif sql == "SHOW server_version_num":
            return [("180007",)]
        elif "WHERE name = 'base'" in sql:
            return [(self.base_version,)]
        elif "state IN" in sql:
            return [(module,) for module in self.installed]
        return []

    def psql(self, database):
        return [self.psql_path], {**os.environ, "FAKE_PSQL_OUT": self.out}


class Fixture:
    """A deployment in a temporary folder, a backup served by byte ranges, and a psql that keeps what it was given"""

    def __init__(self, test, stage="development"):
        self.folder = tempfile.TemporaryDirectory()
        test.addCleanup(self.folder.cleanup)
        root = self.folder.name
        for path in ("addons/base", "code/odoo/addons/web", "extra", "data/etc-odoo", "bin"):
            os.makedirs(os.path.join(root, path))
        for path in ("addons/base/__manifest__.py", "code/odoo/addons/web/__manifest__.py"):
            open(os.path.join(root, path), "w").close()
        with open(os.path.join(root, "data/etc-odoo/odoo.conf"), "w") as conf:
            conf.write(f"[options]\naddons_path = {root}/extra,{root}/addons\nadmin_passwd = 100%secret\n")
        self.psql = os.path.join(root, "bin/psql")
        with open(self.psql, "w") as script:
            script.write(
                "#!/bin/sh\ncat > \"$FAKE_PSQL_OUT\"\n"
                "echo 'psql:<stdin>:3: ERROR:  role \"prod\" does not exist' >&2\n"
                "echo 'psql:<stdin>:9: ERROR:  relation \"x\" does not exist' >&2\n"
            )
        os.chmod(self.psql, 0o755)
        self.deployment = loader.Deployment(
            {
                "ALIXEA_DATA": f"{root}/data",
                "ALIXEA_EXTRA_ADDONS": f"{root}/extra",
                "DATABASE": "odoo",
                "ODOO_VERSION": "19.0",
                "STAGE": stage,
                "PYTHONPATH": f"{root}/code",
            }
        )
        os.makedirs(self.deployment.state_dir)

        with zipfile.ZipFile(os.path.join(root, "backup.zip"), "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("backup/db.sql", SQL)
            archive.writestr(f"backup/filestore/prod/ab/{SHA}", b"an attachment")
            archive.writestr("backup/addons/my_module/__manifest__.py", "{'name': 'My module'}")
            archive.writestr("backup/addons/my_module/models/sale.py", "# sale")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        self.server.root = root
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/backup.zip"

    def path(self, *parts):
        return os.path.join(self.folder.name, *parts)

    def run_worker(self, postgres, options, url=None):
        loader.write_json(self.deployment.path("request.json"), {"importID": IMPORT_ID, "url": url or self.url, "options": options})
        loader.write_json(self.deployment.path("state.json"), loader.initial_state(IMPORT_ID, options))
        loader.work(self.deployment, postgres)
        return loader.read_json(self.deployment.path("state.json"))


def rows(data):
    return {row["entity"]: row for row in data["state"]["entities"]}


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(self)
        self.postgres = FakePostgres(self.fixture.psql, self.fixture.path("psql.out"))

    def test_load_into_the_side_database(self):
        data = self.fixture.run_worker(self.postgres, {"addons": True, "neutralize": True})

        self.assertEqual(data["phase"], "switch", data["state"].get("message"))
        with open(self.fixture.path("psql.out"), "rb") as out:
            self.assertEqual(out.read(), SQL)
        self.assertEqual(self.postgres.databases, {"odoo__alixea_import": loader.MARK})
        with open(self.fixture.path("data/filestore/odoo__alixea_import/ab", SHA), "rb") as file:
            self.assertEqual(file.read(), b"an attachment")
        self.assertTrue(os.path.isfile(self.fixture.path("extra/my_module/models/sale.py")))
        self.assertEqual(sorted(os.listdir(self.fixture.path("extra"))), ["my_module"])
        with open(self.fixture.deployment.path("switch")) as mark:
            self.assertEqual(mark.read(), f"importID={IMPORT_ID}\nneutralize=true\n")
        self.assertFalse(os.path.exists(self.fixture.deployment.path("request.json")))

        by_entity = rows(data)
        self.assertEqual((by_entity["database"]["status"], by_entity["database"]["done"]), ("done", len(SQL)))
        self.assertEqual((by_entity["files"]["status"], by_entity["files"]["done"]), ("done", len(b"an attachment")))
        self.assertEqual((by_entity["addons"]["status"], by_entity["addons"]["done"]), ("done", 1))
        self.assertEqual(by_entity["switch"]["status"], "running")
        self.assertTrue(data["hasErrors"])
        self.assertEqual(data["state"]["warnings"], ['The database load had 1 errors. The first: line 9: ERROR:  relation "x" does not exist'])

    def test_another_odoo_version_is_removed_again(self):
        self.postgres.base_version = "17.0.1.3"
        data = self.fixture.run_worker(self.postgres, {"addons": True, "neutralize": True})

        self.assertEqual((data["phase"], data["state"]["status"]), ("ended", "failed"))
        self.assertIn("This backup is from Odoo 17.0, and this deployment runs Odoo 19.0.", data["state"]["message"])
        self.assertEqual(self.postgres.databases, {})
        self.assertFalse(os.path.exists(self.fixture.path("data/filestore/odoo__alixea_import")))
        self.assertFalse(os.path.exists(self.fixture.deployment.path("switch")))

    def test_a_missing_module_stops_the_load(self):
        self.postgres.installed = ("base", "web", "my_module", "sale_custom")
        data = self.fixture.run_worker(self.postgres, {"addons": True, "neutralize": False})

        self.assertEqual(data["state"]["status"], "failed")
        self.assertIn("missing on this deployment: sale_custom.", data["state"]["message"])

    def test_production_never_writes_modules(self):
        fixture = Fixture(self, stage="production")
        data = fixture.run_worker(FakePostgres(fixture.psql, fixture.path("psql.out")), {"addons": True, "neutralize": False})

        self.assertEqual(data["state"]["status"], "failed")
        self.assertIn("missing on this deployment: my_module.", data["state"]["message"])
        self.assertEqual(os.listdir(fixture.path("extra")), [])

    def test_a_database_somebody_else_made_is_left_alone(self):
        self.postgres.databases["odoo__alixea_import"] = "mine"
        data = self.fixture.run_worker(self.postgres, {"addons": False, "neutralize": False})

        self.assertIn("is in the way", data["state"]["message"])
        self.assertEqual(self.postgres.databases, {"odoo__alixea_import": "mine"})

    def test_not_a_zip(self):
        with open(self.fixture.path("backup.zip"), "wb") as file:
            file.write(b"7z\xbc\xaf\x27\x1c" + b"\0" * 100)
        data = self.fixture.run_worker(self.postgres, {"addons": False, "neutralize": False})

        self.assertIn("The file is a 7z archive, not a zip.", data["state"]["message"])


class RemoteFileTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(self)
        self.request = self.fixture.deployment.path("request.json")

    def test_reads_across_the_read_ahead(self):
        with open(self.fixture.path("backup.zip"), "rb") as file:
            expected = file.read()
        loader.write_json(self.request, {"url": self.fixture.url})
        remote = loader.RemoteFile(loader.Link(self.request))
        self.addCleanup(remote.close)
        self.patch("READ_AHEAD", 100)

        remote.seek(5)
        pieces = [remote.read(77) for _ in range(len(expected) // 77 + 2)]
        self.assertEqual(b"".join(pieces), expected[5:])
        remote.seek(-10, 2)
        self.assertEqual(remote.read(), expected[-10:])

    def test_waits_for_a_new_link(self):
        self.patch("URL_POLL_SECONDS", 0.05)
        loader.write_json(self.request, {"url": f"{self.fixture.url}?sig=old"})

        def renew():
            time.sleep(0.3)
            loader.write_json(self.request, {"url": f"{self.fixture.url}?sig=new"})

        threading.Thread(target=renew).start()
        remote = loader.RemoteFile(loader.Link(self.request))
        self.addCleanup(remote.close)
        self.assertEqual(remote.read(2), b"PK")

    def patch(self, name, value):
        old = getattr(loader, name)
        setattr(loader, name, value)
        self.addCleanup(setattr, loader, name, old)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(self)
        self.deployment = self.fixture.deployment
        self.postgres = FakePostgres(self.fixture.psql, self.fixture.path("psql.out"))
        loader.write_json(self.deployment.path("state.json"), loader.initial_state(IMPORT_ID, {"addons": False, "neutralize": True}))
        loader.write_json(self.deployment.path("request.json"), {"importID": IMPORT_ID, "url": "https://old", "options": {}})

    def hold_lock(self):
        descriptor = os.open(self.deployment.path("worker.lock"), os.O_RDWR | os.O_CREAT)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        self.addCleanup(os.close, descriptor)

    def test_check(self):
        answer = loader.check(self.deployment)
        self.assertEqual((answer["version"], answer["modules"], answer["canWriteAddons"]), ("19.0", ["base", "web"], True))

    def test_status_of_a_running_load_takes_the_new_link(self):
        self.hold_lock()
        answer = loader.status(self.deployment, {"importID": IMPORT_ID, "url": "https://new"})

        self.assertEqual(answer["phase"], "running")
        self.assertEqual(loader.read_json(self.deployment.path("request.json"))["url"], "https://new")
        self.assertEqual(loader.status(self.deployment, {"importID": "6f1c1f4e-0000-4000-8000-000000000000"}), {"phase": "none"})

    def test_status_of_a_worker_that_died(self):
        answer = loader.status(self.deployment, {"importID": IMPORT_ID})
        self.assertEqual((answer["phase"], answer["state"]["status"]), ("ended", "failed"))

    def test_cancel_removes_what_was_loaded(self):
        self.postgres.databases["odoo__alixea_import"] = loader.MARK
        os.makedirs(self.fixture.path("data/filestore/odoo__alixea_import/ab"))
        open(self.deployment.path("switch"), "w").close()

        self.assertEqual(loader.cancel(self.deployment, self.postgres, {"importID": IMPORT_ID}), {"status": "ok"})
        self.assertEqual(self.postgres.databases, {})
        self.assertFalse(os.path.exists(self.fixture.path("data/filestore/odoo__alixea_import")))
        self.assertFalse(os.path.exists(self.deployment.path("switch")))
        self.assertEqual(loader.read_json(self.deployment.path("state.json"))["state"]["status"], "cancelled")

    def test_ended(self):
        data = loader.read_json(self.deployment.path("state.json"))
        loader.write_json(self.deployment.path("state.json"), {**data, "phase": "switch", "hasErrors": True})
        loader.ended(self.deployment, "done", "")
        state = loader.read_json(self.deployment.path("state.json"))
        self.assertEqual((state["phase"], state["state"]["status"], rows(state)["switch"]["status"]), ("ended", "partial", "done"))

        loader.write_json(self.deployment.path("state.json"), {**data, "phase": "switch"})
        loader.ended(self.deployment, "failed", "module sale_custom")
        state = loader.read_json(self.deployment.path("state.json"))
        self.assertEqual((state["state"]["status"], state["state"]["message"]), ("failed", "module sale_custom"))


if __name__ == "__main__":
    unittest.main()
