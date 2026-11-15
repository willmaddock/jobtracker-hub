# Deployment and migration options (gateway branch)

| | |
|---|---|
| Written | 2026-11-08, against `feature/gateway` at `17dcef6`. Corrected the same day at `9c08122`: compose filename fixed, `django-migration` compared, templates route added (see below) |
| Purpose | Record where the branch stands, the paths forward, and what is and is not verified, so a later audit can see why a path was chosen |
| Method | Static reading of the repository, plus AWS and Django documentation fetched on the date above |
| Not done | The Docker image was not built, nothing was deployed, and no AWS service was contacted. Every statement tagged **[read]** comes from reading files; **[src]** from a cited document; **[inferred]** is reasoning that has not been tested |

## 1. Where the branch stands

Two different designs currently live in one repository. They do not fit together yet.

**Design A: gateway mode** (`JTH_GATEWAY=true`, `docs/GATEWAY.md`)
- Django handles sign-in, emailed codes, MFA and passkeys, then proxies `/api/*` to a private copy of the original FastAPI app for each user. [read]
- Each user's trackers, databases and uploaded documents live on the server's local disk under `JTH_DATA_DIR/users/<id>/`. [read]
- Each user gets their own `uvicorn` process bound to `127.0.0.1` on a random port. Several web workers coordinate through a file lock and `backend.json`. Unix only (`fcntl`). Idle processes stop only when `jth_stop_backends` runs (for example from cron). [read: `backend/gateway/backends.py`, `docs/GATEWAY.md`]
- Works end to end locally: sign-in, MFA, passkey registration and sign-in, import, and the new-account 409 fix were exercised in a browser on 2026-11-08. 12 gateway tests passed earlier the same day.

**Design B: the Django migration** (`docs/DJANGO_MIGRATION_*.md`, `docs/DEPLOYMENT.md`)
- Application data moves into Django models on PostgreSQL, with documents in S3. Accounts are created by an administrator; the doc records "start fresh on the hosted instance". [read]
- `prod.py` has fail-closed settings, S3 storage with 5-minute signed links, forced MFA, and a proxy-aware HTTPS setup. [read]
- `docs/DEPLOYMENT.md` states plainly: image not built; nothing run against RDS, S3, Redis or an ALB; no staging deploy; production gates in Status §10 still open. [read]

### Gaps found between A and B
1. **Gateway mode is not wired into the deployment scaffolding.** No `JTH_*` variable appears in `prod.py`, `deploy/env.example`, `docker-compose.local.yml` or the `Dockerfile`. [read]
2. **Likely write failure in the container.** `JTH_DATA_DIR` defaults to `<repo>/jth-data`, i.e. `/app/jth-data`, while the image runs as the non-root `app` user and `/app` is created by root. [inferred; not tested]
3. **S3 does not cover gateway data.** The S3 settings apply to Django's own file storage. Gateway users' documents are written by the private process to local disk. [read]
4. **More than one container cannot share users.** Each private process listens on that container's own `127.0.0.1`, and the port is recorded in a shared file. A second container reading that file would connect to its own loopback. [inferred]
5. **Stale docs (fixed).** `README.md` and `docs/DEPLOYMENT.md` named `docker-compose.yml`; the file in the repo is `docker-compose.local.yml`. Corrected in `9c08122`. [read]
6. **Historical sign-up difference, resolved by SEC-PROV-01.** Private hosting requires administrator-created accounts. Production rejects `EMAIL_SIGNUP_OPEN=true`, and the shared service blocks public provisioning. Local compose uses production settings and now closes signup; existing eligible accounts can still sign in by email. Isolated development/test signup compatibility remains explicit. Remove/close incompatible flags before rollout; no existing accounts/workspaces are deleted and no data migration or cleanup runs automatically.
7. **Other branches ride along.** `feature/gateway` sits on top of `feature/django-templates-app` and `feature/email-signin-theme`; merging it brings their commits to `main`. [read: `git log main..feature/gateway`]
   The `django-migration` branch was compared on 2026-11-08 by file content (the zips carry no Git history): the four domain apps (`applications`, `documents`, `postings`, `email_sync`) and `docs/DJANGO_MIGRATION_STATUS.md` are identical, nothing appears only on `django-migration`, and the differences are additions on `feature/gateway` (sign-in, MFA, passkeys, gateway, web templates, Docker files). So `feature/gateway` contains it. Strong evidence, not proof: the 25 lines replaced in `_app/frontend/index.html` were not checked one by one. The status document still names `django-migration` as the authoritative branch and should be updated. [read]
8. **A templates route is already approved.** `docs/DJANGO_TEMPLATES_PLAN.md` (approved 2026-11-07) builds a normal Django app with server-rendered templates instead of porting the React page, and starts fresh on the hosted instance. It departs from Decisions 2 and 8. See Option 5. [read]

## 2. External facts used (fetched 2026-11-08)

- **AWS App Runner is closed to new customers.** Existing customers can keep using it; AWS plans no new features. AWS recommends Amazon ECS Express Mode, which provisions a Fargate service, an ALB, autoscaling and networking from a container image, with no extra charge beyond the resources. [src: AWS App Runner availability change, https://docs.aws.amazon.com/ja_jp/apprunner/latest/dg/apprunner-availability-change.html] → App Runner is not an option for a new project.
- **ECS storage.** On Fargate the usable options are EBS, EFS, S3 Files, bind mounts and FSx for NetApp ONTAP (via S3 Access Points). EFS is persistent and shared; bind mounts are ephemeral; EBS is persistent only for standalone tasks and ephemeral for tasks maintained by a service. [src: https://docs.aws.amazon.com/AmazonECS/latest/userguide/using_data_volumes.html]
- **Lightsail Linux bundles with IPv4** (monthly): 1 GB / 2 vCPU / 40 GB, $7; 2 GB / 2 vCPU / 60 GB, $12; 4 GB / 2 vCPU / 80 GB, $24; 8 GB / 2 vCPU / 160 GB, $44. Each includes a data-transfer allowance; prices vary only with the bundle. [src: https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-bundles.md]
- **Django deployment checklist:** run `manage.py check --deploy`; never use `runserver`; keep `SECRET_KEY` out of source control; `DEBUG` off; `ALLOWED_HOSTS` set; enforce HTTPS and secure cookies; treat uploads as untrusted; back up the database; configure logging and error reporting. [src: https://django.readthedocs.io/en/6.0.x/howto/deployment/checklist.html]
- **Not researched:** EC2 pricing, RDS pricing, EFS performance with file locks, per-user memory use of the private process, and security-audit requirements for hosting other people's documents.

## 3. Options

### Option 1: one server, gateway mode as built (Lightsail or EC2)
- **Shape:** one Linux instance with a persistent disk; Django behind a reverse proxy with TLS; `jth_stop_backends` on a cron timer; disk snapshots as the backup.
- **Fits because:** it matches how gateway mode already works (local disk, loopback processes, one host).
- **Cost (Lightsail, from the table above):** about $12–$24 a month for 2–4 GB. Whether that holds N concurrent users depends on the memory of one private process, which has not been measured.
- **Work needed:** make the container or host data path writable; set the `JTH_*` variables; pick Postgres or SQLite for the Django side; TLS and domain; backups; the Django checklist.
- **Limits:** a single point of failure, no horizontal scaling, Unix only, and user documents on one disk.
- **Good for:** you plus a small number of known users.

### Option 2: ECS Express Mode or Fargate, gateway mode with EFS
- **Shape:** one task with an EFS volume for `JTH_DATA_DIR`; RDS for Django.
- **Fits partly:** state survives restarts. But see gap 4: it must stay at one task. [inferred] Whether the gateway's file lock behaves correctly on EFS is unknown and needs a test.
- **Verdict:** more moving parts than Option 1 for no gain in capacity. Not recommended unless there is a reason to be on ECS.

### Option 3: finish the Django migration (Design B)
- **Shape:** the stateless container in `docs/DEPLOYMENT.md`: web, Celery worker, Celery beat, RDS, Redis, S3 behind an ALB. Express Mode is AWS's current simple path to run the container.
- **Work needed:** the application features still have to be ported from the FastAPI app into Django (the migration docs track this slice by slice); build and test the image; staging; the open Status §10 gates (backup/restore, cutover, rollback, scale).
- **Good for:** a real multi-user hosted product. It is the largest option and not near done. Option 5 is the approved way of doing the front-end part.

### Option 4: stay local or desktop
- Gateway mode already works on one computer, with `JTH_ALLOW_LOCAL_LINK=true` to link an existing folder in place. No hosting work.

### Option 5: the templates route (approved 2026-11-07)
- **Shape:** Option 3's hosting design, but the screens are rebuilt as Django templates, forms and views (little JavaScript, e.g. htmx), reusing the existing models, sign-in, MFA, workspace checks and tests. Start fresh on the hosted instance, no importer. Branch `feature/django-templates-app`; `backend/web/` already has a base layout, a stylesheet and a read-only Pipeline page. [read: `docs/DJANGO_TEMPLATES_PLAN.md`]
- **Changes earlier rules:** Decisions 2 (preserve the UI) and 8 (central API client), the per-checkpoint status updates and the per-slice authorisation. The plan asks the owner to confirm each row; that has not been done.
- **Good for:** a hosted product built screen by screen without a final big cutover.
- **Not covered here:** provider email sync is out of scope in the plan for now.

## 4. Recommendation (not a decision)
Option 1 if something needs to be online soon. For the longer-term hosted product, Option 5 (the approved templates route) rather than a slice-by-slice port, with Option 3's hosting design underneath. Skip Option 2 and App Runner. If the project is only for a job search and portfolio, none of the migration options is needed: run locally and host a sample-data demo. Decision owner: **William Maddock**. Record the decision in §6.

## 5. Checklist before any real user
- [ ] `manage.py check --deploy` against the production settings, output saved
- [ ] Docker image builds; container starts as the non-root user; data directory writable
- [ ] Gateway tests pass (`pytest`), and the full suite is run once on the target Python version
- [ ] Per-user private process memory measured; instance size chosen from that
- [ ] HTTPS end to end, then HSTS enabled (`docs/DEPLOYMENT.md` records HSTS as deliberately deferred until HTTPS works end to end)
- [ ] Real email sending configured (development prints sign-in codes to the console); administrator-only hosted provisioning is enforced, with operator provisioning verified in staging
- [ ] Backups and a restore test of the data disk or database
- [ ] `jth_stop_backends` scheduled
- [ ] Diagnostics row and other blocked endpoints confirmed hidden in a browser (the hide-diagnostics change is not browser-tested)
- [x] `README.md` and `docs/DEPLOYMENT.md` compose filename corrected (`9c08122`)
- [ ] README clone line (`-b feature/gateway`) fixed at merge
- [ ] `feature/gateway` reconciled with `main` before merge (`git log --oneline feature/gateway..main`); status document updated to name the branch of record

## 6. Decision log (to complete)
| Date | Decision | Decided by | Notes |
|---|---|---|---|
| | Hosting option chosen | | |
| | Sign-up policy | | |
| | Where user documents live | | |

## 7. Open questions
- Who will use the hosted copy, and how many at once?
- Should user documents ever be on S3 in gateway mode? That needs code changes to the private app, not just settings.
- Do you confirm the templates plan's changes to Decisions 2 and 8 (and the process rules)?
- What are the data-protection duties for hosting other people's job-search documents?
