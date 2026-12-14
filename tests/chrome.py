"""Shared harness of the headless Chrome tests.

A test generates a page, injects a probe script before </body>, loads it in
headless Chrome and reads what the probe wrote into <title>. The window size
is always passed: Chrome's default 800x600 puts tables under the detail panel
and a click hit-test misses them."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent


def chrome_binaire(test):
    """The Chrome binary; without one, the test is skipped (exit 0)."""
    for nom in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'chrome'):
        if shutil.which(nom):
            return nom
    print(f'{test} : skipped (no Chrome binary found)')
    sys.exit(0)


def generer(source, page, *options):
    """Render `source` to the page `page` with mcdview."""
    subprocess.run([str(RACINE / 'mcdview.py'), str(source), '-o', str(page), *options],
                   check=True, capture_output=True)


def injecter(page, sonde):
    """Insert the probe script before </body>."""
    page.write_text(page.read_text().replace('</body>', sonde + '</body>'))


def titre(binaire, url, budget, *options, timeout=60):
    """The page title once `budget` ms of virtual time have run, '' if none."""
    sortie = subprocess.run(
        [binaire, '--headless=new', '--disable-gpu', '--no-sandbox', *options,
         '--window-size=1600,900', f'--virtual-time-budget={budget}', '--dump-dom', url],
        capture_output=True, text=True, timeout=timeout).stdout
    m = re.search(r'<title>(.*?)</title>', sortie, re.S)
    return m.group(1) if m else ''


def mesure(binaire, url, budget, *options, timeout=60):
    """(the JSON object the probe wrote into the title or None, the raw title
    for a failure message)."""
    t = titre(binaire, url, budget, *options, timeout=timeout)
    return (json.loads(t) if t.startswith('{') else None), t
