#!/usr/bin/env python3
"""heavy-queue's lock on Linux: runs one command while holding the machine's one heavy slot.

    heavy.sh [--exclusive] [--name TEXT] [--estimate 90s|10m|2h] [--thread TITLE] COMMAND [ARGUMENTS...]
    heavy.sh --detach [--log FILE] [the same options] COMMAND [ARGUMENTS...]
    heavy.sh --status

The lock of heavy.cmd (lock/README.md) for a Linux machine, without travel: a Linux machine's jobs stay on it.
Heavy jobs (builds, test runs, links, benchmarks) run one at a time; --exclusive (benchmarks and every timing
run) takes the same slot, then waits until the machine is otherwise idle and holds the quiet flag while it runs.
One argument after the options is a shell command line, run by bash -c ("make -j32 && make test"); several are a
program and its arguments, run as they are.

The slot is an flock on ROOT/slot.lock: the kernel frees it when its holder dies, so a killed job never leaves
the machine locked. Waiters wait in ROOT/queue, one file per waiting process (a dead waiter's file is dropped),
in heavy.cmd's order. The holder is in ROOT/holder.json. The command runs with HEAVY_QUEUE_HELD set (and the
config's heldVariable), so a heavy script it calls runs at once instead of waiting for its own parent. The exit
code is the command's.
"""

import ctypes
import datetime
import fcntl
import glob
import html
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SCRIPT = os.path.realpath(__file__)
REPOSITORY = os.path.dirname(os.path.dirname(SCRIPT))
USAGE = ('usage: heavy.sh [--detach [--log FILE]] [--exclusive] [--name TEXT] [--estimate 90s|10m|2h] '
         '[--thread TITLE] COMMAND [ARGUMENTS...]  |  heavy.sh --status')


def say(text):
    sys.stderr.write('heavy: ' + text + '\n')
    sys.stderr.flush()


def refuse(text, code=2):
    say(text)
    sys.exit(code)


# config.json in the repository's root (kept out of git; HEAVY_QUEUE_CONFIG names another file): the settings of
# lock/README.md that a machine without travel has, with their defaults (the data folder's is the user's state
# folder here).
CONFIG_FILE = os.environ.get('HEAVY_QUEUE_CONFIG') or os.path.join(REPOSITORY, 'config.json')
config = {}
if os.path.exists(CONFIG_FILE):
    try:
        with open(CONFIG_FILE, encoding='utf-8-sig') as config_text:
            config = json.load(config_text)
    except (OSError, ValueError) as error:
        refuse(f'{CONFIG_FILE} is not valid JSON: {error}', 1)
    if not isinstance(config, dict):
        refuse(f'{CONFIG_FILE} is not a JSON object.', 1)


def setting(key, default):
    value = config.get(key)
    return default if value is None or value == '' else value


def path_setting(key, default):
    return os.path.abspath(os.path.expanduser(str(setting(key, default))))


ROOT = path_setting('root', os.path.join(os.environ.get('XDG_STATE_HOME') or '~/.local/state', 'heavy-queue'))
MACHINE = str(setting('machine', socket.gethostname()))
HOLD_FILE = path_setting('holdFile', os.path.join(ROOT, 'hold.txt'))
QUIET_FLAG = path_setting('quietFlag', os.path.join(ROOT, 'quiet.flag'))
HELD_VARIABLE = str(setting('heldVariable', ''))
TITLE = str(setting('title', f'{MACHINE} heavy slot'))
IDLE_LOAD = float(setting('idleLoad', 15))
IDLE_SECONDS = int(setting('idleSeconds', 20))
SHORTEST_FIRST = bool(setting('shortestFirst', True))
UNKNOWN_ESTIMATE = int(setting('unknownEstimate', 3600))
PRIORITY_PATHS = [str(p) for p in setting('priorityPaths', [])]
PRIORITY_PATTERN = str(setting('priorityPattern', ''))
COMPUTER = str(setting('computer', ''))
QUEUE_DIR = os.path.join(ROOT, 'queue')
HOLDER_FILE = os.path.join(ROOT, 'holder.json')
SLOT_FILE = os.path.join(ROOT, 'slot.lock')
HISTORY_FILE = os.path.join(ROOT, 'history.tsv')
DETACHED_DIR = os.path.join(ROOT, 'detached')
# (what a detached job's environment leaves out, as a travelling job's does on Windows: it waits on disk)
SECRET = re.compile(r'token|secret|passw|apikey|api_key|credential|auth|cookie|private|session_key', re.IGNORECASE)
TICKET = re.compile(r'^(\d{20})-(\d+)-e(\d+)(-p)?\.json$')


# Processes, from /proc.

def proc_stat(pid):
    """The fields of /proc/PID/stat after the command name (its state first), or None: no such process."""
    try:
        with open(f'/proc/{pid}/stat', 'rb') as stat:
            data = stat.read()
    except OSError:
        return None
    return data[data.rindex(b')') + 2:].split() # (the name may hold spaces and parentheses)


def start_of(pid):
    fields = proc_stat(pid)
    return int(fields[19]) if fields else None


def alive(pid, start=None):
    """Whether process pid lives and, when its start time is given, is still that process: a pid is reused."""
    fields = proc_stat(pid) if pid and pid > 0 else None
    return bool(fields) and fields[0] != b'Z' and (start is None or int(fields[19]) == start)


def descendants(pid):
    children = {}
    for entry in os.listdir('/proc'):
        if entry.isdigit():
            fields = proc_stat(entry)
            if fields:
                children.setdefault(int(fields[1]), []).append(int(entry))
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def signal_tree(pid, number):
    """Signals every process below pid. One that left the tree (a daemon, such as a compile server) is not its job's."""
    for child in descendants(pid):
        try:
            os.kill(child, number)
        except OSError:
            pass


try:
    PRCTL = ctypes.CDLL(None, use_errno=True).prctl
except (OSError, AttributeError):
    PRCTL = None


# Files that several processes read and write: each is written whole under a new name and renamed over the old
# one, so a reader sees the old file or the new one, never half of one.

def drop(path):
    try:
        os.remove(path)
    except OSError:
        pass


def read_text(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as text:
            return text.read()
    except OSError:
        return None


def read_json(path):
    text = read_text(path)
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def write_atomic(path, text, mode=0o644):
    temp = f'{path}.{os.getpid()}.tmp'
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, mode), 'w', encoding='utf-8') as out:
        out.write(text)
    os.replace(temp, path)


def under(path, folder):
    path = os.path.abspath(path).rstrip('/') + '/'
    return path.startswith(os.path.abspath(os.path.expanduser(folder)).rstrip('/') + '/')


# Times as the pages show them.

def iso(t):
    return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec='seconds')


def local(t):
    """history.tsv's times: this machine's, without an offset, as heavy.cmd writes them."""
    return datetime.datetime.fromtimestamp(t).strftime('%Y-%m-%dT%H:%M:%S')


def clock(t):
    return time.strftime('%H:%M:%S', time.localtime(t))


def short_time(t):
    moment = datetime.datetime.fromtimestamp(t)
    return moment.strftime('%H:%M' if moment.date() == datetime.date.today() else '%m-%d %H:%M')


def duration(seconds):
    s = max(0, int(round(seconds)))
    if s >= 3600:
        return f'{s // 3600}h {s % 3600 // 60:02d}m'
    if s >= 60:
        return f'{s // 60}m {s % 60:02d}s'
    return f'{s}s'


def parse_seconds(text):
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([smh]?)', text)
    return int(float(match.group(1)) * {'': 1, 's': 1, 'm': 60, 'h': 3600}[match.group(2)]) if match else None


# Who started a job: the thread it names (--thread TITLE, else HEAVY_QUEUE_THREAD), else its folder.

def who(cwd):
    """A folder as the pages show it: a Claude Code worktree's name, else its last two parts."""
    match = re.search(r'/\.claude/worktrees/([^/]+)', cwd)
    if match:
        return match.group(1)
    parts = [p for p in cwd.split('/') if p]
    return '/'.join(parts[-2:]) if len(parts) >= 2 else cwd


def owner(record):
    return record.get('thread') or who(record.get('cwd', ''))


def plain_title(title):
    """A thread's plain title: no quotes or backslashes (a shell's escaped quotes once became part of a title), no
    icon in front, one line."""
    title = re.sub(r'^\s*(⏳|⚙️?)\s*', '', re.sub(r'[\\"]', '', title or ''))
    return re.sub(r'[\t\r\n]+', ' ', title).strip()


def job_session():
    """The Claude session that started the job: HEAVY_QUEUE_SESSION when set, else the desktop app's session id,
    which every command a session runs inherits; '' when neither is set."""
    session = os.environ.get('HEAVY_QUEUE_SESSION') or os.environ.get('CLAUDE_CODE_HOST_SESSION_ID') or ''
    return session if re.fullmatch(r'[\w-]{1,100}', session) else ''


def session_title(session):
    """The title of a session of the Claude desktop app, from the app's record of it (SESSION.json under a
    claude-code-sessions folder of its data), or ''."""
    if not session:
        return ''
    home = os.path.expanduser('~/.config')
    folders = glob.glob(os.path.join(glob.escape(home), 'Claude*', 'claude-code-sessions'))
    folders += glob.glob(os.path.join(glob.escape(home), 'Claude*', '*', 'claude-code-sessions'))
    for folder in folders:
        for depth in ('', '*', os.path.join('*', '*')):
            for path in glob.glob(os.path.join(glob.escape(folder), depth, session + '.json')):
                record = read_json(path)
                if isinstance(record, dict) and isinstance(record.get('title'), str):
                    return plain_title(record['title'])
    return ''


# Time estimates, as heavy.cmd makes them: what the job gave with --estimate; else the median of the last 5
# successful runs with the same name; else of the same thread's last 5; else of the same kind's. A name is the
# label's first three words in lower case, a path among them cut to its last two parts and every number counted
# alike, so the same script from another folder, or another numbered run, is the same job.

def estimate_key(label):
    words = []
    for word in label.lower().split()[:3]:
        word = word.strip('"\'')
        parts = [p for p in re.split(r'[\\/]', word) if p]
        if len(parts) >= 2:
            word = parts[-2] + '/' + parts[-1]
        words.append(re.sub(r'\d+', '#', word))
    return ' '.join(words)


def history_lines(count):
    """history.tsv's last count lines: the recent past is enough, and keeps each page write quick."""
    try:
        with open(HISTORY_FILE, 'rb') as history:
            history.seek(0, os.SEEK_END)
            start = max(0, history.tell() - count * 400)
            history.seek(start)
            lines = history.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return []
    return (lines[1:] if start else lines)[-count:]


ESTIMATOR = None


def estimate(record):
    """(seconds, basis) or None when nothing is known."""
    global ESTIMATOR
    if record.get('given') is not None:
        return record['given'], 'given'
    if ESTIMATOR is None:
        ESTIMATOR = {'name': {}, 'thread': {}, 'kind': {}}
        for line in history_lines(3000):
            f = line.lstrip('﻿').split('\t')
            if len(f) < 7 or f[3] != '0':
                continue
            try:
                run = (datetime.datetime.fromisoformat(f[2]) - datetime.datetime.fromisoformat(f[1])).total_seconds()
            except ValueError:
                continue
            thread = f[7] if len(f) >= 8 and f[7] else who(f[5])
            for basis, key in (('name', estimate_key(f[6])), ('thread', thread), ('kind', f[4])):
                ESTIMATOR[basis].setdefault(key, []).append(run)
    for basis, key in (('name', estimate_key(record['label'])), ('thread', owner(record)), ('kind', record['kind'])):
        runs = ESTIMATOR[basis].get(key)
        if runs:
            last = sorted(runs[-5:])
            middle = len(last) // 2
            return int(last[middle] if len(last) % 2 else (last[middle - 1] + last[middle]) / 2), basis
    return None


# The line.

def queue_order():
    """The waiting jobs in the line's order, heavy.cmd's: with shortestFirst (the default), the job with the smallest
    estimate plus the time it was queued goes first, so a shorter job passes a longer one and every second a job
    waits counts as a second off its estimate (a long job passes everything queued after it once it has waited its
    own length, so nobody starves); without it, first come, first served. A priority job goes before every other.
    A ticket's name holds all of it (ROOT/queue/NANOSECONDS-PID-eSECONDS[-p].json), so the order depends on nothing
    that changes. A dead waiter's ticket is dropped."""
    tickets = []
    try:
        names = os.listdir(QUEUE_DIR)
    except OSError:
        return tickets
    for name in names:
        match = TICKET.match(name)
        if not match:
            continue
        path = os.path.join(QUEUE_DIR, name)
        pid = int(match.group(2))
        record = read_json(path)
        if not alive(pid, (record or {}).get('start')):
            drop(path)
            continue
        if not record:
            continue
        queued = int(match.group(1)) / 1e9
        key = (-1e12 if match.group(4) else 0) + (int(match.group(3)) + queued if SHORTEST_FIRST else queued)
        tickets.append({'path': path, 'pid': pid, 'id': f'{match.group(1)}-{pid}', 'key': key, 'record': record})
    tickets.sort(key=lambda t: (t['key'], t['id']))
    return tickets


def live_holder():
    record = read_json(HOLDER_FILE)
    return record if record and alive(record.get('pid'), record.get('start')) else None


def hold_reason(running_pid=0):
    """What holds the line besides the slot itself, or '': the hold file's line 1 when it is not "HOLD: no", or the
    quiet flag while its holder lives. The flag of the job running now (an --exclusive job holds it) does not count
    when that job's pid is given: it holds the slot anyway."""
    text = read_text(HOLD_FILE)
    first = text.lstrip('﻿').splitlines()[0].strip() if text and text.strip() else ''
    if first and first != 'HOLD: no':
        return f"{os.path.basename(HOLD_FILE)} line 1 is '{first}'"
    text = read_text(QUIET_FLAG)
    if text is None:
        return ''
    match = re.search(r'heavy pid (\d+)', text)
    if match and (int(match.group(1)) == running_pid or not alive(int(match.group(1)))):
        return ''
    return f'{os.path.basename(QUIET_FLAG)} exists'


def line_up():
    """The running job and the waiting ones, each with its estimate and when it should start and be done: now, or
    when the job before it should be done (unknown once a job in the line has no estimate, or while the line is
    held). An exclusive job's wait for an idle machine is not foreseen."""
    now = time.time()
    holder = live_holder()
    held = hold_reason(holder['pid'] if holder else 0)
    running = None
    next_start = now
    if holder:
        running = {'record': holder, 'estimate': estimate(holder), 'done': None}
        if running['estimate']:
            running['done'] = max(holder['since'] + running['estimate'][0], now) # (over its estimate: done any moment)
            next_start = running['done']
        else:
            next_start = None
    if held:
        next_start = None
    waiting = []
    for ticket in queue_order():
        job = {'record': ticket['record'], 'estimate': estimate(ticket['record']), 'starts': next_start, 'done': None,
               'pid': ticket['pid']}
        if next_start is not None:
            next_start = next_start + job['estimate'][0] if job['estimate'] else None
            job['done'] = next_start
        waiting.append(job)
    return {'now': now, 'running': running, 'waiting': waiting, 'held': held}


def estimate_text(e):
    return f'{duration(e[0])} ({e[1]})' if e else ''


def describe(record):
    return f"{record['label']} ({owner(record)}), pid {record['pid']}"


def show_status():
    view = line_up()
    now = view['now']
    print(f'{TITLE}: {ROOT}')
    running = view['running']
    if running:
        r = running['record']
        text = f"running: {describe(r)}, {r['kind']}, since {clock(r['since'])} ({duration(now - r['since'])})"
        if running['estimate']:
            text += f", estimate {estimate_text(running['estimate'])}, done ~{short_time(running['done'])}"
        print(text)
    else:
        print('running: nothing (the slot is free)')
    if view['held']:
        print(f"held: {view['held']}: no job starts until it is released")
    print(f"waiting: {len(view['waiting'])}")
    for n, job in enumerate(view['waiting'], 1):
        r = job['record']
        text = f"  {n}. {describe(r)}, {r['kind']}, queued {clock(r['queued'])} ({duration(now - r['queued'])})"
        if job['estimate']:
            text += f", estimate {estimate_text(job['estimate'])}"
        if job['starts'] is not None:
            text += f", runs ~{short_time(job['starts'])}" + (f" - ~{short_time(job['done'])}" if job['done'] else '')
        print(text)


PAGE_STYLE = """:root { --bg: #fff; --fg: #1a1a1a; --muted: #666; --line: #ddd; --head: #f3f3f3; --ok: #1a7f37; --bad: #c62828; --ex: #8250df; --hv: #0969da; }
@media (prefers-color-scheme: dark) { :root { --bg: #161616; --fg: #e6e6e6; --muted: #999; --line: #333; --head: #222; --ok: #4ac26b; --bad: #ff6b6b; --ex: #b392f0; --hv: #58a6ff; } }
body { background: var(--bg); color: var(--fg); font: 14px/1.4 system-ui, sans-serif; margin: 16px; }
h1 { font-size: 18px; margin: 0 0 4px; } h2 { font-size: 15px; margin: 20px 0 6px; }
.muted, .none { color: var(--muted); } table { border-collapse: collapse; width: 100%; }
th, td { border-bottom: 1px solid var(--line); padding: 4px 8px; text-align: left; vertical-align: top; }
th { background: var(--head); font-weight: 600; } td.cmd { font-family: Consolas, monospace; font-size: 12px; word-break: break-all; }
.kind.exclusive { color: var(--ex); font-weight: 600; } .kind.heavy { color: var(--hv); } .ok { color: var(--ok); } .bad { color: var(--bad); font-weight: 600; }"""

PAGE_SCRIPT = """function d(s) { s = Math.max(0, Math.floor(s)); var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  return h ? h + 'h ' + String(m).padStart(2, '0') + 'm' : m ? m + 'm ' + String(x).padStart(2, '0') + 's' : x + 's'; }
function tick() { document.querySelectorAll('[data-since]').forEach(function (e) { e.textContent = d((Date.now() - new Date(e.dataset.since)) / 1000); }); }
tick(); setInterval(tick, 1000);"""


def md_text(text):
    return text.replace('`', "'").replace('|', '/')


def write_pages():
    """ROOT/status.html (reloads every 5 s), status.md and status.json, as heavy.cmd writes them: the running job,
    the line and the last finished jobs, written again whenever a job queues, starts or finishes. With
    ROOT/publish.txt, status.json goes to the board too. The pages are a view: a failed write never stops a job."""
    global ESTIMATOR
    try:
        ESTIMATOR = None
        view = line_up()
        now = view['now']
        e = html.escape
        rows, md, running = [], [], None
        if view['running']:
            r, est = view['running']['record'], view['running']['estimate']
            done = view['running']['done']
            running = {'kind': r['kind'], 'thread': owner(r), 'folder': who(r['cwd']), 'label': r['label'], 'since': iso(r['since'])}
            if est:
                running.update(estimate=est[0], basis=est[1], done=iso(done))
            done_text = '~' + short_time(done) if est else ''
            rows.append(f"<tr><td class='kind {r['kind']}'>{r['kind']}</td><td>{e(owner(r))}</td><td class='cmd'>{e(r['label'])}</td>"
                        f"<td>{clock(r['since'])}</td><td class='run' data-since='{iso(r['since'])}'></td><td>{estimate_text(est)}</td>"
                        f"<td>{done_text}</td><td>{r['pid']}</td></tr>")
            md.append(f"| {r['kind']} | {owner(r)} | `{md_text(r['label'])}` | {short_time(r['since'])} | "
                      f"{duration(now - r['since'])} | {estimate_text(est)} | {done_text} |")
        else:
            rows.append("<tr><td colspan='8' class='none'>free</td></tr>")
            md.append('| free | | | | | | |')
        queue, queue_rows, queue_md = [], [], []
        for n, job in enumerate(view['waiting'], 1):
            r, est = job['record'], job['estimate']
            entry = {'kind': r['kind'], 'thread': owner(r), 'folder': who(r['cwd']), 'label': r['label'], 'since': iso(r['queued'])}
            if est:
                entry.update(estimate=est[0], basis=est[1])
            start_text = ''
            if job['starts'] is not None:
                entry['starts'] = iso(job['starts'])
                start_text = '~' + short_time(job['starts'])
                if job['done']:
                    entry['done'] = iso(job['done'])
                    start_text += ' - ~' + short_time(job['done'])
            elif view['held']:
                start_text = 'held'
            queue.append(entry)
            queue_rows.append(f"<tr><td>{n}</td><td class='kind {r['kind']}'>{r['kind']}</td><td>{e(owner(r))}</td>"
                              f"<td class='cmd'>{e(r['label'])}</td><td>{clock(r['queued'])}</td><td class='run' data-since='{iso(r['queued'])}'></td>"
                              f"<td>{estimate_text(est)}</td><td>{start_text}</td></tr>")
            queue_md.append(f"| {n} | {r['kind']} | {owner(r)} | `{md_text(r['label'])}` | {short_time(r['queued'])} | "
                            f"{duration(now - r['queued'])} | {estimate_text(est)} | {start_text} |")
        if not queue_rows:
            queue_rows.append("<tr><td colspan='8' class='none'>nobody waiting</td></tr>")
            queue_md.append('| | nobody waiting | | | | | | |')
        finished, history_rows, history_md = [], [], []
        md_size = 0
        for line in reversed(history_lines(200)):
            # queued, started, finished (this machine's times), exit code, kind, cwd, label, thread, the estimate at
            # its start ("SECONDS BASIS"), the machine it travelled to (never, here)
            f = line.lstrip('﻿').split('\t')
            if len(f) < 7:
                continue
            try:
                queued, started, ended = (datetime.datetime.fromisoformat(x).timestamp() for x in f[:3])
            except ValueError:
                continue
            who_ran = f[7] if len(f) >= 8 and f[7] else who(f[5])
            guess = re.fullmatch(r'(\d+) (\w+)', f[8]) if len(f) >= 9 else None
            guess_text = f'{duration(int(guess.group(1)))} ({guess.group(2)})' if guess else ''
            if len(finished) < 100:
                job = {'kind': f[4], 'thread': who_ran, 'folder': who(f[5]), 'label': f[6], 'queued': iso(queued),
                       'started': iso(started), 'ended': iso(ended), 'exit': int(f[3]) if re.fullmatch(r'-?\d+', f[3]) else 1}
                if guess:
                    job.update(estimate=int(guess.group(1)), basis=guess.group(2))
                finished.append(job)
            ok = 'ok' if f[3] == '0' else 'bad'
            history_rows.append(f"<tr><td class='kind {f[4]}'>{f[4]}</td><td>{e(who_ran)}</td><td class='cmd'>{e(f[6])}</td>"
                                f"<td>{datetime.datetime.fromtimestamp(started).strftime('%m-%d %H:%M')}</td>"
                                f"<td>{duration(started - queued)}</td><td>{duration(ended - started)}</td><td>{guess_text}</td>"
                                f"<td class='{ok}'>{e(f[3])}</td></tr>")
            if md_size < 20000:
                code = f[3] if f[3] == '0' else f'**{f[3]}**'
                text = (f"| {f[4]} | {who_ran} | `{md_text(f[6])}` | {datetime.datetime.fromtimestamp(started).strftime('%m-%d %H:%M')} | "
                        f"{duration(started - queued)} | {duration(ended - started)} | {guess_text} | {code} |")
                history_md.append(text)
                md_size += len(text)
        if not history_rows:
            history_rows.append("<tr><td colspan='8' class='none'>none yet</td></tr>")
        written = datetime.datetime.fromtimestamp(now).strftime('%Y-%m-%d %H:%M:%S')
        held = view['held']
        page = (f'<!doctype html>\n<html><head><meta charset="utf-8"><meta http-equiv="refresh" content="5"><title>heavy slot</title>\n'
                f'<style>\n{PAGE_STYLE}\n</style></head><body>\n<h1>{e(TITLE)}</h1>\n'
                f'<div class="muted">One heavy job at a time. Written {written}; reloads every 5 s.</div>\n'
                + (f"<p class='bad'>Held: {e(held)}. No job starts until it is released.</p>\n" if held else '')
                + '<h2>Running</h2>\n<table><tr><th>kind</th><th>thread</th><th>command</th><th>started</th><th>running</th>'
                  '<th>estimate</th><th>done</th><th>pid</th></tr>' + ''.join(rows) + '</table>\n'
                + '<h2>Waiting</h2>\n<table><tr><th>#</th><th>kind</th><th>thread</th><th>command</th><th>queued</th>'
                  '<th>waiting</th><th>estimate</th><th>runs</th></tr>' + ''.join(queue_rows) + '</table>\n'
                + '<h2>Finished (last 200)</h2>\n<table><tr><th>kind</th><th>thread</th><th>command</th><th>started</th>'
                  '<th>waited</th><th>took</th><th>estimate</th><th>exit</th></tr>' + ''.join(history_rows) + '</table>\n'
                + f'<script>\n{PAGE_SCRIPT}\n</script>\n</body></html>\n')
        text = (f'# {TITLE}\n\nWritten {written} (this machine\'s times; durations as of then).\n\n'
                + (f'**Held:** {md_text(held)}. No job starts until it is released.\n\n' if held else '')
                + '## Running\n\n| kind | thread | command | started | running | estimate | done |\n|---|---|---|---|---|---|---|\n'
                + '\n'.join(md) + '\n\n## Waiting\n\n| # | kind | thread | command | queued | waiting | estimate | runs |\n'
                + '|---|---|---|---|---|---|---|---|\n' + '\n'.join(queue_md) + '\n\n## Finished\n\n'
                + '| kind | thread | command | started | waited | took | estimate | exit |\n|---|---|---|---|---|---|---|---|\n'
                + ''.join(line + '\n' for line in history_md))
        whole = {'written': iso(now), 'running': running, 'queue': queue, 'finished': finished}
        if held:
            whole['held'] = held
        os.makedirs(ROOT, exist_ok=True)
        write_atomic(os.path.join(ROOT, 'status.html'), page)
        write_atomic(os.path.join(ROOT, 'status.md'), text)
        write_atomic(os.path.join(ROOT, 'status.json'), json.dumps(whole, ensure_ascii=False, separators=(',', ':')))
        if os.path.exists(os.path.join(ROOT, 'publish.txt')):
            open(os.path.join(ROOT, 'publish.dirty'), 'a').close()
            subprocess.Popen([sys.executable, SCRIPT, '--publish'], cwd=ROOT, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as error: # pylint: disable=broad-except
        try:
            write_atomic(os.path.join(ROOT, 'page-error.txt'), f'{local(time.time())} {error!r}\n')
        except OSError:
            pass


def publish():
    """Posts ROOT/status.json to the board under the config's machine name, as machine/publish.ps1 does on Windows:
    the board's address (https://.../index.cgi) and its posting password are the first two lines of
    ROOT/publish.txt. One publisher at a time: a change during a post is posted after it, a burst of changes once.
    A failed post only leaves the board older (ROOT/publish.log says why). A copy of a Windows machine's publish.txt
    works as it is: it may start with a byte order mark, or be UTF-16, as PowerShell writes it."""
    try:
        with open(os.path.join(ROOT, 'publish.txt'), 'rb') as settings:
            data = settings.read()
    except OSError:
        return 0
    lines = data.decode('utf-16' if data[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig', errors='replace').splitlines()
    if len(lines) < 2 or not lines[0].strip() or not lines[1].strip():
        return 0
    address, password = lines[0].strip(), lines[1].strip()
    dirty = os.path.join(ROOT, 'publish.dirty')
    lock = os.open(os.path.join(ROOT, 'publish.lock'), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0 # (the running publisher sees publish.dirty)
        while os.path.exists(dirty):
            time.sleep(3)
            drop(dirty)
            try:
                with open(os.path.join(ROOT, 'status.json'), 'rb') as status:
                    body = status.read()
            except OSError:
                continue
            request = urllib.request.Request(f'{address}?update&machine={urllib.parse.quote(MACHINE, safe="")}', data=body,
                                             method='POST', headers={'X-Heavy-Password': password, 'Content-Type': 'application/json'})
            try:
                with urllib.request.urlopen(request, timeout=30) as answer:
                    result = f'status {answer.status}'
            except urllib.error.HTTPError as error:
                result = f'status {error.code}'
            except Exception as error: # pylint: disable=broad-except
                result = f'failed: {error}'
            write_atomic(os.path.join(ROOT, 'publish.log'), f'{local(time.time())} post to {address} {result}\n')
        fcntl.flock(lock, fcntl.LOCK_UN)
        if not os.path.exists(dirty): # (a change made as this one let go: posted now, unless another publisher took it)
            return 0


# Running a job.

def command_text(command):
    return command[0] if len(command) == 1 else shlex.join(command)


def program(command):
    return [shutil.which('bash') or '/bin/sh', '-c', command[0]] if len(command) == 1 else list(command)


CHILD = None
STOP = None # (signal, when) once one came while the job ran


def on_signal(number, _frame):
    """A waiter leaves the line. A job's heavy passes the signal to the job's processes and ends with the job (a
    terminal's Ctrl+C has reached the whole process group already), killing what is left of it 10 s later."""
    global STOP
    if CHILD is None:
        raise SystemExit(128 + number)
    if STOP is None:
        STOP = (number, time.time())
    if number != signal.SIGINT:
        signal_tree(os.getpid(), number)


def run_command(command):
    global CHILD
    env = dict(os.environ)
    env['HEAVY_QUEUE_HELD'] = str(os.getpid())
    if HELD_VARIABLE:
        env[HELD_VARIABLE] = str(os.getpid())
    args = program(command)
    parent = os.getpid()

    def die_with_parent():
        # (a heavy killed outright has no signal to pass on: its job's first process ends with it)
        if PRCTL:
            PRCTL(1, int(signal.SIGTERM), 0, 0, 0) # PR_SET_PDEATHSIG
        if os.getppid() != parent:
            os._exit(1)

    try:
        CHILD = subprocess.Popen(args, env=env, preexec_fn=die_with_parent) # pylint: disable=subprocess-popen-preexec-fn
    except OSError as error:
        say(f'cannot run {args[0]}: {error.strerror}')
        return 127
    while True:
        try:
            code = CHILD.wait(timeout=1)
            break
        except subprocess.TimeoutExpired:
            if STOP and time.time() - STOP[1] > 10:
                signal_tree(os.getpid(), signal.SIGKILL)
    CHILD = None
    return 128 - code if code < 0 else code


def cpu_times():
    with open('/proc/stat', encoding='ascii') as stat:
        fields = [int(x) for x in stat.readline().split()[1:9]]
    return sum(fields), fields[3] + fields[4] # (all, idle and waiting for I/O)


def wait_until_idle():
    """--exclusive: otherwise idle means total CPU under idleLoad percent (15) for idleSeconds (20) in a row."""
    quiet, said = 0, False
    before = cpu_times()
    while quiet < IDLE_SECONDS:
        time.sleep(2)
        now = cpu_times()
        total = now[0] - before[0]
        load = 100.0 * (total - (now[1] - before[1])) / total if total > 0 else 0.0
        before = now
        if load < IDLE_LOAD:
            quiet += 2
        else:
            quiet = 0
            if not said:
                say(f'exclusive, waiting for the machine to go idle (load {load:.0f}%)')
                said = True


def queue_and_run(options, given):
    me = os.getpid()
    cwd = os.getcwd()
    text = command_text(options.command)
    label = options.name or text
    if len(label) > 160:
        label = label[:160] + '...'
    label = re.sub(r'[\t\r\n]+', ' ', label)
    kind = 'exclusive' if options.exclusive else 'heavy'
    # (the pages' thread column: --thread TITLE; else HEAVY_QUEUE_THREAD; else the title of the desktop app's session
    # that started the job; else empty, and the pages name the job's folder)
    session = job_session()
    thread = plain_title(options.thread if options.thread is not None else os.environ.get('HEAVY_QUEUE_THREAD', ''))
    if not thread:
        thread = session_title(session)
    queued_ns = time.time_ns()
    record = {'pid': me, 'start': start_of(me), 'kind': kind, 'queued': queued_ns / 1e9, 'cwd': cwd, 'thread': thread,
              'session': session, 'label': label, 'given': given, 'command': text}
    guess = estimate(record)
    # (a job from a folder under priorityPaths, whose name or command line matches priorityPattern (never an
    # --exclusive one), or with HEAVY_QUEUE_PRIORITY set, goes before every other: among such jobs the order is the
    # same as among the rest)
    priority = bool(os.environ.get('HEAVY_QUEUE_PRIORITY'))
    if PRIORITY_PATTERN and not options.exclusive and re.search(PRIORITY_PATTERN, f'{label} {text}', re.IGNORECASE):
        priority = True
    if any(under(cwd, folder) for folder in PRIORITY_PATHS):
        priority = True
    ticket = os.path.join(QUEUE_DIR, f"{queued_ns:020d}-{me}-e{guess[0] if guess else UNKNOWN_ESTIMATE}{'-p' if priority else ''}.json")
    slot = os.open(SLOT_FILE, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    held = flagged = False
    started = None
    code = 1
    parent = os.getppid()
    try:
        write_atomic(ticket, json.dumps(record, ensure_ascii=False))
        write_pages()
        said, free_since = '', None
        while True:
            # (whoever started this waiter is gone, such as a caller stopped from outside: the job is no longer
            # wanted and leaves the line)
            if os.getppid() != parent:
                say('whoever started this job is gone: it leaves the line.')
                return 1
            order = queue_order()
            why = ''
            if order and order[0]['pid'] != me:
                why = 'queued behind an earlier job'
                # (waiters that disagree on the order, such as an older lock's, never wait for each other: when
                # nobody has held the slot for 15 s, the oldest waiter takes it whatever the order says)
                if live_holder():
                    free_since = None
                elif free_since is None:
                    free_since = time.time()
                elif time.time() - free_since >= 15 and min(order, key=lambda t: t['id'])['pid'] == me:
                    why = ''
            if not why:
                flag = read_text(QUIET_FLAG)
                flag_pid = re.search(r'heavy pid (\d+)', flag or '')
                if flag_pid and not alive(int(flag_pid.group(1))): # (a quiet flag whose holder died)
                    drop(QUIET_FLAG)
                why = hold_reason()
            if not why:
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = True
                    break
                except BlockingIOError:
                    why = 'the heavy slot is taken'
            holder = live_holder()
            message = f"waiting ({why}). holder: {describe(holder) + ', since ' + clock(holder['since']) if holder else 'none'}"
            if message != said:
                say(message)
                said = message
            # (the first in line looks at the slot twice a second; the others look at the line every 2 s)
            time.sleep(0.5 if why == 'the heavy slot is taken' else 2)
        started = time.time()
        # (the holder first, then the ticket goes: a look in between sees the job running, never gone)
        write_atomic(HOLDER_FILE, json.dumps(dict(record, since=started), ensure_ascii=False))
        drop(ticket)
        at_start = estimate(record)
        record['atStart'] = f'{at_start[0]} {at_start[1]}' if at_start else ''
        write_pages()
        if said:
            say(f"running, after waiting {duration(started - record['queued'])}.")
        if options.exclusive:
            write_atomic(QUIET_FLAG, f'heavy pid {me} ({label})\n')
            flagged = True
            wait_until_idle()
        code = run_command(options.command)
        # Stopped from outside (ROOT/stopped-PID.txt says why, such as its machine closed on the board): said here, so
        # whoever started it knows to run it again.
        stopped = os.path.join(ROOT, f'stopped-{me}.txt')
        why = read_text(stopped)
        if why is not None:
            drop(stopped)
            say(f'STOPPED: {why.strip()} Run it again.')
            if code == 0:
                code = 1
        return code
    except SystemExit as stop:
        code = stop.code if isinstance(stop.code, int) else 1
        raise
    finally:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN) # (the cleanup runs to its end)
        drop(ticket)
        if held:
            if flagged:
                drop(QUIET_FLAG)
            if (read_json(HOLDER_FILE) or {}).get('pid') == me:
                drop(HOLDER_FILE)
            fcntl.flock(slot, fcntl.LOCK_UN)
            fields = [local(record['queued']), local(started), local(time.time()), str(code), kind, cwd, label, thread,
                      record.get('atStart', ''), '']
            try:
                with open(HISTORY_FILE, 'a', encoding='utf-8') as history:
                    history.write('\t'.join(fields) + '\n')
            except OSError:
                pass
        os.close(slot)
        write_pages()


# Detached jobs.

def user_scopes():
    """Whether systemd's user manager makes scopes here (it does where a user is logged in to a systemd machine)."""
    if not shutil.which('systemd-run'):
        return False
    try:
        return subprocess.run(['systemd-run', '--user', '--scope', '--collect', '--quiet', 'true'], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def detach(options):
    """--detach: the same job, run by a process of its own outside the caller's process tree (and, where there is a
    systemd user manager, outside its cgroup too), so whatever ends the caller leaves it running; it is queued and run
    as any other. This process returns at once. The job's environment is this one without secrets (written to disk
    for the moment it takes the job to start); its output goes to the log, its exit code to LOG.exit at its end."""
    os.makedirs(DETACHED_DIR, exist_ok=True)
    job_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    log = os.path.abspath(options.log) if options.log else os.path.join(DETACHED_DIR, job_id + '.log')
    arguments = ['--exclusive'] if options.exclusive else []
    for option, value in (('--name', options.name), ('--estimate', options.estimate), ('--thread', options.thread)):
        if value is not None:
            arguments += [option, value]
    env = {k: v for k, v in os.environ.items() if not SECRET.search(k) and not k.startswith('HEAVY_QUEUE_')}
    for name in ('HEAVY_QUEUE_CONFIG', 'HEAVY_QUEUE_THREAD', 'HEAVY_QUEUE_PRIORITY', 'HEAVY_QUEUE_SESSION'):
        if name in os.environ:
            env[name] = os.environ[name]
    if job_session():
        env['HEAVY_QUEUE_SESSION'] = job_session()
    os.makedirs(os.path.dirname(log), exist_ok=True)
    drop(log + '.exit')
    open(log, 'w').close()
    job = {'cwd': os.getcwd(), 'arguments': arguments + ['--'] + options.command, 'log': log, 'env': env,
           'line': command_text(options.command)}
    job_file = os.path.join(DETACHED_DIR, job_id + '.json')
    write_atomic(job_file, json.dumps(job, ensure_ascii=False), 0o600)
    runner = [sys.executable, SCRIPT, '--run-detached', job_file]
    # (in a scope of its own: the Claude desktop app runs every session, and all they start, in its app's scope, which
    # ends with the app; a scope, unlike a service, keeps what the job leaves running, such as a compile server)
    if user_scopes():
        runner = ['systemd-run', '--user', '--scope', '--collect', '--quiet', f'--unit=heavy-{job_id}'] + runner
    subprocess.Popen(runner, cwd='/', stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    print(f"heavy: detached ({job_id}): {job['line']}")
    print(f'heavy: output in {log}; when the job ends, {log}.exit holds its exit code.')
    return 0


def run_detached(job_file):
    """A detached job's own process: takes the caller's folder and environment back and runs the job through this lock
    (queue, slot and pages as for any other) with its output in the log, then writes the exit code to LOG.exit and as
    the log's last line. A signal to it (its unit stopped) goes to the job's heavy, which ends the job."""
    job = read_json(job_file)
    drop(job_file)
    if not job:
        return 1
    log = job['log']

    def append(text):
        with open(log, 'a', encoding='utf-8') as out:
            out.write(text + '\n')

    code = 1
    try:
        os.environ.clear()
        os.environ.update(job['env'])
        os.chdir(job['cwd'])
        append(f"heavy: detached job (pid {os.getpid()}) in {job['cwd']}, started {time.strftime('%Y-%m-%d %H:%M:%S')}: {job['line']}")
        with open(log, 'ab') as out:
            child = subprocess.Popen([sys.executable, SCRIPT] + job['arguments'], stdin=subprocess.DEVNULL, stdout=out, stderr=out)

        def forward(number, _frame):
            try:
                child.send_signal(number)
            except OSError:
                pass

        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, forward)
        code = child.wait()
        code = 128 - code if code < 0 else code
    except Exception as error: # pylint: disable=broad-except
        append(f'heavy: the detached job could not run: {error}')
    finally:
        append(f"heavy: detached job ended {time.strftime('%Y-%m-%d %H:%M:%S')} with exit code {code}.")
        write_atomic(log + '.exit', f'{code}\n')
    return code


class Options: # pylint: disable=too-few-public-methods
    def __init__(self):
        self.detach = self.exclusive = self.status = self.watch = False
        self.log = self.name = self.estimate = self.thread = self.shown = None
        self.command = []


def parse(argv):
    """heavy.cmd's options, then the command. --local and --travel are taken and change nothing: a Linux machine's
    jobs stay on it."""
    options = Options()
    values = {'--log': 'log', '--estimate': 'estimate', '--name': 'name', '--thread': 'thread', '--shown': 'shown'}
    switches = {'--detach': 'detach', '--exclusive': 'exclusive', '--status': 'status', '--watch': 'watch',
                '--local': None, '--travel': None}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == '--':
            i += 1
            break
        if arg in values:
            if i + 1 >= len(argv):
                refuse(f'{arg} takes a value. {USAGE}')
            setattr(options, values[arg], argv[i + 1])
            i += 2
            continue
        if arg in switches:
            if switches[arg]:
                setattr(options, switches[arg], True)
            i += 1
            continue
        if arg in ('--help', '-h', '-?'):
            print(__doc__.strip() + '\n\n' + USAGE)
            sys.exit(0)
        # (an option this lock does not know: the usage, never a job that runs it as a command)
        if arg.startswith('-'):
            refuse(f'unknown option {arg}. {USAGE}')
        break
    options.command = argv[i:]
    return options


def main(argv):
    if len(argv) == 2 and argv[0] == '--run-detached':
        return run_detached(argv[1])
    if argv == ['--publish']:
        return publish()
    options = parse(argv)
    if options.status:
        show_status()
        write_pages()
        return 0
    if options.shown or options.watch:
        refuse("--shown and --watch (a thread's title showing its jobs) are heavy.cmd's: here --thread TITLE names a "
               "job's thread on the pages.")
    if not options.command:
        refuse(f'no command. {USAGE}')
    if options.log and not options.detach:
        refuse('--log goes with --detach.')
    given = None
    if options.estimate:
        given = parse_seconds(options.estimate)
        if given is None:
            refuse(f"--estimate takes a time such as 90s, 10m or 2h, not '{options.estimate}'.")
    inside = os.environ.get('HEAVY_QUEUE_HELD') or (HELD_VARIABLE and os.environ.get(HELD_VARIABLE))
    if options.detach:
        if inside:
            refuse('--detach inside a heavy job: the job would run without the slot once its parent ends.')
        return detach(options)
    # Inside a heavy job already (its own child): no second wait. Under CI (CI or GITHUB_ACTIONS set) a runner runs
    # one job anyway: no lock either.
    if inside or os.environ.get('CI') or os.environ.get('GITHUB_ACTIONS'):
        args = program(options.command)
        try:
            os.execvp(args[0], args)
        except OSError as error:
            refuse(f'cannot run {args[0]}: {error.strerror}', 127)
    # (a config made for another computer would hold this computer's slot for another machine's queue)
    if COMPUTER and COMPUTER != socket.gethostname():
        refuse(f"{CONFIG_FILE} belongs to {COMPUTER}, not {socket.gethostname()}: run this machine's own lock.")
    os.makedirs(QUEUE_DIR, exist_ok=True)
    # (a machine too slow or too different for timing has ROOT/no-benchmarks: an --exclusive job is refused there)
    if options.exclusive and os.path.exists(os.path.join(ROOT, 'no-benchmarks')):
        refuse(f'{MACHINE} does not run benchmarks or timing runs ({ROOT}/no-benchmarks): run --exclusive jobs on a '
               'benchmark machine.')
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, on_signal)
    return queue_and_run(options, given)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
