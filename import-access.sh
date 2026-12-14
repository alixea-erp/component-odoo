#!/bin/bash
# Gives an import of the platform its own API key for admin, and takes it away. The platform runs it in the running
# Odoo container (import.access in alixea.yaml), where the database's variables have the names Odoo's image reads.
#   grant   reads the key from stdin, replaces any earlier import key with it and answers {"db", "uid", "version"}
#   revoke  removes the import key
# NOTE! Its own file and not "init.sh import": an image from before this has no such file, and its init.sh would run
# the whole start for an argument it does not know
set -eu
# The program is an argument, so stdin stays the caller's
PROGRAM=$(
  cat <<'PYEOF'
import json
import os
import re
import sys

import psycopg2
from passlib.context import CryptContext

KEY_NAME = "Alixea import"
# A run ends within a day, and a key a revoke never reached stops working by itself
LIFETIME = "25 hours"

action = os.environ["ACTION"]
if action not in ("grant", "revoke"):
    sys.exit("usage: import-access.sh grant|revoke")

connection = psycopg2.connect(
    dbname=os.environ["DATABASE"],
    user=os.environ["USER"],
    password=os.environ["PASSWORD"],
    host=os.environ["HOST"],
    port=os.environ["PORT"],
)
cursor = connection.cursor()
cursor.execute("DELETE FROM res_users_apikeys WHERE name = %s", (KEY_NAME,))

if action == "grant":
    key = sys.stdin.readline().strip()
    if not re.fullmatch(r"[0-9a-f]{32,128}", key):
        sys.exit("the key on stdin is not 32 to 128 hex characters")

    cursor.execute("SELECT res_id FROM ir_model_data WHERE module = 'base' AND name = 'user_admin'")
    admin_id = cursor.fetchone()[0]

    # As Odoo hashes API keys, and it finds one by its first 8 characters
    key_hash = CryptContext(["pbkdf2_sha512"], pbkdf2_sha512__rounds=6000).hash(key)
    cursor.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'res_users_apikeys' AND column_name = 'expiration_date'"
    )
    if cursor.fetchone():
        cursor.execute(
            "INSERT INTO res_users_apikeys (name, user_id, scope, key, index, expiration_date)"
            " VALUES (%s, %s, 'rpc', %s, %s, now() at time zone 'utc' + interval %s)",
            (KEY_NAME, admin_id, key_hash, key[:8], LIFETIME),
        )
    else:
        cursor.execute(
            "INSERT INTO res_users_apikeys (name, user_id, scope, key, index) VALUES (%s, %s, 'rpc', %s, %s)",
            (KEY_NAME, admin_id, key_hash, key[:8]),
        )

connection.commit()
connection.close()

if action == "grant":
    print(json.dumps({"db": os.environ["DATABASE"], "uid": admin_id, "version": os.environ.get("ODOO_VERSION", "")}))
PYEOF
)
ACTION=${1:-} PGCONNECT_TIMEOUT=5 exec python3 -c "$PROGRAM"
