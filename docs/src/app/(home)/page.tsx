import Link from 'next/link';
import {
  ArrowRight,
  BellRing,
  BookOpen,
  Cloud,
  Clock,
  Database,
  History,
  PauseCircle,
  ShieldCheck,
  Tags,
} from 'lucide-react';
import type { ReactNode } from 'react';
import { DynamicCodeBlock } from 'fumadocs-ui/components/dynamic-codeblock';
import { gitConfig } from '@/lib/shared';

const composeSnippet = `services:
  db:
    image: postgres:17
    environment:
      POSTGRES_PASSWORD: change-me
    labels:
      backup.enable: 'true'
      backup.stdin.preset: postgres
      backup.schedule: '@hourly'

  app:
    image: my-web-app:latest
    volumes:
      - uploads:/var/www/uploads
    labels:
      backup.enable: 'true'

  backup:
    image: ghcr.io/mauricenino/backup:latest
    environment:
      BACKUP_LOCATIONS: |
        local:
          repository: /repos/local
          password_file: /run/secrets/restic-password
      BACKUP_JOBS: |
        defaults:
          schedule: '0 4 * * *'
          retention: { daily: 7, weekly: 4 }
    secrets:
      - restic-password
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
      - uploads:/sources/uploads:ro
      - ./backups:/repos/local

secrets:
  restic-password:
    file: ./restic-password.txt

volumes:
  uploads:`;

const restoreSnippet = `$ docker compose exec backup cli snapshots shop-app
ID        TIME              JOB       LOCATION  SIZE
e286b073  2026-11-29 04:00  shop-app  local     1.2 GiB
322e6f21  2026-11-30 04:00  shop-app  local     1.2 GiB

$ docker compose exec backup cli restore shop-app "yesterday 04:00" --in-place`;

const features: { icon: ReactNode; title: string; text: string; href: string }[] = [
  {
    icon: <Tags className="h-5 w-5" />,
    title: 'Labels and environment, no config files',
    text: 'Each container says what to back up and when, right next to the service itself. One backup container serves the whole host.',
    href: '/docs/labels',
  },
  {
    icon: <Cloud className="h-5 w-5" />,
    title: 'Several locations',
    text: 'A local disk, S3, B2, SFTP, a REST server or anything rclone supports, each with its own retention and schedule.',
    href: '/docs/locations',
  },
  {
    icon: <Database className="h-5 w-5" />,
    title: 'Consistent databases',
    text: 'PostgreSQL, MariaDB, MySQL and SQLite are dumped, not copied while they write. Restoring feeds the dump back in.',
    href: '/docs/stdin',
  },
  {
    icon: <Clock className="h-5 w-5" />,
    title: 'Schedules and retention',
    text: 'Cron expressions or fixed intervals, per container and per location. Old snapshots are forgotten, pruned and checked for you.',
    href: '/docs/schedules',
  },
  {
    icon: <PauseCircle className="h-5 w-5" />,
    title: 'Stops and hooks',
    text: 'Stop a container while its files are read, or run commands before and after a backup, in the container or the backup container.',
    href: '/docs/stopping',
  },
  {
    icon: <History className="h-5 w-5" />,
    title: 'Restore by time',
    text: 'Ask for "yesterday 04:00", browse the files, restore into a directory or in place. Containers that are gone can still be restored.',
    href: '/docs/restore',
  },
  {
    icon: <BellRing className="h-5 w-5" />,
    title: 'Notifications and pings',
    text: 'Get told on Discord, Telegram, email and many more when a backup fails, and ping a monitor when one succeeds.',
    href: '/docs/notifications',
  },
  {
    icon: <ShieldCheck className="h-5 w-5" />,
    title: 'Safe by default',
    text: 'Data is mounted read-only, backups are encrypted by restic, and the Docker socket can stay behind a strict proxy.',
    href: '/docs/socket-proxy',
  },
];

const steps = [
  {
    title: 'Add the backup container',
    text: 'Mount the Docker socket, the data you want to back up (read-only) and a place for the repository.',
  },
  {
    title: 'Label what to back up',
    text: 'Set backup.enable on a container, and backup.stdin.preset for databases. Everything else comes from the job defaults.',
  },
  {
    title: 'Sleep well',
    text: 'Backups run on schedule, encrypted and deduplicated. You hear about it when something breaks.',
  },
];

const buttonBase =
  'inline-flex items-center gap-2 rounded-lg px-6 py-3 text-sm font-medium transition-colors';

export default function HomePage() {
  return (
    <main>
      <section className="border-b border-fd-border bg-gradient-to-b from-fd-accent/40 to-transparent">
        <div className="mx-auto max-w-6xl px-6 py-20 text-center md:py-28">
          <p className="mb-4 inline-block rounded-full border border-fd-border bg-fd-card px-3 py-1 text-xs font-medium text-fd-muted-foreground">
            Built on restic · Docker native
          </p>
          <h1 className="mb-6 text-4xl font-bold tracking-tight md:text-6xl">
            Back up your Docker host
            <br />
            with a few labels
          </h1>
          <p className="mx-auto mb-10 max-w-2xl text-lg text-fd-muted-foreground md:text-xl">
            One container backs up every other container on the host. Each one describes its own
            backup, and restic makes it incremental, deduplicated and encrypted.
          </p>
          <div className="flex flex-wrap items-center justify-center gap-3">
            <Link
              href="/docs/getting-started"
              className={`${buttonBase} bg-fd-primary text-fd-primary-foreground hover:opacity-90`}
            >
              Get started
              <ArrowRight className="h-4 w-4" />
            </Link>
            <Link
              href="/docs"
              className={`${buttonBase} border border-fd-border bg-fd-card text-fd-foreground hover:bg-fd-accent`}
            >
              <BookOpen className="h-4 w-4" />
              Documentation
            </Link>
          </div>
        </div>
      </section>

      <section>
        <div className="mx-auto max-w-6xl px-6 py-16">
          <h2 className="mb-2 text-center text-2xl font-bold">How it works</h2>
          <p className="mx-auto mb-10 max-w-xl text-center text-fd-muted-foreground">
            No agent in every container, no second configuration to keep in sync.
          </p>
          <ol className="grid gap-6 md:grid-cols-3">
            {steps.map((step, index) => (
              <li key={step.title} className="rounded-xl border border-fd-border bg-fd-card p-6">
                <span className="mb-4 flex h-8 w-8 items-center justify-center rounded-full bg-fd-primary text-sm font-semibold text-fd-primary-foreground">
                  {index + 1}
                </span>
                <h3 className="mb-2 font-semibold">{step.title}</h3>
                <p className="text-sm text-fd-muted-foreground">{step.text}</p>
              </li>
            ))}
          </ol>
        </div>
      </section>

      <section className="border-y border-fd-border bg-fd-card/40">
        <div className="mx-auto max-w-6xl px-6 py-16">
          <h2 className="mb-2 text-center text-2xl font-bold">A web app and its database</h2>
          <p className="mx-auto mb-8 max-w-xl text-center text-fd-muted-foreground">
            This is the whole setup: the database is dumped every hour, the uploads are backed up
            every night at 04:00.
          </p>
          <div className="mx-auto max-w-3xl overflow-hidden rounded-xl border border-fd-border bg-fd-background shadow-lg">
            <div className="border-b border-fd-border px-4 py-3 font-mono text-xs text-fd-muted-foreground">
              docker-compose.yml
            </div>
            <DynamicCodeBlock lang="yaml" code={composeSnippet} />
          </div>
        </div>
      </section>

      <section>
        <div className="mx-auto max-w-6xl px-6 py-16">
          <h2 className="mb-2 text-center text-2xl font-bold">Everything a backup needs</h2>
          <p className="mx-auto mb-10 max-w-xl text-center text-fd-muted-foreground">
            From the first snapshot to the day you have to get it all back.
          </p>
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            {features.map((feature) => (
              <Link
                key={feature.title}
                href={feature.href}
                className="group rounded-xl border border-fd-border bg-fd-card p-5 transition-colors hover:bg-fd-accent"
              >
                <span className="mb-3 inline-flex rounded-lg bg-fd-primary/10 p-2 text-fd-primary">
                  {feature.icon}
                </span>
                <h3 className="mb-1 font-semibold">{feature.title}</h3>
                <p className="text-sm text-fd-muted-foreground">{feature.text}</p>
              </Link>
            ))}
          </div>
        </div>
      </section>

      <section className="border-y border-fd-border bg-fd-card/40">
        <div className="mx-auto grid max-w-6xl items-center gap-10 px-6 py-16 md:grid-cols-2">
          <div>
            <h2 className="mb-3 text-2xl font-bold">Restoring is a command, not a project</h2>
            <p className="mb-4 text-fd-muted-foreground">
              Snapshots show the paths of your containers, not the ones of the backup container.
              Pick one by id, by time or just take the latest, and put the files into a directory or
              straight back into the app.
            </p>
            <Link
              href="/docs/restore"
              className="inline-flex items-center gap-1 text-sm font-medium text-fd-primary"
            >
              Read about restoring <ArrowRight className="h-4 w-4" />
            </Link>
          </div>
          <div className="overflow-hidden rounded-xl border border-fd-border bg-fd-background shadow-lg">
            <DynamicCodeBlock lang="bash" code={restoreSnippet} />
          </div>
        </div>
      </section>

      <section>
        <div className="mx-auto max-w-3xl px-6 py-20 text-center">
          <h2 className="mb-4 text-3xl font-bold">Ready for your first backup?</h2>
          <p className="mb-8 text-fd-muted-foreground">
            The getting started guide takes a web app and its database from nothing to a verified
            backup.
          </p>
          <div className="flex flex-wrap items-center justify-center gap-3">
            <Link
              href="/docs/getting-started"
              className={`${buttonBase} bg-fd-primary text-fd-primary-foreground hover:opacity-90`}
            >
              Get started
              <ArrowRight className="h-4 w-4" />
            </Link>
            <a
              href={`https://github.com/${gitConfig.user}/${gitConfig.repo}`}
              className={`${buttonBase} border border-fd-border bg-fd-card text-fd-foreground hover:bg-fd-accent`}
            >
              View on GitHub
            </a>
          </div>
        </div>
      </section>
    </main>
  );
}
