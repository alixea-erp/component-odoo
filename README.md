<img alt="icon" src=".alixea/icon.svg" width="32">

# Odoo component for Alixea

Runs the official [odoo](https://hub.docker.com/_/odoo) Docker image. The component version is the Odoo series:
`18.0`, `19.0` or `20.0`.

It needs PostgreSQL, which comes as an add-on (`alixea-erp/addon-postgres`).

## Login

Log in as `admin`. The password is under **Admin login** in the deployment's **Setup** tab. It is set when the database
is created, so change it in Odoo afterwards.

Odoo's database manager (`/web/database/manager`) is off: `odoo.conf` has `list_db = False`. A backup of another Odoo
comes in through the deployment's **Import** tab. Set `list_db = True` in `/var/lib/odoo/etc-odoo/odoo.conf` to turn
the page on again. Its master password is `INITIAL_ADMIN_PASSWORD`.

## First start

An init container runs `/init.sh` from the image before Odoo starts. On the first start it:

1. Creates the Odoo database role.
2. Writes a default `odoo.conf` to the disk.
3. Creates the database, sets the `admin` password and installs the checked module sets. The agent's `mcp_server` and
   the console's `alixea_console_login` are installed in the same run when they are switched on, which saves an Odoo
   start for each.
4. Copies the running code to the disk. A failed update goes back to this copy.

## Module sets and updates

The **Modules** settings list the module sets: Alixea Generic, Alixea Finance, Odoo Enterprise and OCA. Each set is
a private repository. The platform fetches the chosen version and mounts it at `/mnt/addons/<set>`.

Alixea Generic and Alixea Finance are on in a new deployment. Their modules appear under Apps.

A set can be turned off only while none of its modules are installed in Odoo, and only while the deployment and
Odoo are running: Odoo is asked what is installed. Uninstall the set's modules in Odoo first. Uninstalling a module
deletes its data.

Odoo Enterprise and OCA modules cannot be on together. Turn one off before turning the other on. The OCA set
installs nothing by itself: its modules appear under Apps.

**Update automatically** decides how the deployment follows new versions:

- **On:** every night it moves to the latest module sets and the latest Odoo image.
- **Off:** it stays on what it has.
- **Switched on:** it updates with that save.

An update restarts Odoo. The init container copies the database, upgrades the modules whose files changed and
records the new version. Versions only move forward.

A major upgrade such as `18.0` to `19.0` is not automatic, and changing the series in `alixea.yaml` does not do it.
That update fails and Odoo does not start until the series is changed back. The database is put back as it was.

## Your own modules

Your modules are the top-level folders of this folder of the project that have an `__manifest__.py`.

- **Development:** the folder is mounted at `/mnt/extra-addons`, and Odoo sees an edit at once. Upgrade a module
  you changed yourself, in Odoo's Apps or with `odoo -u <module>`.
- **Staging and production:** Odoo runs the commit the deployment is on, mounted read-only. Every push to the
  deployment's branch restarts Odoo. A push that changes an installed module's files upgrades that module, on a
  copy of the database. A push that changes none of your module files is a plain restart. To choose when, pin the
  deployment to a commit on its **Repository & Git** page.

A new module is not installed by itself: it appears under Apps. A Python package a module needs has to be in the
image, so ask for it. `initScript` and `preBuildScript` of `alixea.yaml` do nothing for this component.

If an upgrade fails, Odoo goes back to the commit and the database from before, as below. Push a fix, which is a
new attempt.

## When an update fails

The database is put back as it was, and Odoo starts on the previous versions. The deployment turns red with a notice
that names the module:

`Automatic update failed: module sale_custom. Odoo runs the previous versions.`

What to do:

- Fix the module or view that no longer fits the new code, then restart Odoo. In staging and production, push the fix.
- Or wait. A new version the next night is a new attempt. A restart with nothing changed is not.
- If the notice says the new code could not be copied, the disk is probably full. Free some space or resize the
  disk, then restart Odoo. That restart tries the update again.
- For a problem found days later, restore a restore point from before the update.

The whole output of the upgrade is in the log of the `odoo-init` container. The last one is also kept in
`/var/lib/odoo/update.log` until the next update.

The half-upgraded database is kept as `<database>__alixea_failed` until an update works.

The init script never drops the database Odoo uses. It only drops databases it made itself, named
`<database>__alixea_before`, `__alixea_new`, `__alixea_failed`, `__alixea_import` or `__alixea_replaced`. A database
you create is never touched.

A database you restore yourself is upgraded at the next start. If that upgrade fails, Odoo does not start, because
there is no older code to go back to.

## Storage

| Path                | Volume | What it holds                                                                                               |
| ------------------- | ------ | ----------------------------------------------------------------------------------------------------------- |
| `/var/lib/odoo`     | `data` | Filestore, sessions and the copy of the running code.                                                       |
| `/etc/odoo`         | `data` | `odoo.conf`. It survives restarts and image updates.                                                        |
| `/mnt/extra-addons` | `code` | Your own modules: this folder of the project. In staging and production the deployment's commit, read-only. |
| `/mnt/addons/<set>` | the VM | The checked module sets, read-only.                                                                         |
| `/home/odoo`        | `home` | Home directory of the `odoo` user.                                                                          |

A module repository cloned into a folder of `/mnt/extra-addons`, such as an OCA repository, is found too: the init
container puts every folder that holds modules on `addons_path`, ahead of the module sets. Restart Odoo after cloning
one. Its modules win over a set's modules of the same name.

The init container writes `addons_path` in `odoo.conf` at every start. Odoo's own code is in `/opt/odoo` in the
image.

## Settings

They are in the deployment's **Setup** tab, and reach the container as environment variables of the same name.

| Setting                                 | Variable                 | Description                                                                                                   |
| --------------------------------------- | ------------------------ | ------------------------------------------------------------------------------------------------------------- |
| Admin login, Password                   | `INITIAL_ADMIN_PASSWORD` | Password of `admin` and Odoo's master password.                                                               |
| Database, Database name                 | `DATABASE`               | Default `odoo`. With another name Odoo starts on that database.                                               |
| Database, Role                          | `USER`                   | PostgreSQL role Odoo uses. Default `odoo`.                                                                    |
| Database, Role password                 | `PASSWORD`               | Password of that role. Applied at every start.                                                                |
| Modules, Modules installed at the start | `INITIAL_MODULES`        | Comma-separated technical names, installed when the database is made. Read only, the platform sets it.        |
| Modules, Demo data at the start         | `INITIAL_DEMO`           | Odoo's demo data in the new database (19.0 and later, 18.0 always loads it). Read only, the platform sets it. |
| Prompt tab                              | `ALIXEA_AGENT_ENABLED`   | The AI agent's access to Odoo, see "The AI agent". Default on.                                                |
| Prompt tab, Access token                | `ODOO_AGENT_TOKEN`       | The agent's key. Applied at every start.                                                                      |
| Console login                           | `ODOO_LOGIN_ENABLED`     | The console opens Odoo logged in, see "Console login". Default on.                                            |
| Console login, Login secret             | `ODOO_LOGIN_SECRET`      | Signs the console's login links.                                                                              |

`HOST`, `PORT`, `POSTGRES_USER` and `POSTGRES_PASSWORD` come from the PostgreSQL add-on.

## AI in modules

A module can use AI through the Alixea AI proxy. It is paid with the credits of the deployment's account, and needs
no key of an AI provider. The container has two variables for it:

| Variable          | Description                                                                    |
| ----------------- | ------------------------------------------------------------------------------ |
| `ALIXEA_AI_URL`   | The proxy's address. Add the API the module speaks: `/anthropic` or `/openai`. |
| `ALIXEA_AI_TOKEN` | The key, sent as the provider's API key. A secret: never log it or return it.  |

```python
import os
import requests

response = requests.post(
    os.environ['ALIXEA_AI_URL'] + '/anthropic/v1/messages',
    headers={'x-api-key': os.environ['ALIXEA_AI_TOKEN'], 'anthropic-version': '2023-06-01'},
    json={'model': 'claude-haiku-5-5', 'max_tokens': 300, 'messages': [{'role': 'user', 'content': 'Hello'}]},
    timeout=60,
)
```

For OpenAI's API the address is `ALIXEA_AI_URL` + `/openai/v1/chat/completions`, with the token as `Authorization:
Bearer`. The proxy is on the deployment's private network and answers only with the token. A deployment made before
the variables existed gets them when its pending changes are applied.

## The AI agent

The deployment's AI chat works with Odoo's data through the `mcp_server` module of the Alixea Generic set, as `admin`.
It is on by default. The **Prompt tab** group in the **Setup** tab switches it.

- At every start the init container `agent-access` installs the module when it is missing and switches its server
  on. It gives `admin` an API key named "Alixea AI agent" that works only on `/mcp`. Its value is `ODOO_AGENT_TOKEN`,
  which the platform adds to the agent's requests. Switched off, only that key is removed.
- The agent may read, create and update the records of the business apps that are installed: contacts, products,
  sales, purchases, invoices and payments, stock, CRM and projects. It may read some settings, such as companies,
  currencies, taxes and stages. It never deletes and never calls a model's methods, so it cannot confirm an order or
  post an invoice.
- Each model is set up once, when it is first there. Change what the agent may do in Odoo under Settings, Technical,
  MCP, MCP Available Models (developer mode). A start keeps those changes.
- On Staging and Production the chat asks the user before every change. Reading runs without asking.
- Odoo 20 has no `mcp_server` yet, and an Odoo without the Alixea Generic set has none either. The agent has no Odoo
  tools there.
- To turn the Alixea Generic set off, switch the agent off, uninstall `mcp_server` in Odoo, then turn the set off.
  While the agent is on, a start installs the module again.

## Console login

The deployment's preview and prompt tab open Odoo logged in as `admin`, without a password. Anyone who can open the
deployment in the console gets in, as they can open its terminal. It is on by default. The **Console login** group in
the **Setup** tab switches it.

- At every start the init container `console-login` installs the `alixea_console_login` module of the Alixea Generic
  set when it is missing.
- The console asks the platform for a link to `/alixea/console-login`. Its token is signed with `ODOO_LOGIN_SECRET`,
  works once and lives 60 seconds. A token that fails goes to Odoo's login page.
- Switched off, the module stays installed and its route answers 404. The password login works as always.
- An Odoo without the Alixea Generic set has no such module. Its preview asks for the password.

## Imports

The deployment's **Import** tab brings data from another system into Odoo with Odoo's own import, as `admin`. It needs
no module.

- When a run starts, the platform runs `/import-access.sh grant` in the Odoo container. It gives `admin` an API key
  named "Alixea import" that works on Odoo's external API, and the run reaches Odoo at `http://app.<identifier>:8069`.
- The key is removed when the run ends or is cancelled, and stops working by itself after 25 hours.
- A new run replaces the key of the one before. Never give another key that name.

### Importing a backup

The Import tab also takes a backup of another Odoo of the same version: the zip Odoo's Backup makes, or a zip with
one `.sql` file (a plain `pg_dump`) and the `filestore` folder. The whole backup may sit in one folder of the zip.
The browser uploads it, and `/import_backup.py` in the Odoo container reads it from there by byte ranges, so the zip
never needs room on the deployment's disk.

1. It loads the SQL into a database of its own, `<database>__alixea_import`, with `psql` as Odoo's role, and the
   files into `/var/lib/odoo/filestore/<database>__alixea_import`. Errors about owners and roles of the other server
   are expected and left out. Other errors are shown with the result.
2. It stops, and removes what it loaded, when the backup is of another Odoo version, when a module the backup has
   installed is not on the deployment, or when the disk gets almost full. It needs about twice the size of the SQL
   file, plus the files, plus 2 GB free.
3. In development, and when asked, it writes the modules of the backup that the deployment lacks into the
   repository folder, each as a folder at its top, never over a folder that exists. Commit them, so a later import
   into staging or production finds them in the build.
4. It leaves the mark `/var/lib/odoo/import-backup/switch`. The live database is not touched until the next start
   of Odoo switches to the loaded one.

Its state and log are in `/var/lib/odoo/import-backup` (`state.json`, `worker.log`). A cancel stops the load and
removes the database and files it made, but not modules it already wrote to the repository folder.

The platform then restarts Odoo, and the init container switches to the backup before Odoo starts:

1. When neutralize was asked, it runs `odoo neutralize` on the loaded database before any Odoo opens it. Outgoing
   mail servers and scheduled jobs are switched off, and Odoo shows a banner.
2. It upgrades every module with the deployment's code and installs the checked module sets, as for a new database.
   Neutralized, it neutralizes again after that and gives the database a new id, as Odoo does for a copy.
   Odoo neutralizes only the modules installed at that moment, so a neutralized database is neutralized again
   whenever a start installs modules into it: a module set turned on, the AI agent's module, the console login's.
3. It renames the live database to `<database>__alixea_replaced` and its files to
   `/var/lib/odoo/filestore/<database>__alixea_replaced`. The loaded one takes the live name. Everybody is logged out.

If a step before the rename fails, the loaded database is dropped and Odoo starts with the database it had. The Import
tab names the module that failed, and the whole output is in `/var/lib/odoo/import-backup/upgrade.log`.

The users and passwords are those of the backup: the **Admin login** in the **Setup** tab does not apply to it. A
neutralized database cannot be made live again: import it once more without neutralize.

The replaced database is kept until the next import of a backup. To go back to it, connect as the PostgreSQL
superuser (`POSTGRES_USER`) in the Odoo container. Close the live database with `ALTER DATABASE ... ALLOW_CONNECTIONS
false`, end Odoo's sessions with `pg_terminate_backend`, rename it, and rename `<database>__alixea_replaced` to the
live name. Swap the two folders in `/var/lib/odoo/filestore` the same way, then restart Odoo. The start opens the live
database again. To free the space instead, drop `<database>__alixea_replaced` and delete its folder.

A backup is trusted like code: its SQL runs as Odoo's role in the Odoo container, and its modules run in Odoo. Import
only a backup you know.

## Start commands

Odoo runs as user `odoo` (`1000:1000`). Change the start command in `alixea.yaml` with
`containerCommands.developmentStart` or `containerCommands.productionStart`.

## Links

- [Odoo documentation](https://www.odoo.com/documentation/19.0/)
