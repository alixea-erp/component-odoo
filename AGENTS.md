## Skills

**First find out which Odoo runs: `odoo --version` in the Odoo container** (18.0,
19.0 or 20.0, the component version of the deployment). Odoo's skills below
describe Odoo 20.0, and parts of them are wrong for 18.0 and 19.0, e.g.
`security/ir.access.csv` (18.0 and 19.0 use `ir.model.access.csv` and
`ir.rule`), the default test tags and the Owl 3 hooks (18.0 and 19.0 run Owl 2).
Read the skill of that series, `.agents/skills/odoo-18/SKILL.md`, `odoo-19` or
`odoo-20`, before using them; where they disagree, it wins. Check any API you
are unsure of against the source in the Odoo container,
`/var/lib/odoo/code/current/odoo` (the code that runs).

The skills live in `.agents/skills/`. Agents that scan that directory (Codex,
OpenCode, Cursor, Copilot) list them when started in this folder. If yours does
not list them, read the matching `SKILL.md` before changing any addon file:

| Skill                                         | Read before touching                                                                                                             |
| --------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `.agents/skills/odoo-<series>/SKILL.md`       | any addon file, together with the skill below that covers it: `odoo-18`, `odoo-19` or `odoo-20`, by `odoo --version`             |
| `.agents/skills/odoo-guidelines/SKILL.md`     | anything in an addon outside `static/`: manifest, models, fields, controllers, XML views and data, reports, access rights, tests |
| `.agents/skills/odoo-web-guidelines/SKILL.md` | anything under an addon's `static/`: JavaScript, Owl templates, SCSS                                                             |
| `.agents/skills/odoo-security/SKILL.md`       | `sudo()`, raw SQL, `eval`, controllers, public or RPC-callable methods, access rights                                            |
| `.agents/skills/odoo-review/SKILL.md`         | reviewing a diff, PR or module                                                                                                   |
| `.agents/skills/odoo-scss-check/SKILL.md`     | any `.scss` file, or a stylesheet in a manifest's `assets`                                                                       |

**After changing SCSS, run
`python3 /mnt/extra-addons/.agents/skills/odoo-scss-check/check_scss.py` in the
Odoo container** (this folder is mounted there at `/mnt/extra-addons`). Odoo
compiles SCSS with libsass, which rejects parts of modern Sass and CSS syntax;
the error shows only in the browser, and it breaks the styling of the whole
bundle. The skill lists the constructs that fail.

`odoo-18`, `odoo-19`, `odoo-20` and `odoo-scss-check` are maintained with this
component. The other four are Odoo's own, copied unchanged from `skills/` on the
`20.0` branch of Odoo's repository; never edit them, put corrections in the
skill of the series. To update them, copy the four folders again from that
branch and check each series' skill against what changed. Odoo's skills
describe addons as living in `addons/*`; in this component the addons are the
top-level directories of this folder (see below).

## Alixea

This component is built and hosted on Alixea. In a development environment, `/etc/alixea/AGENTS.md`
(also the instructions of the `alixea` MCP server) explains how the platform works. Do not
speculate about platform behavior it does not describe.

- `alixea.yaml` lists the stack and maps each component/addon to its folder. Read it before
  assuming project layout. Application code lives under `/app`.
- How a change takes effect depends on the component — for Odoo, see below.
- Env vars imported from other components are live in the container — list them with `printenv`
  instead of guessing, and never print secret values. New ones are added under **Environment** in the console.
- `alixea logs <identifier> --follow` streams logs; `alixea exec <identifier> -- <command>` runs
  a command in another component's container.

### This component

- Odoo runs in Alixea's image of its series, built on the official `odoo` image. Serves on
  port **8069**, Odoo's default, in every stage; `hosts[].port` in `alixea.yaml` must stay 8069
  unless `http_port` is set in `odoo.conf`. Per-stage ports are not supported — the Service has
  no `targetPort`.
- **This folder is Odoo's `addons_path`.** Each custom addon is a top-level directory here with
  an `__manifest__.py`; Odoo ignores everything else in the folder (`.agents/`).
  In development the folder is mounted into the Odoo container at `/mnt/extra-addons`, so Odoo
  sees edits at once, and a changed module is upgraded by hand (`odoo -u <module>`).
- **Staging and production run the deployment's commit of this folder**, mounted read-only at
  `/mnt/extra-addons`. When a commit changes an installed module's files, the start upgrades that module by
  itself, on a copy of the database. If the upgrade fails, Odoo keeps running the commit and the database from
  before, and the deployment page says which module failed. So run the upgrade in development before pushing:
  a module that fails there fails the update. A new module is never installed by itself, it appears under Apps.
  A Python package a module needs must be in the image: `initScript` and `preBuildScript` do nothing here.
- **A module repository cloned into a top-level folder here** (a folder that holds modules, as an OCA repository
  does) is put on `addons_path` too, ahead of the module sets, when Odoo starts. Restart Odoo after cloning one. Its
  modules win over a set's modules of the same name. The folder name may only hold letters, digits, `.`, `_` and
  `-`.
- Database: PostgreSQL from the `postgres` add-on. The Odoo role's connection settings are in
  the env (`HOST`, `PORT`, `USER`, `PASSWORD`, `DATABASE`); `psql` is in the
  image, but prefer `odoo shell` for ORM-level work. Do not re-initialize the database: the init
  container records first-time setup in the `alixea_parameters` table and skips it afterwards.
- **AI in a module** goes through the Alixea AI proxy, paid with the credits of the deployment's account:
  `ALIXEA_AI_URL` + `/anthropic/v1/messages` or `/openai/v1/chat/completions`, with `ALIXEA_AI_TOKEN` as the API
  key. Never hard-code a provider's key, and never log the token. `README.md` has an example.
- **The deployment's AI chat reaches Odoo** through the `mcp_server` module of Alixea Generic, as `admin`, with the
  key `ODOO_AGENT_TOKEN`. Its tools are `odoo_<tool>`. Use them for Odoo's data rather than `odoo shell`. Which
  models it may read, create or update is in Odoo under Settings, Technical, MCP. README, "The AI agent".
- Login is `admin` with `INITIAL_ADMIN_PASSWORD`. It is a secret: point the user to **Admin login** in the
  deployment's **Setup** tab, never print it. Odoo's database manager is off (`list_db = False`, README "Login"), so
  never suggest it for a backup or a restore.
- The container runs as `odoo` (uid/gid 1000). `/var/lib/odoo` (filestore, sessions) and
  `/home/odoo` are persistent volumes, not part of the repository.
- `README.md` has the full storage and environment variable tables.

## The image and the chart

- `init.sh` is in the image and holds the whole update: it clones the database, upgrades it and puts it back when
  the upgrade fails (README, "When an update fails"). Read its header before changing it. It never drops the
  database under the live name.
- **What the chart hands to `init.sh` is only added to, never renamed or removed**: environment names and mount
  paths. A new image runs with every older chart still deployed.
- `init.sh agent` runs in a third init container, `agent-access`, after the start, in a deployment that has
  `ODOO_AGENT_TOKEN`. It sets up the AI agent's key and model rights and never stops a start. The chart asks the image
  first, as for `check`, so an older image skips it.
- `init.sh login` runs in the init container `console-login` in a deployment that has `ODOO_LOGIN_SECRET`. It
  installs the console's login module (README, "Console login") and never stops a start either.
- `modules.sh`, `import-access.sh` and `import_backup.py` are run by the platform in the running container
  (`assetUsage` and `import` in `alixea.yaml`). Each is its own file, so an older image answers "not found" instead
  of running `init.sh`. Their arguments and answers are only added to, as the chart's are. `import_backup.py` has its
  tests beside it: `python3 -B -m unittest import_backup_test.py`.
- `import_backup.py` and `init.sh` share the side database's name and comment, the mark `import-backup/switch`
  (`importID=`, `neutralize=`) and `import_backup.py ended`. Change both together (README, "Importing a backup").
  To try the switch without building the image, run the new `init.sh` in the Odoo container with the init
  container's variables and `ODOO_DB` set to a test database, never the live one.
- **In the Dockerfile, packages are only added within a series, and versions are pinned.** After a failed update the
  old code runs on the new image.
