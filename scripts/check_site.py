"""Headless check of the built viewer (_site): every page of every work and MIDI playback.

Usage: python check_site.py SITE_DIR SHOT_DIR [work-id ...]
Set SITE_URL to check a deployed copy of SITE_DIR instead of serving it, and
BROWSER=firefox to run the checks in Playwright's Firefox instead of Chromium.
"""
import functools
import http.server
import json
import os
import sys
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

from playwright.sync_api import sync_playwright

SITE = Path(sys.argv[1]).resolve()
SHOTS = Path(sys.argv[2]).resolve()
ONLY = set(sys.argv[3:])
BROWSER = os.environ.get('BROWSER', 'chromium')
SKIP_PLAYBACK = os.environ.get('SKIP_PLAYBACK') == '1'
MEI = '{http://www.music-encoding.org/ns/mei}'
# Measure boxes reaching beyond their staves (an empty <text> once pulled them
# to the page corner; a tie or slur stretches a box over the next measures):
# ids of the measures.
STRETCHED = """() => [...document.querySelectorAll('#score rect.measure-box')].filter(r => {
  const staves = [...r.parentElement.querySelectorAll(':scope > g.staff')].map(s => s.getBBox());
  if (!staves.length) return false;
  const top = Math.min(...staves.map(b => b.y)), bottom = Math.max(...staves.map(b => b.y + b.height));
  const left = Math.min(...staves.map(b => b.x)), right = Math.max(...staves.map(b => b.x + b.width));
  const x = +r.getAttribute('x'), y = +r.getAttribute('y'), w = +r.getAttribute('width'), h = +r.getAttribute('height');
  return Math.max(top - y, y + h - bottom, left - x, x + w - right) > 50;
}).map(r => r.parentElement.id)"""


def serve():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(SITE))
    handler.log_message = lambda *a: None
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def mei_counts(path):
    root = ET.parse(path).getroot()
    return len(root.findall(f'.//{MEI}music//{MEI}measure')), len(root.findall(f'.//{MEI}zone'))


def check_playback(page, problems):
    """Exercise MIDI playback controls, sound switching, muting, and tempo scaling."""
    def wait_state(value, timeout=60000):
        page.wait_for_function(
            "s => document.getElementById('player').dataset.state === s",
            arg=value, timeout=timeout,
        )

    page.evaluate("() => { location.hash = '#part1_01/1'; }")
    page.wait_for_function(
        "() => document.getElementById('player').dataset.work === 'part1_01' && !!document.querySelector('#score svg')",
        timeout=60000,
    )
    page.check('#playback')
    if not page.is_visible('#player'):
        problems.append('playback toolbar did not become visible when #playback checked')
        return
    tempo_menu_hidden = page.eval_on_selector('.tempo-menu', 'el => el.hidden')
    if not tempo_menu_hidden:
        problems.append('.tempo-menu should be hidden when work has no tempo guide')
    page.click('#play')
    wait_state('playing', timeout=90000)
    page.wait_for_function(
        "() => Number(document.getElementById('player').dataset.position) > 0",
        timeout=30000,
    )
    sounds = json.loads(page.get_attribute('#player', 'data-sounds') or '{}')
    if sounds != {'0': 19, '1': 19}:
        problems.append(f'unexpected opening MIDI sounds: {sounds}')
    # Pause, adjust tempo, verify data-bpm scales, then Stop.
    page.click('#play')
    wait_state('paused')
    bpm_100 = float(page.get_attribute('#player', 'data-bpm') or '0')
    page.fill('#tempo-number', '150')
    page.dispatch_event('#tempo-number', 'change')
    bpm_150 = float(page.get_attribute('#player', 'data-bpm') or '0')
    if bpm_100 <= 0 or abs(bpm_150 - bpm_100 * 1.5) > 0.5:
        problems.append(f'tempo scaling failed: 100%={bpm_100}, 150%={bpm_150}')
    page.fill('#tempo-number', '100')
    page.dispatch_event('#tempo-number', 'change')
    page.click('#stop')
    wait_state('idle')
    page.uncheck('#playback')
    print(f'playback check ok: sounds={sounds}, bpm100={bpm_100}, bpm150={bpm_150}')


def main():
    server = None if os.environ.get('SITE_URL') else serve()
    base = os.environ.get('SITE_URL') or f'http://127.0.0.1:{server.server_address[1]}/'
    works = json.loads((SITE / 'works.json').read_text())['works']
    problems, console = [], []
    with sync_playwright() as p:
        browser = getattr(p, BROWSER).launch()
        context = browser.new_context(viewport={'width': 1400, 'height': 1000})
        page = context.new_page()
        page.on('console', lambda m: m.type == 'error' and console.append(m.text))
        page.on('pageerror', lambda e: console.append(f'pageerror: {e}'))
        page.on('requestfailed', lambda r: console.append(f'requestfailed: {r.url} {r.failure}'))
        page.on('response', lambda r: r.status >= 400 and console.append(f'HTTP {r.status}: {r.url}'))
        page.goto(base)
        if any(w.get('mei') for w in works):
            page.wait_for_selector('#score svg', timeout=60000)
        else:
            page.wait_for_selector('#work:not([disabled])', timeout=60000)
        for work in works:
            if ONLY and work['id'] not in ONLY:
                continue
            page.evaluate("id => { location.hash = '#' + id; }", work['id'])
            if not work.get('mei'):
                page.wait_for_function("t => document.getElementById('work-title').textContent.includes(t)", arg=work['label'])
                msg = page.inner_text('#score')
                print(f"{work['id']}: pending -> {msg!r}")
                continue
            page.wait_for_function("t => document.getElementById('work-title').textContent.startsWith(t) && document.querySelector('#score svg')", arg=work['label'] + ':', timeout=60000)
            measures, zones = mei_counts(SITE / work['mei'])
            rendered, seen_pages = set(), 0
            while True:
                label = page.inner_text('#page-label')
                printed = label.split(' (')[0]
                page.wait_for_function(
                    "p => { const l = document.getElementById('facs-label').textContent; return (l.startsWith(p + ' ·') && !l.includes('loading')) || !document.getElementById('facs-error').hidden; }",
                    arg=printed, timeout=60000)
                if page.is_visible('#facs-error'):
                    problems.append(f"{work['id']} {printed}: {page.inner_text('#facs-error')}")
                ids = page.eval_on_selector_all('#score g.measure', 'els => els.map(e => e.id)')
                zone_ids = page.eval_on_selector_all('#zones rect', 'els => els.map(e => e.dataset.measure)')
                if sorted(ids) != sorted(zone_ids):
                    problems.append(f"{work['id']} {printed}: {len(ids)} measures rendered, {len(zone_ids)} zones")
                stretched = page.evaluate(STRETCHED)
                if stretched:
                    problems.append(f"{work['id']} {printed}: measure boxes beyond their staves: {', '.join(stretched)}")
                if page.evaluate("() => document.getElementById('facs-image').naturalWidth") == 0:
                    problems.append(f"{work['id']} {printed}: facsimile image empty")
                rendered.update(ids)
                seen_pages += 1
                if page.is_disabled('#next'):
                    break
                page.click('#next')
                page.wait_for_function("l => document.getElementById('page-label').textContent !== l", arg=label)
            ok = len(rendered) == measures == zones
            print(f"{work['id']}: {seen_pages} pages, {len(rendered)} measures rendered, MEI {measures} measures / {zones} zones {'ok' if ok else 'MISMATCH'}")
            if not ok:
                problems.append(f"{work['id']}: rendered {len(rendered)}, MEI {measures}/{zones}")
            print(f"   {page.locator('#annots > li').count()} notes")

        if (not ONLY or 'part1_01' in ONLY) and any(w['id'] == 'part1_01' and w.get('mei') for w in works):
            # Deep link, settings.
            page.evaluate("() => { location.hash = '#part1_01/1'; }")
            page.wait_for_function("() => document.getElementById('status').textContent.startsWith('Part I, No. 1, measure 1')", timeout=30000)
            page.wait_for_function("() => document.getElementById('facs-label').textContent.startsWith('DdT p. 5 ·') && !document.getElementById('facs-label').textContent.includes('loading')", timeout=60000)
            pinned = page.locator('#score .is-pinned').count(), page.locator('#zones rect.is-pinned').count()
            print('deep link #part1_01/1:', page.inner_text('#page-label'), '· pinned score/zone nodes:', pinned)
            if not page.inner_text('#page-label').startswith('DdT p. 5 ') or 0 in pinned:
                problems.append('#part1_01/1 did not pin measure 1 on DdT p. 5')
            page.check('#mark-notes')
            page.check('#measure-boxes')
            noted = page.locator('#score .is-noted').count()
            boxes = page.locator('#score rect.measure-box').count()
            zone_notes = page.locator('#zones rect.has-note').count()
            print(f'mark notes: {noted} highlighted nodes; boxes: {boxes}; noted zones: {zone_notes}')
            page.reload()
            page.wait_for_selector('#score svg', timeout=60000)
            kept = page.is_checked('#mark-notes') and page.is_checked('#measure-boxes')
            print('settings kept after reload:', kept)
            if not kept:
                problems.append('settings not remembered')
            page.set_viewport_size({'width': 1000, 'height': 900})
            page.wait_for_timeout(500)
            SHOTS.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(SHOTS / 'viewer-1000.png'))
            page.set_viewport_size({'width': 390, 'height': 844})
            page.wait_for_timeout(300)
            overflow = page.evaluate('() => document.documentElement.scrollWidth - window.innerWidth')
            print('phone width horizontal overflow (px):', overflow)
            if overflow > 0:
                problems.append(f'horizontal overflow {overflow}px at 390px')
            page.screenshot(path=str(SHOTS / 'viewer-390.png'))
            if not SKIP_PLAYBACK:
                page.set_viewport_size({'width': 1400, 'height': 1000})
                check_playback(page, problems)
        browser.close()
    if server:
        server.shutdown()
    print('console errors:', len(console))
    for line in console[:20]:
        print('  ', line[:300])
    print('problems:', len(problems))
    for line in problems:
        print('  ', line)
    return 1 if problems or console else 0


if __name__ == '__main__':
    sys.exit(main())
