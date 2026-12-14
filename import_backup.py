#!/usr/bin/env python3
# Loads a backup of another Odoo into a side database, for the platform's import of a backup (README, "Importing a
# backup"). The platform runs it in the running Odoo container, with a JSON request on stdin:
#   check    what the deployment has: {"version", "freeBytes", "modules", "canWriteAddons"}
#   start    {"importID", "url", "options": {"addons", "neutralize"}}: a worker reads the zip at url by byte ranges
#   status   {"importID", "url"?}: {"phase", "state", "timeSwitch"}. The url replaces the worker's, which expires
#   cancel   {"importID"}: stops the worker and removes what it loaded
# The worker loads the database as <database>__alixea_import, its files beside the live ones, and in development the
# modules the deployment lacks into the repository folder. It then leaves the mark "switch", and the next start of
# Odoo switches to the loaded database (init.sh), which runs "ended done" or "ended failed <reason>" here.
# Nothing here changes the live database. Standard library only, and psycopg2, which Odoo needs anyway.
import configparser
import fcntl
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import zipfile
from datetime import datetime, timezone

MIB = 1024 * 1024
GIB = 1024 * MIB
CHUNK = MIB
READ_AHEAD = 16 * MIB
HEADER_LIMIT = 64 * MIB
SIDE_SUFFIX = "__alixea_import"
# init.sh drops only the databases that carry its comment, so the side database carries it too
MARK = "made by the init.sh of the Odoo component"
# A database takes more room in Postgres than its dump, with its indexes
DATABASE_FACTOR = 2
DISK_MARGIN = 2 * GIB
DISK_RESERVE = GIB
DISK_INTERVAL_SECONDS = 5
SAVE_INTERVAL_SECONDS = 1
URL_WAIT_SECONDS = 120
URL_POLL_SECONDS = 2
MAX_WARNINGS = 20
MAX_REQUEST_BYTES = 64 * 1024
COMPRESSIONS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
DEFLATE64 = 9

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")
MODULE = re.compile(r"[A-Za-z0-9_]{1,100}")
# Odoo names a file by its sha1, in a folder of its first two characters, three before Odoo 8. checklist has markers
FILESTORE = re.compile(r"filestore/(?:(?!checklist/)[^/]+/)?(?P<checklist>checklist/)?(?P<folder>[0-9a-f]{2,3})/(?P<hash>[0-9a-f]{40})")
# What a dump of another server says that changes nothing here: owners, its roles, what Odoo made already, and its
# rights to Postgres' own functions, which a dump of a hosted Postgres such as Cloud SQL grants
HARMLESS = re.compile(
    r'role ".*" does not exist|must be owner of|must be able to SET ROLE|schema "public" already exists|'
    r'extension ".*" already exists|unrecognized configuration parameter|invalid command \\(un)?restrict|'
    r"permission denied for function pg_"
)
NOT_ZIP = [
    (b"7z\xbc\xaf\x27\x1c", "a 7z archive"),
    (b"Rar!", "a RAR archive"),
    (b"\x1f\x8b", "a gzip file"),
    (b"PGDMP", "a binary pg_dump file"),
]


class Refused(Exception):
    """A request this script does not take, as one line for the caller"""


class LoadError(Exception):
    """Why a load stopped, in words for the person who imports"""


def timestamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(*values):
    print(timestamp(), *values, file=sys.stderr, flush=True)


# A signed link is a password to the customer's whole database
def redact(text):
    return re.sub(r"https?://\S+", "<link>", text)


def gigabytes(value):
    return f"{value / GIB:.1f} GB"


def read_json(path):
    try:
        with open(path) as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def write_json(path, data):
    temporary = f"{path}.{os.getpid()}.tmp"
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        json.dump(data, file)
    os.replace(temporary, path)


def remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def odoo_series(version):
    """19.0.1.3 is 19.0, saas~18.3.1.0 is saas~18.3. None for anything else"""
    match = re.match(r"(saas~)?(\d+)\.(\d+)", version or "")
    return f"{match[1] or ''}{match[2]}.{match[3]}" if match else None


class Deployment:
    """Where the container keeps things, from its variables. Tests give their own"""

    def __init__(self, env):
        self.env = env
        self.data = env.get("ALIXEA_DATA", "/var/lib/odoo")
        self.extra_addons = env.get("ALIXEA_EXTRA_ADDONS", "/mnt/extra-addons")
        self.database = env.get("DATABASE", "")
        self.version = env.get("ODOO_VERSION", "")
        self.stage = env.get("STAGE", "")
        self.code = [entry for entry in env.get("PYTHONPATH", "").split(os.pathsep) if entry]
        self.state_dir = os.path.join(self.data, "import-backup")
        self.side = f"{self.database}{SIDE_SUFFIX}"

    def path(self, name):
        return os.path.join(self.state_dir, name)

    def filestore(self, database):
        return os.path.join(self.data, "filestore", database)

    def free_bytes(self):
        return shutil.disk_usage(self.data).free

    # In staging and production the folder is the build of a commit, mounted read-only
    def can_write_addons(self):
        return self.stage == "development" and os.access(self.extra_addons, os.W_OK)

    def modules(self):
        """The module names Odoo finds: on addons_path, which init.sh sets for this start, in Odoo's own code, and
        the apps downloaded into the data folder"""
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(os.path.join(self.data, "etc-odoo", "odoo.conf"))
        paths = parser.get("options", "addons_path", fallback="").split(",")
        paths += [os.path.join(entry, *parts) for entry in self.code for parts in (("odoo", "addons"), ("addons",))]
        paths.append(os.path.join(self.data, "addons", self.version))
        names = set()
        for path in paths:
            try:
                entries = list(os.scandir(path.strip()))
            except OSError:
                continue
            for entry in entries:
                if MODULE.fullmatch(entry.name) and os.path.isfile(os.path.join(entry.path, "__manifest__.py")):
                    names.add(entry.name)
        return names


class Postgres:
    """The deployment's Postgres, as Odoo's role, or as the superuser where only it may (pgvector)"""

    def __init__(self, env):
        self.env = env
        self.has_admin = bool(env.get("POSTGRES_USER") and env.get("POSTGRES_PASSWORD"))

    def query(self, sql, params=(), database="postgres", admin=False):
        import psycopg2

        user, password = (self.env["POSTGRES_USER"], self.env["POSTGRES_PASSWORD"]) if admin else (self.env["USER"], self.env["PASSWORD"])
        connection = psycopg2.connect(
            dbname=database, user=user, password=password, host=self.env["HOST"], port=self.env["PORT"], connect_timeout=10
        )
        connection.autocommit = True
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchall() if cursor.description else []
        finally:
            connection.close()

    def psql(self, database):
        command = ["psql", "-X", "-q", "-h", self.env["HOST"], "-p", self.env["PORT"], "-U", self.env["USER"], "-d", database, "-f", "-"]
        env = {**os.environ, "PGPASSWORD": self.env["PASSWORD"], "PGCONNECT_TIMEOUT": "10", "PGOPTIONS": "-c client_min_messages=warning"}
        return command, env


#
# Reading the zip where the platform uploaded it
#


class Link:
    """The uploaded file's url, which the platform renews in request.json while the worker reads"""

    def __init__(self, path):
        self.path = path
        self.mtime = None
        self.url = None

    def get(self):
        mtime = os.stat(self.path).st_mtime_ns
        if mtime != self.mtime:
            self.url = read_json(self.path)["url"]
            self.mtime = mtime
        return self.url


class RemoteFile:
    """The uploaded zip as a file zipfile can read: Range requests on one connection, with read-ahead"""

    def __init__(self, link):
        self.link = link
        self.connection = None
        self.connection_key = None
        self.position = 0
        self.buffer = b""
        self.buffer_start = 0
        headers, _ = self._fetch(0, 0)
        self.size = int(headers.get("Content-Range", "/0").rsplit("/", 1)[1])

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        base = {0: 0, 1: self.position, 2: self.size}[whence]
        self.position = max(0, base + offset)
        return self.position

    def read(self, size=-1):
        end = self.size if size is None or size < 0 else min(self.size, self.position + size)
        if end <= self.position:
            return b""
        if not (self.buffer_start <= self.position and end <= self.buffer_start + len(self.buffer)):
            stop = min(self.size, max(end, self.position + READ_AHEAD))
            _, self.buffer = self._fetch(self.position, stop - 1)
            self.buffer_start = self.position
        data = self.buffer[self.position - self.buffer_start : end - self.buffer_start]
        self.position += len(data)
        return data

    def close(self):
        if self.connection:
            self.connection.close()
        self.connection = None

    def _request(self, url, start, end):
        parts = urllib.parse.urlsplit(url)
        key = (parts.scheme, parts.netloc)
        if self.connection is None or self.connection_key != key:
            self.close()
            kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            self.connection = kind(parts.netloc, timeout=60)
            self.connection_key = key
        self.connection.request("GET", f"{parts.path}?{parts.query}" if parts.query else parts.path, headers={"Range": f"bytes={start}-{end}"})
        response = self.connection.getresponse()
        return response.status, response.headers, response.read()

    # S3 answers 403 once the link has expired. The platform writes a new one within seconds
    def _new_url(self, old):
        time_end = time.monotonic() + URL_WAIT_SECONDS
        while time.monotonic() < time_end:
            time.sleep(URL_POLL_SECONDS)
            if self.link.get() != old:
                return self.link.get()
        return None

    def _fetch(self, start, end):
        url = self.link.get()
        delay = 1
        for attempt in range(10):
            try:
                status, headers, body = self._request(url, start, end)
            except (OSError, http.client.HTTPException) as error:
                log("download", "attempt", attempt, type(error).__name__)
                self.close()
                status, headers, body = None, None, b""
            if status == 206 and len(body) == end - start + 1:
                return headers, body
            if status == 403:
                url = self._new_url(url)
                if not url:
                    raise LoadError("The link to the uploaded file expired and no new one came. Run the import again.")
                continue
            if status == 404:
                raise LoadError("The uploaded file is gone. Upload it again.")
            if status == 416:
                raise LoadError("The uploaded file is empty.")
            if status is not None and status != 206 and status != 429 and status < 500:
                raise LoadError(f"The uploaded file could not be read (HTTP {status}).")
            time.sleep(delay)
            delay = min(delay * 2, 30)
            url = self.link.get()
        raise LoadError("The uploaded file could not be read. Run the import again.")


def open_archive(remote):
    try:
        return zipfile.ZipFile(remote)
    except zipfile.BadZipFile:
        remote.seek(0)
        start = remote.read(8)
    kind = next((name for magic, name in NOT_ZIP if start.startswith(magic)), None)
    if kind == "a binary pg_dump file":
        raise LoadError("The file is a binary pg_dump file. Make a backup in Odoo's zip format, then import again.")
    if kind:
        raise LoadError(f"The file is {kind}, not a zip. Unpack it, make a zip of the .sql file and the filestore folder, then import again.")
    raise LoadError("The file is not a zip.")


class Plan:
    """What the zip holds, and what of it the load uses"""

    def __init__(self):
        self.sql = None
        self.manifest = None
        self.files = []
        self.modules = {}
        self.notes = []


def _is_link(info):
    return (info.external_attr >> 16) & 0o170000 == 0o120000


def plan_members(infos):
    """One .sql at the top (any name), filestore/, manifest.json and module folders anywhere. The whole backup may sit in
    one folder. Paths that leave the folder, links and anything else are left out and named in a note"""
    infos = [info for info in infos if not info.filename.startswith("__MACOSX/") and info.filename.rsplit("/", 1)[-1] != ".DS_Store"]
    if any(info.flag_bits & 0x1 for info in infos):
        raise LoadError("The zip has a password. Make a zip without one, then import again.")

    names = [info.filename for info in infos]
    tops = {name.split("/", 1)[0] for name in names}
    root = f"{tops.pop()}/" if len(tops) == 1 and all("/" in name for name in names) else ""

    plan = Plan()
    sql = []
    ignored = []
    others = []
    for info in infos:
        relative = info.filename[len(root) :]
        if info.is_dir() or not relative:
            continue
        parts = relative.split("/")
        if "\\" in relative or any(part in ("", ".", "..") for part in parts) or _is_link(info):
            ignored.append(info.filename)
        elif len(parts) == 1 and relative.lower().endswith(".sql"):
            sql.append(info)
        elif relative == "manifest.json":
            plan.manifest = info
        elif parts[0] == "filestore":
            match = FILESTORE.fullmatch(relative)
            if not match or not match["hash"].startswith(match["folder"]):
                ignored.append(info.filename)
            elif not match["checklist"]:
                plan.files.append((f"{match['folder']}/{match['hash']}", info))
        else:
            others.append((parts, info))

    if not sql:
        raise LoadError("The zip has no .sql file at its top. A backup from Odoo has dump.sql there.")
    if len(sql) > 1:
        raise LoadError(f"The zip has more than one .sql file at its top: {', '.join(info.filename for info in sql[:5])}.")
    plan.sql = sql[0]

    folders = {"/".join(parts[:-1]) for parts, _ in others if len(parts) > 1 and parts[-1] == "__manifest__.py"}
    # A module inside another module is part of it
    owners = {}
    for folder in sorted(folders):
        if any(folder.startswith(f"{other}/") for other in folders):
            continue
        name = folder.rsplit("/", 1)[-1]
        if not MODULE.fullmatch(name):
            plan.notes.append(f"The folder {folder} has a name Odoo cannot load, so it was left out.")
        elif name in plan.modules:
            plan.notes.append(f"Module {name} is in the backup twice. The copy in {folder} was left out.")
        else:
            plan.modules[name] = []
            owners[folder] = name
    for parts, info in others:
        owner = next(("/".join(parts[:depth]) for depth in range(len(parts) - 1, 0, -1) if "/".join(parts[:depth]) in owners), None)
        if owner is None:
            ignored.append(info.filename)
        elif "__pycache__" not in parts:
            plan.modules[owners[owner]].append(("/".join(parts[len(owner.split("/")) :]), info))

    used = [plan.sql, *([plan.manifest] if plan.manifest else []), *(info for _, info in plan.files)]
    used += [info for files in plan.modules.values() for _, info in files]
    if any(info.compress_type == DEFLATE64 for info in used):
        raise LoadError("The zip uses Deflate64, which Windows makes for large files. Make the zip with another tool, such as 7-Zip, then import again.")
    if any(info.compress_type not in COMPRESSIONS for info in used):
        raise LoadError("The zip uses a compression this import cannot read. Make it with plain Deflate, then import again.")

    if ignored:
        plan.notes.append(f"{len(ignored)} other files in the backup were left out, such as {', '.join(ignored[:3])}.")
    return plan


def manifest_series(archive, info):
    """The Odoo version in manifest.json, which Odoo's own backups have. None when there is none to read"""
    if info is None or info.file_size > MIB:
        return None
    try:
        manifest = json.loads(archive.read(info))
    except (ValueError, zipfile.BadZipFile):
        return None
    if not isinstance(manifest, dict):
        return None
    return odoo_series(str(manifest.get("major_version") or manifest.get("version") or ""))


def version_message(series, ours):
    return f"This backup is from Odoo {series}, and this deployment runs Odoo {ours}. Import a backup of Odoo {ours}."


#
# The database
#


ROWS_START = re.compile(rb"\n(COPY |INSERT INTO )")


def read_header(member):
    """The dump up to its first rows, which holds the tables it makes, and where the rows start"""
    header = bytearray()
    while len(header) < HEADER_LIMIT:
        chunk = member.read(CHUNK)
        if not chunk:
            break
        header += chunk
        match = ROWS_START.search(header, max(0, len(header) - len(chunk) - 16))
        if match:
            return bytes(header), match.start()
    return bytes(header), len(header)


def check_sql_header(header, server_major):
    """Refuses what is not a plain dump of one Odoo database that this Postgres can load"""
    if header.startswith(b"PGDMP"):
        raise LoadError("The .sql file is a binary pg_dump file. Make a backup in Odoo's zip format, then import again.")
    text = header.decode("utf-8", "replace")
    if re.search(r"^-- (MySQL|MariaDB) dump|ENGINE=InnoDB", text, re.MULTILINE):
        raise LoadError("The .sql file is a MySQL dump. Odoo runs on PostgreSQL.")
    # \connect would carry on in another database of this deployment, the live one too
    if re.search(r"^\\(connect|c)\b|^(CREATE|DROP|ALTER) (DATABASE|ROLE)\b", text, re.MULTILINE):
        raise LoadError(
            "The .sql file makes databases or roles, as pg_dumpall and pg_dump --create do. Dump the one database without --create, then import again."
        )
    match = re.search(r"^-- Dumped from database version (\d+)", text, re.MULTILINE)
    if match and int(match[1]) > server_major:
        raise LoadError(f"The .sql file is from PostgreSQL {match[1]}, newer than this deployment's {server_major}.")
    if not re.search(r'^CREATE TABLE (public\.)?"?ir_module_module"? \(', text, re.MULTILINE):
        raise LoadError("The .sql file is not a dump of an Odoo database: it makes no ir_module_module table.")


class SqlErrors:
    """psql's errors while it loads: how many, and the first of them, leaving out the harmless ones"""

    def __init__(self):
        self.count = 0
        self.first = []
        self.last = ""

    def read(self, stream):
        for raw in stream:
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            self.last = line
            if not re.search(r"ERROR:|FATAL:|invalid command", line) or HARMLESS.search(line):
                continue
            self.count += 1
            if len(self.first) < 5:
                self.first.append(re.sub(r"^psql:[^:]*:(\d+): ", r"line \1: ", line)[:300])


class DiskGuard:
    """Stops the load before the disk is full: Postgres serves the live database from the same disk"""

    def __init__(self, deployment):
        self.deployment = deployment
        self.time_next = 0

    def check(self):
        if time.monotonic() < self.time_next:
            return
        self.time_next = time.monotonic() + DISK_INTERVAL_SECONDS
        if self.deployment.free_bytes() < DISK_RESERVE:
            raise LoadError("The disk is almost full, so the import stopped and removed what it had loaded. Make the disk larger, then import again.")


def drop_side(deployment, postgres):
    rows = postgres.query("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = %s", (deployment.side,))
    if not rows:
        return
    if rows[0][0] != MARK:
        raise LoadError(f"A database named {deployment.side} is in the way, and the import did not make it. Remove it, then import again.")
    postgres.query(f'DROP DATABASE "{deployment.side}" WITH (FORCE)')


def create_side(deployment, postgres):
    drop_side(deployment, postgres)
    postgres.query(f'CREATE DATABASE "{deployment.side}"')
    postgres.query(f"COMMENT ON DATABASE \"{deployment.side}\" IS '{MARK}'")
    # Odoo's AI apps keep vectors, and only the superuser may turn pgvector on. init.sh does the same for its databases
    if postgres.has_admin:
        try:
            postgres.query(
                "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN CREATE EXTENSION IF NOT EXISTS vector; END IF; END $$",
                database=deployment.side,
                admin=True,
            )
        except Exception as error:
            log("pgvector not turned on", error)


def load_database(archive, info, deployment, postgres, progress, guard):
    row = progress.row("database")
    row.update(status="running", total=info.file_size)
    progress.save(now=True)

    with archive.open(info) as member:
        header, rows_start = read_header(member)
        server_major = int(postgres.query("SHOW server_version_num")[0][0]) // 10000
        check_sql_header(header[:rows_start], server_major)
        create_side(deployment, postgres)

        command, env = postgres.psql(deployment.side)
        errors = SqlErrors()
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
        reader = threading.Thread(target=errors.read, args=(process.stderr,), daemon=True)
        reader.start()
        try:
            chunk = header
            while chunk:
                process.stdin.write(chunk)
                row["done"] += len(chunk)
                guard.check()
                progress.save()
                chunk = member.read(CHUNK)
            process.stdin.close()
        except BrokenPipeError:
            pass
        except BaseException:
            process.kill()
            process.wait()
            raise
    code = process.wait()
    reader.join()
    process.stderr.close()

    if code != 0:
        raise LoadError(f"The database could not be loaded: {errors.last or f'psql ended with {code}'}")
    if errors.count:
        progress.data["hasErrors"] = True
        progress.warn(f"The database load had {errors.count} errors. The first: {' | '.join(errors.first)}")
    row["status"] = "done"
    progress.save(now=True)


def check_database(deployment, postgres, available, from_backup):
    """The loaded database's installed modules, once it is Odoo of this version and the deployment has every module"""
    try:
        base = postgres.query("SELECT latest_version FROM ir_module_module WHERE name = 'base'", database=deployment.side)
        # An imported module lives in the database only, as Studio's studio_customization. Odoo looks for no code
        # of one either. The column is base_import_module's, so a database may lack it
        rows = postgres.query(
            "SELECT name FROM ir_module_module AS module WHERE state IN ('installed', 'to upgrade', 'to remove') "
            "AND coalesce(to_jsonb(module) ->> 'imported', 'false') <> 'true'",
            database=deployment.side,
        )
    except Exception as error:
        reason = (str(error).splitlines() or [type(error).__name__])[0]
        raise LoadError(f"The loaded database is not an Odoo database: {reason}") from None

    series = odoo_series(base[0][0]) if base else None
    if not series:
        raise LoadError("The loaded database has no Odoo base module.")
    if series != deployment.version:
        raise LoadError(version_message(series, deployment.version))

    installed = {name for (name,) in rows}
    missing = sorted(installed - available - from_backup)
    if missing:
        more = f" and {len(missing) - 15} more" if len(missing) > 15 else ""
        raise LoadError(
            f"These modules are installed in the backup and missing on this deployment: {', '.join(missing[:15])}{more}. "
            "Add them to the project or turn on the module set that has them, then import again."
        )
    return installed


#
# The files and the modules
#


def write_member(archive, info, destination, on_chunk):
    with archive.open(info) as member, open(destination, "wb") as file:
        while chunk := member.read(CHUNK):
            file.write(chunk)
            on_chunk(len(chunk))


def write_files(archive, files, deployment, progress, guard):
    row = progress.row("files")
    target = deployment.filestore(deployment.side)
    shutil.rmtree(target, ignore_errors=True)
    if not files:
        row.update(status="skipped", note="None in the backup")
        progress.warn("The backup has no filestore folder, so attachments and images will be missing.")
        return

    row.update(status="running", total=sum(info.file_size for _, info in files), note=f"{len(files)} files")
    folders = set()
    failed = []
    # In the order they are in the zip, so the reads go forward
    for path, info in sorted(files, key=lambda item: item[1].header_offset):
        folder = os.path.join(target, os.path.dirname(path))
        if folder not in folders:
            os.makedirs(folder, exist_ok=True)
            folders.add(folder)
        done_before = row["done"]

        def add(size):
            row["done"] += size
            guard.check()
            progress.save()

        try:
            write_member(archive, info, os.path.join(target, path), add)
        except zipfile.BadZipFile:
            remove(os.path.join(target, path))
            row["done"] = done_before + info.file_size
            row["failed"] += 1
            failed.append(path)
    if failed:
        progress.data["hasErrors"] = True
        progress.warn(f"{len(failed)} files of the filestore were damaged in the zip and left out, such as {', '.join(failed[:3])}.")
    row["status"] = "done"
    progress.save(now=True)


def write_modules(archive, modules, deployment, progress, is_wanted, installed, available):
    """The modules the database has installed and the deployment lacks, each written whole or not at all"""
    row = progress.row("addons")
    wanted = sorted(name for name in modules if name in installed and name not in available)
    if not modules:
        row.update(status="skipped", note="None in the backup")
    elif not is_wanted:
        row.update(status="skipped", note="Not chosen")
    elif not wanted:
        row.update(status="skipped", note="The deployment has them all")
    if row["status"] == "skipped":
        progress.save(now=True)
        return

    row.update(status="running", total=len(wanted))
    for name in wanted:
        final = os.path.join(deployment.extra_addons, name)
        if os.path.lexists(final):
            progress.warn(f"The folder {name} exists in the repository, so the backup's module {name} was left out.")
            continue
        temporary = os.path.join(deployment.extra_addons, f".{name}.alixea-import")
        shutil.rmtree(temporary, ignore_errors=True)
        for path, info in sorted(modules[name], key=lambda item: item[1].header_offset):
            destination = os.path.join(temporary, path)
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            write_member(archive, info, destination, lambda size: None)
        os.rename(temporary, final)
        row["done"] += 1
        progress.save()
    row.update(status="done", note=f"{len(wanted)} written to the repository folder")
    progress.save(now=True)


#
# The worker
#


class Progress:
    """The import's state in state.json, as the platform's import progress has it, and what only this script reads"""

    def __init__(self, deployment):
        self.path = deployment.path("state.json")
        self.data = read_json(self.path)
        self.time_next = 0

    def row(self, entity):
        return next(row for row in self.data["state"]["entities"] if row["entity"] == entity)

    def warn(self, text):
        warnings = self.data["state"]["warnings"]
        if len(warnings) < MAX_WARNINGS:
            warnings.append(text[:500])

    def save(self, now=False):
        if not now and time.monotonic() < self.time_next:
            return
        self.time_next = time.monotonic() + SAVE_INTERVAL_SECONDS
        self.data["state"]["time"] = timestamp()
        write_json(self.path, self.data)

    def fail(self, message):
        state = self.data["state"]
        for row in state["entities"]:
            if row["status"] == "running":
                row["status"] = "failed"
        state.update(status="failed", message=message[:1000])
        self.data["phase"] = "ended"
        self.save(now=True)


def new_row(entity, unit=None):
    row = {"entity": entity, "target": "odoo", "status": "waiting", "total": None, "done": 0, "created": 0, "updated": 0, "failed": 0}
    return {**row, "unit": unit} if unit else row


def initial_state(import_id, options):
    rows = [new_row("database", "bytes"), new_row("files", "bytes"), new_row("addons"), new_row("switch")]
    return {
        "importID": import_id,
        "phase": "running",
        "options": options,
        "hasErrors": False,
        "timeSwitch": None,
        "state": {"status": "running", "entities": rows, "warnings": [], "time": timestamp()},
    }


def clean_up(deployment, postgres):
    """Removes what a load made, never the live database or its files"""
    remove(deployment.path("switch"))
    try:
        drop_side(deployment, postgres)
    except Exception as error:
        log("side database not removed", redact(str(error)))
    shutil.rmtree(deployment.filestore(deployment.side), ignore_errors=True)
    if os.access(deployment.extra_addons, os.W_OK):
        for name in os.listdir(deployment.extra_addons):
            if name.startswith(".") and name.endswith(".alixea-import"):
                shutil.rmtree(os.path.join(deployment.extra_addons, name), ignore_errors=True)


def load(deployment, postgres, request, progress):
    options = request["options"]
    guard = DiskGuard(deployment)
    remote = RemoteFile(Link(deployment.path("request.json")))
    try:
        with open_archive(remote) as archive:
            load_archive(archive, deployment, postgres, options, progress, guard)
    finally:
        remote.close()

    with open(deployment.path("switch"), "w") as mark:
        mark.write(f"importID={request['importID']}\nneutralize={'true' if options['neutralize'] else 'false'}\n")
    progress.data.update(phase="switch", timeSwitch=timestamp())
    progress.row("switch").update(status="running", note="Waiting for Odoo to restart")
    progress.save(now=True)


def load_archive(archive, deployment, postgres, options, progress, guard):
    plan = plan_members(archive.infolist())
    for note in plan.notes:
        progress.warn(note)
    series = manifest_series(archive, plan.manifest)
    if series and series != deployment.version:
        raise LoadError(version_message(series, deployment.version))

    is_addons_wanted = options["addons"] and deployment.can_write_addons()
    files_bytes = sum(info.file_size for _, info in plan.files)
    modules_bytes = sum(info.file_size for files in plan.modules.values() for _, info in files) if is_addons_wanted else 0
    need = DATABASE_FACTOR * plan.sql.file_size + files_bytes + modules_bytes + DISK_MARGIN
    free = deployment.free_bytes()
    if free < need:
        raise LoadError(f"The disk has {gigabytes(free)} free, and this backup needs about {gigabytes(need)}. Make the disk larger, then import again.")

    # Both sizes from the start, so the share that is done does not fall back when the files begin
    progress.row("database").update(total=plan.sql.file_size)
    progress.row("files").update(total=files_bytes or None)
    available = deployment.modules()
    load_database(archive, plan.sql, deployment, postgres, progress, guard)
    installed = check_database(deployment, postgres, available, set(plan.modules) if is_addons_wanted else set())
    write_files(archive, plan.files, deployment, progress, guard)
    write_modules(archive, plan.modules, deployment, progress, is_addons_wanted, installed, available)


def work(deployment, postgres):
    progress = Progress(deployment)
    request = read_json(deployment.path("request.json"))
    log("load", request["importID"], "options", json.dumps(request["options"]))
    try:
        load(deployment, postgres, request, progress)
        log("loaded, waiting for the switch")
    except Exception as error:
        if isinstance(error, LoadError):
            message = str(error)
        else:
            log(redact(traceback.format_exc()))
            message = f"The import stopped: {redact(str(error)) or type(error).__name__}"
        log("failed", message)
        clean_up(deployment, postgres)
        progress.fail(message)
    finally:
        remove(deployment.path("request.json"))


#
# The commands
#


def checked_request(request):
    if not isinstance(request, dict) or not UUID.fullmatch(str(request.get("importID", ""))):
        raise Refused("the request needs an importID")
    return request["importID"]


def checked_url(url):
    # http only to this container, for a check by hand
    if not isinstance(url, str) or len(url) > 8000 or not re.match(r"https://|http://127\.0\.0\.1[:/]", url):
        raise Refused("the url must start with https://")
    return url


def worker_alive(deployment):
    """The worker holds worker.lock for as long as it lives, so a pid that was reused never counts"""
    descriptor = os.open(deployment.path("worker.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def stop_worker(deployment):
    for sign, wait_seconds in ((signal.SIGTERM, 15), (signal.SIGKILL, 5)):
        if not worker_alive(deployment):
            return
        try:
            with open(deployment.path("worker.pid")) as pid_file:
                # psql is in the worker's group
                os.killpg(int(pid_file.read()), sign)
        except (OSError, ValueError):
            return
        for _ in range(wait_seconds * 5):
            if not worker_alive(deployment):
                return
            time.sleep(0.2)


def check(deployment):
    return {
        "version": deployment.version,
        "freeBytes": deployment.free_bytes(),
        "modules": sorted(deployment.modules()),
        "canWriteAddons": deployment.can_write_addons(),
    }


def start(deployment, postgres, request):
    import_id = checked_request(request)
    url = checked_url(request.get("url"))
    options = request.get("options") if isinstance(request.get("options"), dict) else {}
    options = {"addons": options.get("addons") is True, "neutralize": options.get("neutralize") is True}
    os.makedirs(deployment.state_dir, mode=0o700, exist_ok=True)

    data = read_json(deployment.path("state.json"))
    if data and data.get("importID") == import_id:
        return {"status": "ok"}

    lock = os.open(deployment.path("worker.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refused("an earlier import is still loading") from None
    # One that nobody ended, such as one whose cancel never reached this container
    if data and data.get("phase") in ("running", "switch"):
        clean_up(deployment, postgres)

    write_json(deployment.path("request.json"), {"importID": import_id, "url": url, "options": options})
    write_json(deployment.path("state.json"), initial_state(import_id, options))
    # The worker gets the lock and keeps it after this process is gone
    with open(deployment.path("worker.log"), "w") as worker_log:
        worker = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "worker"],
            pass_fds=(lock,),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=worker_log,
            stderr=subprocess.STDOUT,
            cwd=deployment.state_dir,
        )
    with open(deployment.path("worker.pid"), "w") as pid_file:
        pid_file.write(str(worker.pid))
    return {"status": "ok"}


def status(deployment, request):
    import_id = checked_request(request)
    data = read_json(deployment.path("state.json"))
    if not data or data.get("importID") != import_id:
        return {"phase": "none"}

    if data["phase"] == "running":
        current = read_json(deployment.path("request.json"))
        if request.get("url") and current and current.get("importID") == import_id:
            write_json(deployment.path("request.json"), {**current, "url": checked_url(request["url"])})
        # The worker writes its last state before it lets go of the lock
        if not worker_alive(deployment):
            data = read_json(deployment.path("state.json")) or data
        if data["phase"] == "running" and not worker_alive(deployment):
            data["phase"] = "ended"
            data["state"].update(status="failed", message="The import stopped unexpectedly, perhaps because Odoo restarted. Run it again.")
    return {"phase": data["phase"], "state": data["state"], "timeSwitch": data.get("timeSwitch")}


def cancel(deployment, postgres, request):
    import_id = checked_request(request)
    data = read_json(deployment.path("state.json"))
    if not data or data.get("importID") != import_id:
        return {"status": "ok"}

    stop_worker(deployment)
    data = read_json(deployment.path("state.json")) or data
    if data["phase"] in ("running", "switch"):
        clean_up(deployment, postgres)
        data["phase"] = "ended"
        data["state"].update(status="cancelled", time=timestamp())
        write_json(deployment.path("state.json"), data)
    remove(deployment.path("request.json"))
    return {"status": "ok"}


def ended(deployment, outcome, reason):
    """init.sh, after it switched to the loaded database or could not"""
    remove(deployment.path("switch"))
    remove(deployment.path("request.json"))
    data = read_json(deployment.path("state.json"))
    if not data or data["phase"] == "ended":
        return

    state = data["state"]
    switch = next(row for row in state["entities"] if row["entity"] == "switch")
    if outcome == "done":
        state["status"] = "partial" if data.get("hasErrors") else "done"
        switch["status"] = "done"
        switch.pop("note", None)
    else:
        state.update(status="failed", message=(reason or "Odoo could not switch to the imported database.")[:1000])
        for row in state["entities"]:
            if row["status"] == "running" or row is switch:
                row["status"] = "failed"
    data["phase"] = "ended"
    state["time"] = timestamp()
    write_json(deployment.path("state.json"), data)


def main(argv):
    action = argv[1] if len(argv) > 1 else ""
    deployment = Deployment(os.environ)
    postgres = Postgres(os.environ)
    try:
        # init.sh, which has no DATABASE
        if action == "ended" and len(argv) > 2 and argv[2] in ("done", "failed"):
            ended(deployment, argv[2], " ".join(argv[3:]))
            return 0
        if action != "check" and not NAME.fullmatch(deployment.database):
            raise Refused("DATABASE must be the name of the live database")
        if action == "worker":
            work(deployment, postgres)
            return 0
        if action == "check":
            answer = check(deployment)
        elif action in ("start", "status", "cancel"):
            try:
                request = json.loads(sys.stdin.read(MAX_REQUEST_BYTES) or "{}")
            except ValueError:
                raise Refused("the request is not JSON") from None
            if action == "start":
                answer = start(deployment, postgres, request)
            elif action == "status":
                answer = status(deployment, request)
            else:
                answer = cancel(deployment, postgres, request)
        else:
            raise Refused("usage: import_backup.py check | start | status | cancel | ended done|failed [reason]")
    except Refused as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
