import { readFileSync, writeFileSync, mkdirSync, statSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import esbuild from 'esbuild';

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, '..');
const srcDir = resolve(__dirname, 'src');
const outFile = resolve(repoRoot, 'assets', 'dashboard.html');
const MAX_BYTES = 500 * 1024;

function escapeClosingTag(content, tagName) {
  const re = new RegExp(`</(${tagName})`, 'gi');
  return content.replace(re, '<\\/$1');
}

function assertSelfContained(html, bytes) {
  if (!html || bytes === 0) {
    throw new Error('Generated dashboard.html is empty.');
  }
  if (bytes >= MAX_BYTES) {
    throw new Error(
      `Generated dashboard.html is ${bytes} bytes (${(bytes / 1024).toFixed(1)} KB), must be < 500 KB (${MAX_BYTES} bytes).`
    );
  }
  const checks = [
    {
      name: 'external <script src=...>',
      re: /<script\b[^>]*\bsrc\s*=/i,
    },
    {
      name: 'external <link href="http...">',
      re: /<link\b[^>]*\bhref\s*=\s*["']?(?:https?:)?\/\//i,
    },
    {
      name: 'external CSS @import url(...)',
      re: /@import\s+(?:url\s*\()?\s*["']?(?:https?:)?\/\//i,
    },
    {
      name: 'external <img/iframe/source src="http...">',
      re: /<(?:img|iframe|source|audio|video)\b[^>]*\bsrc\s*=\s*["']?(?:https?:)?\/\//i,
    },
  ];
  for (const check of checks) {
    const match = html.match(check.re);
    if (match) {
      throw new Error(`CSP violation (${check.name}): found ${match[0]}`);
    }
  }
}

async function main() {
  const template = readFileSync(resolve(srcDir, 'template.html'), 'utf8');
  const css = readFileSync(resolve(srcDir, 'styles.css'), 'utf8');

  const result = await esbuild.build({
    entryPoints: [resolve(srcDir, 'main.js')],
    bundle: true,
    minify: true,
    treeShaking: true,
    format: 'iife',
    platform: 'browser',
    target: ['es2020'],
    write: false,
    legalComments: 'none',
    logLevel: 'warning',
  });

  if (!result.outputFiles || result.outputFiles.length === 0) {
    throw new Error('esbuild produced no output files.');
  }

  const js = result.outputFiles[0].text;
  const safeCss = escapeClosingTag(css.trim(), 'style');
  const safeJs = escapeClosingTag(js.trim(), 'script');

  const styleToken = '/*__SWARMER_STYLES__*/';
  const scriptToken = '/*__SWARMER_SCRIPT__*/';
  if (!template.includes(styleToken) || !template.includes(scriptToken)) {
    throw new Error('template.html is missing required style or script placeholder.');
  }

  // Use function replacers so special '$' sequences in minified JS are never interpreted.
  const html = template
    .replace(styleToken, () => safeCss)
    .replace(scriptToken, () => safeJs);

  const bytes = Buffer.byteLength(html, 'utf8');
  assertSelfContained(html, bytes);

  mkdirSync(dirname(outFile), { recursive: true });
  writeFileSync(outFile, html, 'utf8');

  const st = statSync(outFile);
  if (!st.isFile() || st.size !== bytes) {
    throw new Error(`Output verification failed for ${outFile}`);
  }

  console.log(
    `Built assets/dashboard.html (${(st.size / 1024).toFixed(1)} KB / ${st.size} bytes; JS ${(Buffer.byteLength(safeJs, 'utf8') / 1024).toFixed(1)} KB, CSS ${(Buffer.byteLength(safeCss, 'utf8') / 1024).toFixed(1)} KB)`
  );
}

main().catch((err) => {
  console.error(err instanceof Error ? err.message : String(err));
  process.exit(1);
});
