import Link from 'next/link';
import { Archivo } from 'next/font/google';
import { DynamicCodeBlock } from 'fumadocs-ui/components/dynamic-codeblock';
import { gitConfig } from '@/lib/shared';
import { Timeline } from './timeline';

const display = Archivo({ subsets: ['latin'], axes: ['wdth'], variable: '--font-display' });

// The labels of two services, with what each backup line does
const listing: { code: string; note?: string }[] = [
  { code: 'services:' },
  { code: '  db:' },
  { code: '    image: postgres:17' },
  { code: '    labels:' },
  { code: "      backup.enable: 'true'", note: 'Back this container up.' },
  {
    code: '      backup.stdin.preset: postgres',
    note: 'As a dump, streamed straight into restic. No temporary files, no extra volume.',
  },
  { code: "      backup.schedule: '@hourly'", note: 'Every hour, instead of the nightly default.' },
  {
    code: '      backup.retention.s3: daily=30,monthly=12',
    note: 'Keep more history offsite than on the local disk.',
  },
  { code: '' },
  { code: '  app:' },
  { code: '    image: my-web-app:latest' },
  { code: '    volumes:' },
  {
    code: '      - uploads:/var/www/uploads',
    note: 'Read through the app’s own mounts. Nothing is mounted into the backup container.',
  },
  { code: '    labels:' },
  { code: "      backup.enable: 'true'", note: 'All its volumes, on the shared defaults.' },
  { code: "      backup.exclude: 'cache,*.tmp'", note: 'Leave out what can be rebuilt.' },
  {
    code: '      backup.pre: php artisan down',
    note: 'Optional: pause the app for a consistent snapshot…',
  },
  {
    code: '      backup.post: php artisan up',
    note: '…and resume it right after, before anything is uploaded.',
  },
  {
    code: '      backup.ping: https://hc-ping.com/…',
    note: 'Ping a monitor on every run, so it notices when backups stop.',
  },
];

const snapshotSteps = [
  {
    title: 'pre hooks',
    text: 'Pause writes, like save-off or a maintenance mode.',
    optional: true,
  },
  { title: 'Stop', text: 'With backup.stop, for apps that can’t pause.', optional: true },
  { title: 'Snapshot', text: 'Files or a dump, to the local disk.', optional: false },
  { title: 'Start', text: 'Only after a stop. Waits until it’s healthy.', optional: true },
  { title: 'post hooks', text: 'Resume the app right away.', optional: true },
];

const afterSteps = [
  { title: 'Copy', text: 'The snapshot goes offsite, like to S3.' },
  { title: 'Forget', text: 'Retention drops old snapshots of this job.' },
  { title: 'Report', text: 'final hooks, notifications and pings.' },
];

const features = [
  {
    title: 'Files without extra mounts',
    text: 'Every volume of a container, or only some folders. A short-lived helper reads them, so snapshots hold the paths the app knows.',
    href: '/docs/files',
  },
  {
    title: 'Databases as dumps',
    text: 'PostgreSQL, MariaDB, MySQL and SQLite, or the output of any command. Restoring feeds the dump back in.',
    href: '/docs/databases',
  },
  {
    title: 'Local and offsite',
    text: 'A local disk for fast restores, and a copy on S3, B2, SFTP or anything rclone reaches, made right after each backup or on a schedule of its own.',
    href: '/docs/locations',
  },
  {
    title: 'Schedules and retention',
    text: 'Cron or intervals, set once for all and changed per container or per location. Repositories are pruned and checked on their own.',
    href: '/docs/schedules',
  },
  {
    title: 'Told when it breaks',
    text: 'Notifications on Discord, Telegram, email and many more, pings to Healthchecks.io or Uptime Kuma, and a Docker health check.',
    href: '/docs/notifications',
  },
  {
    title: 'Backups on request',
    text: 'An app can ask for a backup over HTTP and wait for it, for example right before it migrates its database.',
    href: '/docs/api',
  },
  {
    title: 'Encrypted, and lockable',
    text: 'restic encrypts every snapshot, and secrets never reach logs. Lock the backup container down behind a socket proxy if you need to.',
    href: '/docs/security',
  },
  {
    title: 'Plain restic underneath',
    text: 'Every repository is a normal restic repository. restic itself, and tools built on it, can read your backups without this one.',
    href: '/docs/maintenance#running-restic-yourself',
  },
];

const selectors = ['latest', '322e6f21', '2026-11-29 04:00', 'yesterday', '3 days ago'];

const restoreSnippet = `$ docker compose exec backup cli snapshots shop-app
ID        TIME              JOB       LOCATION  SIZE
e286b073  2026-11-29 04:00  shop-app  local     1.2 GiB
322e6f21  2026-11-30 04:00  shop-app  local     1.2 GiB

$ docker compose exec backup cli files shop-app yesterday /var/www/uploads
$ docker compose exec backup cli restore shop-app yesterday --in-place`;

const primaryButton =
  'inline-flex items-center rounded-md bg-fd-primary px-5 py-2.5 text-sm font-medium text-fd-primary-foreground transition-opacity hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fd-ring';
const secondaryButton =
  'inline-flex items-center rounded-md border border-fd-border px-5 py-2.5 text-sm font-medium transition-colors hover:bg-fd-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fd-ring';
const textLink =
  'font-medium text-fd-foreground underline decoration-fd-border underline-offset-4 transition-colors hover:decoration-fd-foreground';

function Code({ line }: { line: string }) {
  const match = /^(\s*-?\s*)([^:]+)(:\s?)(.*)$/.exec(line);
  if (!match) return <>{line || ' '}</>;
  const [, indent, key, colon, value] = match;
  const isLabel = key.startsWith('backup.');
  return (
    <>
      {indent}
      <span className={isLabel ? 'text-emerald-700 dark:text-emerald-400' : ''}>{key}</span>
      <span className="text-fd-muted-foreground">{colon}</span>
      {value}
    </>
  );
}

export default function HomePage() {
  return (
    <main className={display.variable}>
      <section className="border-b border-fd-border">
        <div className="mx-auto grid max-w-6xl gap-12 px-6 py-16 md:py-24 lg:grid-cols-12 lg:items-center lg:gap-10">
          <div className="lg:col-span-5">
            <h1 className="home-display mb-6 text-5xl font-semibold leading-[1.02] tracking-tight md:text-6xl">
              Back up your Docker host with a few labels
            </h1>
            <p className="mb-8 max-w-md text-lg text-fd-muted-foreground">
              One container backs up the volumes and databases of every other container on the host.
              Each one says what it needs, and restic keeps the backups incremental, deduplicated
              and encrypted.
            </p>
            <div className="flex flex-wrap gap-3">
              <Link href="/docs/getting-started" className={primaryButton}>
                Set up your first backup
              </Link>
              <Link href="/docs" className={secondaryButton}>
                Read the docs
              </Link>
            </div>
          </div>
          <div className="lg:col-span-7">
            <Timeline />
          </div>
        </div>
      </section>

      <section className="border-b border-fd-border">
        <div className="mx-auto max-w-6xl px-6 py-16 md:py-20">
          <div className="mb-10 max-w-2xl">
            <h2 className="home-display mb-3 text-3xl font-semibold tracking-tight md:text-4xl">
              The backup is configured where the service is
            </h2>
            <p className="text-fd-muted-foreground">
              Labels sit next to the image and volumes they describe. Where backups go, the default
              schedule and how long snapshots are kept are set once, on the backup container, and a
              container only adds what is different about it: hooks, excludes, its own retention or
              a ping. A typo in a label is an error, not a backup that silently never happens.
            </p>
          </div>

          <div className="overflow-hidden rounded-lg border border-fd-border lg:overflow-visible lg:rounded-none lg:border-0">
            {listing.map((line, index) => (
              <div key={index} className="grid lg:grid-cols-[minmax(0,30rem)_1fr] lg:items-center">
                <div
                  className={`whitespace-pre bg-fd-muted px-4 font-mono text-[0.8125rem] leading-7 lg:border-x lg:border-fd-border ${
                    index === 0 ? 'pt-3 lg:rounded-t-lg lg:border-t' : ''
                  } ${index === listing.length - 1 ? 'pb-3 lg:rounded-b-lg lg:border-b' : ''} ${
                    line.note ? '' : 'text-fd-muted-foreground'
                  }`}
                >
                  <Code line={line.code} />
                </div>
                {line.note ? (
                  <div className="flex items-center gap-3 bg-fd-muted px-4 pb-2 text-sm text-fd-muted-foreground lg:bg-transparent lg:py-0 lg:pl-0 lg:pr-0">
                    <span className="hidden h-px w-8 shrink-0 bg-fd-border lg:block" />
                    <span className="lg:text-fd-foreground">{line.note}</span>
                  </div>
                ) : (
                  <div className="hidden lg:block" />
                )}
              </div>
            ))}
          </div>

          <p className="mt-8 max-w-2xl text-sm text-fd-muted-foreground">
            The backup container itself needs the Docker socket, a place for the repository and its
            password.{' '}
            <Link href="/docs/getting-started" className={textLink}>
              The quickstart
            </Link>{' '}
            has the whole Compose file.
          </p>
        </div>
      </section>

      <section className="border-b border-fd-border">
        <div className="mx-auto max-w-6xl px-6 py-16 md:py-20">
          <div className="mb-10 max-w-2xl">
            <h2 className="home-display mb-3 text-3xl font-semibold tracking-tight md:text-4xl">
              Uploads never keep your app waiting
            </h2>
            <p className="text-fd-muted-foreground">
              Most apps simply keep running while they are backed up. For those that need a quiet
              moment, a hook pauses them or <code>backup.stop</code> stops them, and only for as
              long as the local snapshot takes. The copy to your offsite location starts after the
              app is back.
            </p>
          </div>

          <div className="flex flex-col gap-8 lg:flex-row lg:gap-4">
            <div className="lg:flex-[5]">
              <p className="mb-3 text-sm font-medium">The snapshot</p>
              <ol className="grid gap-px overflow-hidden rounded-lg border border-fd-border bg-fd-border sm:grid-cols-2 lg:grid-cols-5">
                {snapshotSteps.map((step, index) => (
                  <li
                    key={step.title}
                    className={step.optional ? 'bg-fd-background p-4' : 'bg-fd-card p-4'}
                  >
                    <span className="mb-3 flex justify-between text-sm text-fd-muted-foreground">
                      <span className="tabular-nums">{index + 1}</span>
                      {step.optional && <span className="text-xs">if set</span>}
                    </span>
                    <span className="mb-1 block font-medium">{step.title}</span>
                    <span className="block text-sm text-fd-muted-foreground">{step.text}</span>
                  </li>
                ))}
              </ol>
            </div>
            <div className="lg:flex-[3]">
              <p className="mb-3 text-sm font-medium">After the app is back</p>
              <ol
                start={snapshotSteps.length + 1}
                className="grid gap-px overflow-hidden rounded-lg border border-fd-border bg-fd-border sm:grid-cols-2 lg:grid-cols-3"
              >
                {afterSteps.map((step, index) => (
                  <li key={step.title} className="bg-fd-card p-4">
                    <span className="mb-3 block text-sm tabular-nums text-fd-muted-foreground">
                      {snapshotSteps.length + index + 1}
                    </span>
                    <span className="mb-1 block font-medium">{step.title}</span>
                    <span className="block text-sm text-fd-muted-foreground">{step.text}</span>
                  </li>
                ))}
              </ol>
            </div>
          </div>
        </div>
      </section>

      <section className="border-b border-fd-border">
        <div className="mx-auto grid max-w-6xl gap-10 px-6 py-16 md:py-20 lg:grid-cols-12">
          <div className="lg:col-span-4">
            <div className="lg:sticky lg:top-24">
              <h2 className="home-display mb-3 text-3xl font-semibold tracking-tight md:text-4xl">
                What else it does
              </h2>
              <p className="text-fd-muted-foreground">
                Each of these has a guide with a working example.
              </p>
            </div>
          </div>
          <dl className="grid gap-x-10 sm:grid-cols-2 lg:col-span-8">
            {features.map((feature) => (
              <div key={feature.title} className="border-t border-fd-border py-6">
                <dt className="mb-2 font-medium">
                  <Link href={feature.href} className="hover:underline hover:underline-offset-4">
                    {feature.title}
                  </Link>
                </dt>
                <dd className="text-sm text-fd-muted-foreground">{feature.text}</dd>
              </div>
            ))}
          </dl>
        </div>
      </section>

      <section className="border-b border-fd-border">
        <div className="mx-auto grid max-w-6xl gap-10 px-6 py-16 md:py-20 xl:grid-cols-12 xl:items-center">
          <div className="xl:col-span-4">
            <h2 className="home-display mb-3 text-3xl font-semibold tracking-tight md:text-4xl">
              Restoring is a command, not a project
            </h2>
            <p className="mb-5 text-fd-muted-foreground">
              Pick a snapshot by what you remember about it. Look at its files, then restore them
              into a directory or straight back into the app, which is stopped and started for you.
              Dumps go back into their database.
            </p>
            <ul className="mb-6 flex flex-wrap gap-2" aria-label="Ways to pick a snapshot">
              {selectors.map((selector) => (
                <li
                  key={selector}
                  className="rounded-md border border-fd-border bg-fd-card px-2 py-0.5 font-mono text-xs"
                >
                  {selector}
                </li>
              ))}
            </ul>
            <Link href="/docs/restore" className={`text-sm ${textLink}`}>
              Read about restoring
            </Link>
          </div>
          <div className="min-w-0 overflow-hidden rounded-lg border border-fd-border xl:col-span-8">
            <DynamicCodeBlock
              lang="bash"
              code={restoreSnippet}
              codeblock={{ viewportProps: { className: 'max-h-none' } }}
            />
          </div>
        </div>
      </section>

      <section>
        <div className="mx-auto flex max-w-6xl flex-col gap-8 px-6 py-16 md:flex-row md:items-end md:justify-between md:py-24">
          <div className="max-w-xl">
            <h2 className="home-display mb-3 text-3xl font-semibold tracking-tight md:text-4xl">
              Your first backup takes five minutes
            </h2>
            <p className="text-fd-muted-foreground">
              The quickstart adds the backup container to a web app and its database and runs a
              backup. The examples cover Nextcloud, Vaultwarden, offsite copies and a locked-down
              setup.
            </p>
          </div>
          <div className="flex flex-wrap gap-3">
            <Link href="/docs/getting-started" className={primaryButton}>
              Open the quickstart
            </Link>
            <Link href="/docs/examples" className={secondaryButton}>
              Browse examples
            </Link>
            <a
              href={`https://github.com/${gitConfig.user}/${gitConfig.repo}`}
              className={secondaryButton}
            >
              GitHub
            </a>
          </div>
        </div>
      </section>
    </main>
  );
}
