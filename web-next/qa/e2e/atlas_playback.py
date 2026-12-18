#!/usr/bin/env python3
"""Measure atlas playback on an existing loopback server with real Chromium.

Example: python -B qa/e2e/atlas_playback.py --output <new-output-dir>
The output directory must be new and on D:. Playwright and Edge (or Chromium)
are required. Screenshots need visual inspection. Only GET/HEAD requests to
loopback are allowed. No page scripts are injected or application state forced.
"""
import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit


def summary(values):
    values = sorted(values)
    if not values:
        return None
    return {"count": len(values), "min": round(values[0], 1),
            "median": round(statistics.median(values), 1),
            "p95": round(values[min(len(values)-1, int((len(values)-1)*.95))], 1),
            "max": round(values[-1], 1)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:8912/atlas/?level=province&year=1954')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--seconds', type=float, default=15)
    parser.add_argument('--executable', default=os.environ.get('CTAMAP_BROWSER_EXECUTABLE', '').strip() or None)
    parser.add_argument('--headed', action='store_true')
    args = parser.parse_args()
    target = urlsplit(args.url)
    if target.scheme != 'http' or target.hostname not in {'127.0.0.1', 'localhost', '::1'} or target.username or target.password:
        parser.error('URL must be unauthenticated loopback HTTP')
    output = args.output.resolve()
    if output.drive.lower() != 'd:':
        parser.error('output must be on D:')
    if args.seconds <= 0:
        parser.error('seconds must be positive')
    output.mkdir(parents=True, exist_ok=False)
    os.environ['TEMP'] = os.environ['TMP'] = str(output)
    from playwright.sync_api import sync_playwright
    result = {'url': args.url, 'seconds': args.seconds, 'events': [], 'requests': [],
              'errors': [], 'blocked_requests': [], 'trace_frame_events': {}}
    started = time.monotonic()
    def now():
        return round((time.monotonic() - started) * 1000, 1)
    try:
        with sync_playwright() as p:
            launch_kwargs = {'headless': not args.headed, 'args': ['--disable-background-networking']}
            if args.executable:
                launch_kwargs['executable_path'] = args.executable
            browser = p.chromium.launch(**launch_kwargs)
            result['browser_version'] = browser.version
            context = browser.new_context(viewport={'width': 1440, 'height': 900}, locale='zh-CN', accept_downloads=False)
            def guard(route):
                req = route.request
                parsed = urlsplit(req.url)
                if parsed.scheme in ('data', 'blob', 'about') or (parsed.scheme == 'http' and parsed.hostname in {'127.0.0.1', 'localhost', '::1'} and parsed.port == target.port and req.method in {'GET', 'HEAD'}):
                    route.continue_()
                else:
                    result['blocked_requests'].append({'method': req.method, 'url': req.url})
                    route.abort()
            context.route('**/*', guard)
            page = context.new_page()
            page.on('console', lambda m: result['errors'].append({'at_ms': now(), 'console': m.text}) if m.type == 'error' else None)
            page.on('pageerror', lambda e: result['errors'].append({'at_ms': now(), 'pageerror': str(e)}))
            def finished(req):
                timing = req.timing
                start = timing.get('requestStart', -1)
                end = timing.get('responseEnd', -1)
                result['requests'].append({'at_ms': now(), 'url': req.url, 'method': req.method,
                    'duration_ms': round(end - start, 1) if start >= 0 and end >= 0 else None,
                    'timing': timing, 'status': req.response().status if req.response() else None})
            page.on('requestfinished', finished)
            page.on('requestfailed', lambda r: result['requests'].append({'at_ms': now(), 'url': r.url, 'method': r.method, 'failure': r.failure}))
            cdp = context.new_cdp_session(page)
            trace = []
            cdp.on('Tracing.dataCollected', lambda event: trace.extend(event.get('value', [])))
            page.goto(args.url, wait_until='domcontentloaded', timeout=30000)
            page.locator('.stage__year-num').wait_for(timeout=30000)
            page.wait_for_function("() => !document.querySelector('.stage__loading, .stage__progress') && document.querySelectorAll('.map__units path.unit').length > 0", timeout=60000)
            def state(label):
                s = {'label': label, 'at_ms': now(), 'year': page.locator('.stage__year-num').inner_text().strip(),
                     'range': page.locator('.timeline__range').input_value(), 'url': page.url,
                     'play_label': page.locator('.timeline__play').get_attribute('aria-label'),
                     'units': page.locator('.map__units path.unit').count(),
                     'loading': page.locator('.stage__loading, .stage__progress').count() > 0}
                result['events'].append(s)
                return s
            initial = state('initial')
            page.screenshot(path=str(output / 'initial.png'))
            cdp.send('Tracing.start', {'categories': 'toplevel,devtools.timeline,disabled-by-default-devtools.timeline.frame', 'transferMode': 'ReportEvents'})
            page.get_by_role('button', name='播放年份变化').click()
            play_start = now()
            state('play_clicked')
            page.screenshot(path=str(output / 'playing.png'))
            last = None
            deadline = time.monotonic() + args.seconds
            while time.monotonic() < deadline:
                sample = page.evaluate("""() => ({
                    year: document.querySelector('.stage__year-num')?.textContent.trim(),
                    range: document.querySelector('.timeline__range')?.value,
                    units: document.querySelectorAll('.map__units path.unit').length,
                    loading: !!document.querySelector('.stage__loading, .stage__progress'),
                    url: location.href
                })""")
                key = (sample['year'], sample['range'], sample['loading'], sample['units'])
                if key != last:
                    sample.update(label='sample', at_ms=now())
                    result['events'].append(sample)
                    last = key
                page.wait_for_timeout(75)
            state('before_pause')
            page.locator('.timeline__play').click()
            paused = state('paused')
            cdp.send('Tracing.end')
            page.screenshot(path=str(output / 'paused.png'))
            page.wait_for_timeout(2500)
            after_wait = state('pause_wait')
            thread_names = {(e.get('pid'), e.get('tid')): e.get('args', {}).get('name')
                            for e in trace if e.get('name') == 'thread_name'}
            main_events = [e for e in trace if thread_names.get((e.get('pid'), e.get('tid'))) == 'CrRendererMain']
            task_events = [e for e in main_events if e.get('name') in ('RunTask', 'ThreadControllerImpl::RunTask') and e.get('dur', 0) > 0]
            tasks = [e['dur'] / 1000 for e in task_events if e['dur'] >= 50000]
            result['renderer_long_tasks_ms'] = summary(tasks)
            result['renderer_main_threads_seen'] = sum(name == 'CrRendererMain' for name in thread_names.values())
            result['renderer_tasks_seen'] = len(task_events)
            result['renderer_long_event_names'] = sorted({e.get('name') for e in main_events if e.get('dur', 0) >= 50000})
            result['playback_advanced'] = int(paused['range']) > int(initial['range'])
            by_name = {}
            for event in trace:
                name = event.get('name', '')
                if name in {'DrawFrame', 'BeginFrame', 'DroppedFrame', 'FramePresented', 'ActivateLayerTree'} and 'ts' in event:
                    by_name.setdefault(name, []).append(event['ts'])
            for name, stamps in by_name.items():
                stamps.sort()
                result['trace_frame_events'][name] = {'events': len(stamps), 'interval_ms': summary([(b-a)/1000 for a,b in zip(stamps, stamps[1:]) if b > a])}
            result['play_start_ms'] = play_start
            result['pause_stable'] = paused['year'] == after_wait['year'] and paused['range'] == after_wait['range']
            slider = page.get_by_role('slider', name='选择年份')
            slider.focus()
            slider.press('ArrowRight')
            page.wait_for_timeout(2000)
            switched = state('manual_next_year')
            result['manual_switch_changed'] = switched['range'] != after_wait['range']
            page.screenshot(path=str(output / 'manual-year.png'))
            context.close()
            browser.close()
    except Exception as exc:
        result['fatal'] = f'{type(exc).__name__}: {exc}'
    (output / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'result_file': str(output / 'result.json'), 'fatal': result.get('fatal'),
                      'pause_stable': result.get('pause_stable'),
                      'manual_switch_changed': result.get('manual_switch_changed'),
                      'frame_events': result['trace_frame_events'],
                      'renderer_long_tasks_ms': result.get('renderer_long_tasks_ms'),
                      'request_count': len(result['requests']), 'errors': result['errors']}, ensure_ascii=True, indent=2))
    return 2 if 'fatal' in result else (1 if not all(result.get(k) for k in ('playback_advanced', 'pause_stable', 'manual_switch_changed')) else 0)


if __name__ == '__main__':
    sys.exit(main())
