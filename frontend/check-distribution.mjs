// Local builds have a Python backend. Standalone Node builders are checked
// separately at the image or desktop packaging boundary.
import { execFileSync } from 'node:child_process'
import { existsSync, realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { createHash } from 'node:crypto'

const root = realpathSync(fileURLToPath(new URL('..', import.meta.url)))
const key = createHash('sha256').update(root).digest('hex')
const local = existsSync(join(root, '.git/hooks/strategy-privacy.json'))
  || existsSync(join(homedir(), '.config/tick-stock-panel/libraries', key + '.json'))
  || process.env.TSP_DISTRIBUTION_RULES
if (local) {
  const windows = process.platform === 'win32'
  const python = join(root, 'backend/.venv', windows ? 'Scripts/python.exe' : 'bin/python')
  execFileSync(existsSync(python) ? python : windows ? 'python' : 'python3',
    [join(root, 'scripts/check_distribution.py'), ...process.argv.slice(2)], { stdio: 'inherit' })
}
