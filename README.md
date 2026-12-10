<div align="center">
  <h1>MauriceNino/backup</h1>

  <p><b>A label-driven backup container for Docker hosts, built on restic.</b></p>

  [![License](https://img.shields.io/badge/license-GPLv3-blue.svg)](LICENSE)
  [![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
  [![Discord](https://img.shields.io/badge/discord-join-5865F2.svg?logo=discord&logoColor=white)](https://discord.gg/3teHFBNQ9W)
</div>

---

## Overview

One backup container per host backs up any number of other containers. Each container describes its own backup with
labels: what to back up, when, where to, and what to run before and after. Backups are made with
[restic](https://restic.net), so they are incremental, deduplicated and encrypted, and can go to several locations (a
local directory, S3, B2, SFTP, a REST server or anything rclone supports), each with its own retention and schedule.

> **Status:** under development, nothing is released yet.

## Getting Started

A web app with a database, backed up to a local directory every night:

```yaml
services:
  db:
    image: postgres:17
    environment:
      POSTGRES_PASSWORD: change-me
    labels:
      backup.enable: "true"
      backup.stdin.preset: postgres

  app:
    image: my-web-app:latest
    volumes:
      - uploads:/var/www/uploads
    labels:
      backup.enable: "true"

  backup:
    image: ghcr.io/mauricenino/backup:latest
    environment:
      BACKUP_LOCATIONS: |
        local:
          repository: /repos/local
          password_file: /run/secrets/restic-password
      BACKUP_JOBS: |
        defaults:
          schedule: "0 4 * * *"
    secrets:
      - restic-password
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
      # Better put the backups on a different disk than the data, see "Local directory" in the docs
      - backup-local:/repos/local

secrets:
  restic-password:
    file: ./restic-password.txt

volumes:
  uploads:
  backup-local:
```

See the [documentation](https://mauricenino.github.io/backup/) for all labels, locations and restore recipes, and
[`examples/`](examples) for complete setups (web app and Postgres, Nextcloud, Vaultwarden, a Minecraft network and more).

## License

[GPL-3.0](LICENSE)

---

> **AI usage:** Almost all of the code in this project is written by AI coding agents. I decide what gets built and how,
> the agents write the implementation. I review every change before it goes in, and the code has to pass the linter,
> type checker and test suite. The documentation is proofread by me.
