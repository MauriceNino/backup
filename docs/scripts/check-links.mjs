// Checks the links and anchors of the built site (`out/`): every internal link has to lead to a page, and every `#anchor`
// has to exist on it. Run after `next build`.
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { join, posix } from 'node:path';

const root = new URL('../out/', import.meta.url).pathname;
const basePath = (process.env.NEXT_PUBLIC_BASE_PATH || '').replace(/\/$/, '');

function* htmlFiles(directory) {
  for (const entry of readdirSync(directory)) {
    const path = join(directory, entry);
    if (statSync(path).isDirectory()) yield* htmlFiles(path);
    else if (entry.endsWith('.html') && !['404.html', '_not-found.html'].includes(entry))
      yield path;
  }
}

const pages = new Map();
for (const file of htmlFiles(root)) {
  const html = readFileSync(file, 'utf8');
  const route =
    '/' +
    file
      .slice(root.length)
      .replace(/(^|\/)index\.html$/, '$1')
      .replace(/\.html$/, '');
  const ids = new Set([...html.matchAll(/\sid="([^"]+)"/g)].map((match) => match[1]));
  const links = [...html.matchAll(/<a\s[^>]*?href="([^"]*)"/g)].map((match) =>
    match[1].replaceAll('&amp;', '&'),
  );
  pages.set(route.replace(/\/$/, '') || '/', { ids, links });
}

const problems = [];
for (const [route, { links }] of pages) {
  for (const link of new Set(links)) {
    if (/^(https?:|mailto:|tel:|data:)/.test(link)) continue;
    const [rawPath, anchor] = link.split('#');
    let path = rawPath || route;
    if (basePath && path.startsWith(basePath)) path = path.slice(basePath.length) || '/';
    if (!path.startsWith('/')) path = posix.join(route, '..', path);
    path = path.replace(/\/$/, '') || '/';
    const target = pages.get(path);
    const asset = existsSync(join(root, path));
    if (!target && !asset) {
      problems.push(`${route}: ${link} leads nowhere`);
    } else if (anchor && target && !target.ids.has(decodeURIComponent(anchor))) {
      problems.push(`${route}: ${link} has no anchor #${anchor}`);
    }
  }
}

if (problems.length) {
  console.error(problems.join('\n'));
  console.error(`\n${problems.length} broken link(s)`);
  process.exit(1);
}
console.log(`${pages.size} pages, all links and anchors are fine`);
