import type { CSSProperties } from 'react';

// One day of backups on a host, drawn from real schedules. The playhead sweeps the day once and
// each snapshot appears when it passes (see the home-* rules in global.css).

type Row = {
  name: string;
  detail: string;
  // When snapshots are taken, as a fraction of the window
  at: number[];
  // Copied to the offsite location right after each snapshot
  copied: boolean;
  // How long the container is stopped (backup.stop) before each snapshot, as a fraction of the window
  stopped?: number;
};

// The window shows the night from 01:00 to 06:00
const start = 1;
const span = 5;
const time = (h: number, m = 0) => (h + m / 60 - start) / span;
const duration = (m: number) => m / 60 / span;

const rows: Row[] = [
  {
    name: 'shop-db',
    detail: 'postgres, @hourly',
    at: [1, 2, 3, 4, 5].map((h) => time(h)),
    copied: true,
  },
  {
    name: 'nextcloud',
    detail: 'backup.stop, 0 2 * * *',
    at: [time(2, 20)],
    copied: true,
    stopped: duration(20),
  },
  {
    name: 'shop-app',
    detail: 'files, 0 3 * * *',
    at: [time(3)],
    copied: true,
  },
  {
    name: 'vaultwarden',
    detail: 'sqlite, 0 4 * * *',
    at: [time(4)],
    copied: true,
  },
  {
    name: 'media',
    detail: 'local only, 30 */2 * * *',
    at: [time(2, 30), time(4, 30)],
    copied: false,
  },
];

const snapshots = rows.reduce((sum, row) => sum + row.at.length, 0);
const ticks = [1, 2, 3, 4, 5, 6];

function position(value: number): CSSProperties {
  return { left: `${value * 100}%`, '--at': value } as CSSProperties;
}

const accent = 'bg-emerald-600 dark:bg-emerald-400';
const stoppedColor = 'bg-amber-500/50 dark:bg-amber-400/40';

export function Timeline() {
  return (
    <figure
      className="rounded-lg border border-fd-border bg-fd-card p-5 sm:p-6"
      aria-label="One night of backups from 01:00 to 06:00: shop-db is dumped every hour, nextcloud is stopped for its backup at 02:00, shop-app is backed up at 03:00 and vaultwarden at 04:00, each copied offsite right after. media is backed up at 02:30 and 04:30 to the local disk only."
    >
      <div className="mb-5 flex flex-col gap-1 text-sm sm:flex-row sm:items-baseline sm:justify-between sm:gap-4">
        <span className="font-medium">Last night on one host</span>
        <span className="inline-flex items-center gap-2 text-fd-muted-foreground">
          <span className={`h-2 w-2 rounded-full ${accent}`} />
          {snapshots} snapshots, nothing failed
        </span>
      </div>

      <div className="grid grid-cols-[5.5rem_1fr] gap-x-3 sm:grid-cols-[9rem_1fr]" aria-hidden>
        <div>
          {rows.map((row) => (
            <div key={row.name} className="flex h-12 flex-col justify-center">
              <span className="text-sm font-medium leading-tight">{row.name}</span>
              <span className="hidden truncate text-xs leading-tight text-fd-muted-foreground sm:block">
                {row.detail}
              </span>
            </div>
          ))}
        </div>

        <div className="relative mx-1.5">
          {ticks.map((t) => (
            <span
              key={t}
              className="absolute inset-y-0 border-l border-dashed border-fd-border"
              style={{ left: `${((t - start) / span) * 100}%` }}
            />
          ))}

          {rows.map((row) => (
            <div key={row.name} className="relative h-12">
              <span className="absolute inset-x-0 top-1/2 border-t border-fd-border" />
              {row.at.map((at) => (
                <span key={at}>
                  {row.stopped && (
                    <span
                      className={`home-stop absolute top-1/2 h-2 min-w-2 -translate-y-1/2 rounded-sm ${stoppedColor}`}
                      style={
                        {
                          right: `${(1 - at) * 100}%`,
                          width: `${row.stopped * 100}%`,
                          '--from': at - row.stopped,
                          '--length': row.stopped,
                        } as CSSProperties
                      }
                    />
                  )}
                  <span
                    className="absolute top-1/2 flex -translate-x-0.5 -translate-y-1/2 gap-0.5"
                    style={position(at)}
                  >
                    <span className="home-mark block h-4 w-1 rounded-full bg-fd-foreground" />
                    {row.copied && (
                      <span
                        className={`home-mark home-mark-copy block h-4 w-1 rounded-full ${accent}`}
                      />
                    )}
                  </span>
                </span>
              ))}
            </div>
          ))}

          <span className={`home-playhead absolute inset-y-0 w-px ${accent}`} />
        </div>

        <div />
        <div className="relative mx-1.5 mt-2 h-4 text-xs text-fd-muted-foreground">
          {ticks.map((t) => (
            <span
              key={t}
              className="absolute -translate-x-1/2 tabular-nums"
              style={{ left: `${((t - start) / span) * 100}%` }}
            >
              {String(t).padStart(2, '0')}
              <span className="hidden sm:inline">:00</span>
            </span>
          ))}
        </div>
      </div>

      <div className="mt-6 flex flex-wrap gap-x-5 gap-y-2 text-xs text-fd-muted-foreground">
        <span className="inline-flex items-center gap-2">
          <span className="h-3 w-1 rounded-full bg-fd-foreground" />
          Snapshot on the local disk
        </span>
        <span className="inline-flex items-center gap-2">
          <span className={`h-3 w-1 rounded-full ${accent}`} />
          Copied to S3 right after
        </span>
        <span className="inline-flex items-center gap-2">
          <span className={`h-2 w-3 rounded-sm ${stoppedColor}`} />
          Container stopped
        </span>
      </div>
    </figure>
  );
}
