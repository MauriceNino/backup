import Link from 'next/link';
import { BookOpen } from 'lucide-react';
import { DynamicCodeBlock } from 'fumadocs-ui/components/dynamic-codeblock';

const codeSnippet = `services:
  db:
    image: postgres:17
    environment:
      POSTGRES_PASSWORD: change-me
    labels:
      backup.enable: 'true'
      backup.dump: postgres

  app:
    image: my-web-app:latest
    volumes:
      - uploads:/var/www/uploads
    labels:
      backup.enable: 'true'

  backup:
    image: ghcr.io/mauricenino/backup:latest
    environment:
      BACKUP_SCHEDULE: '0 4 * * *'
      BACKUP_LOCATION_LOCAL_REPOSITORY: /repos/local
      BACKUP_LOCATION_LOCAL_PASSWORD_FILE: /run/secrets/restic-password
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

export default function HomePage() {
  return (
    <main>
      <section className="border-b border-fd-border">
        <div className="mx-auto max-w-6xl px-6 py-24 text-center md:py-32">
          <h1 className="mb-6 text-4xl font-bold tracking-tight md:text-6xl">MauriceNino/backup</h1>
          <p className="mx-auto mb-10 max-w-2xl text-lg text-fd-muted-foreground md:text-xl">
            A label-driven backup container for Docker hosts. Each container describes its own
            backup, restic makes it incremental, deduplicated and encrypted.
          </p>
          <Link
            href="/docs"
            className="inline-flex items-center gap-2 rounded-lg border border-fd-border bg-fd-card px-6 py-3 text-sm font-medium text-fd-foreground transition-colors hover:bg-fd-accent"
          >
            <BookOpen className="h-4 w-4" />
            Documentation
          </Link>
        </div>
      </section>

      <section>
        <div className="mx-auto max-w-6xl px-6 py-16">
          <h2 className="mb-8 text-center text-2xl font-bold">A web app and its database</h2>
          <div className="mx-auto max-w-3xl overflow-hidden rounded-xl border border-fd-border bg-fd-background shadow-lg">
            <div className="border-b border-fd-border px-4 py-3 font-mono text-xs text-fd-muted-foreground">
              docker-compose.yml
            </div>
            <pre className="overflow-x-auto text-sm leading-relaxed">
              <DynamicCodeBlock lang="yaml" code={codeSnippet} />
            </pre>
          </div>
        </div>
      </section>
    </main>
  );
}
