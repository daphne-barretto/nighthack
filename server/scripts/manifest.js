/**
 * Point the add-in manifest at whatever public HTTPS origin is serving the task pane.
 *
 * PowerPoint on the web will not load a task pane from localhost, so this must be a real
 * HTTPS URL (an ngrok tunnel is fine). Getting this wrong is the single most common way to
 * lose an hour, hence a one-command generator.
 *
 *   npm run manifest -- https://abcd-1234.ngrok-free.app
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const addinDir = path.join(__dirname, '../../addin');

const baseUrl = (process.argv[2] || '').replace(/\/+$/, '');

if (!baseUrl) {
  console.error('\n  Usage: npm run manifest -- https://<your-public-host>\n');
  process.exit(1);
}
if (!baseUrl.startsWith('https://')) {
  console.error(`\n  Refusing "${baseUrl}" — PowerPoint on the web requires an https:// origin.\n`);
  process.exit(1);
}

const template = fs.readFileSync(path.join(addinDir, 'manifest.template.xml'), 'utf8');
const out = path.join(addinDir, 'manifest.xml');
fs.writeFileSync(out, template.replaceAll('{{BASE_URL}}', baseUrl));

console.log(`\n  Wrote ${path.relative(process.cwd(), out)}`);
console.log(`  Base URL: ${baseUrl}`);
console.log('\n  Next: PowerPoint on the web → Home → Add-ins → Upload My Add-in → pick this file.\n');
