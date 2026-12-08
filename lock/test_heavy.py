#!/usr/bin/env python3
"""The Linux lock's checks: python3 lock/test_heavy.py runs each against a data folder of its own (a temporary
config through HEAVY_QUEUE_CONFIG), so the machine's own queue is not touched, and ends with ALL PASSED or the
failures. About a minute."""

import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

HEAVY = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'heavy.sh')
WORK = tempfile.mkdtemp(prefix='heavy-test-')
ROOT = os.path.join(WORK, 'root')
CONFIG = os.path.join(WORK, 'config.json')
FAILED = []


def configure(**settings):
    with open(CONFIG, 'w', encoding='utf-8') as out:
        json.dump(dict({'root': ROOT, 'machine': 'testbox', 'idleLoad': 101, 'idleSeconds': 2,
                        'priorityPattern': r'gate|run_tests'}, **settings), out)


def environment(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith('HEAVY_QUEUE_') and k not in ('CI', 'GITHUB_ACTIONS')}
    env['HEAVY_QUEUE_CONFIG'] = CONFIG
    env.update(extra)
    return env


def start(*args, **extra):
    """heavy.sh ARGS in the background, in a process group of its own (as a Claude Code tool call's command)."""
    return subprocess.Popen([HEAVY] + list(args), cwd=WORK, env=environment(**extra), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)


def run(*args, timeout=60, **extra):
    done = subprocess.run([HEAVY] + list(args), cwd=WORK, env=environment(**extra), capture_output=True, text=True,
                          timeout=timeout, check=False)
    return done.returncode, done.stdout, done.stderr


def check(name, ok, detail=''):
    print(f"{'pass' if ok else 'FAIL'}: {name}" + ('' if ok else f' ({detail})'))
    if not ok:
        FAILED.append(name)


def wait_for(predicate, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


def tickets():
    try:
        return [n for n in os.listdir(os.path.join(ROOT, 'queue')) if n.endswith('.json')]
    except OSError:
        return []


def holder_label():
    try:
        with open(os.path.join(ROOT, 'holder.json'), encoding='utf-8') as f:
            return json.load(f)['label']
    except (OSError, ValueError, KeyError):
        return None


def alive(pid):
    try:
        with open(f'/proc/{pid}/stat', 'rb') as f:
            return f.read().rsplit(b')', 1)[1].split()[0] != b'Z'
    except OSError:
        return False


def marks(path):
    """The (start, end) of each job of a run that wrote 'NAME start|end SECONDS' lines."""
    spans = {}
    with open(path, encoding='utf-8') as f:
        for line in f:
            name, what, when = line.split()
            spans.setdefault(name, {})[what] = float(when)
    return spans


def stamp(name, log, seconds):
    return f"echo {name} start $(date +%s.%N) >> {log}; sleep {seconds}; echo {name} end $(date +%s.%N) >> {log}"


def main():
    configure()

    code, out, err = run('--', 'sh', '-c', 'exit 3')
    check('the exit code is the command\'s (a program and its arguments)', code == 3, f'{code} {err}')
    code, out, err = run('echo one; exit 5')
    check('one argument is a shell command line', code == 5 and out.strip() == 'one', f'{code} {out!r} {err}')
    code, out, err = run('--', 'printf', '%s|', 'a b', 'c')
    check('several arguments keep their spaces', out == 'a b|c|', repr(out))

    code, out, err = run('--frobnicate', 'echo', 'never')
    check('an unknown option is refused, never run', code == 2 and 'never' not in out and 'unknown option' in err, err)
    code, out, err = run('--log', 'x.log', 'echo', 'hi')
    check('--log goes with --detach', code == 2 and 'hi' not in out, err)
    code, out, err = run('--estimate', 'soon', 'echo', 'hi')
    check('a bad --estimate is refused', code == 2 and 'hi' not in out, err)

    # One job at a time: four started together never overlap.
    log = os.path.join(WORK, 'together.log')
    jobs = [start('--name', f'together {i}', stamp(f'j{i}', log, 0.6)) for i in range(4)]
    codes = [j.wait(timeout=60) for j in jobs]
    spans = sorted((s['start'], s['end']) for s in marks(log).values())
    overlap = any(spans[i + 1][0] < spans[i][1] for i in range(len(spans) - 1))
    check('four jobs started together run one at a time', codes == [0] * 4 and len(spans) == 4 and not overlap, f'{codes} {spans}')

    # The line's order: a short job queued after a long one goes first; a gate goes before both.
    log = os.path.join(WORK, 'order.log')
    holder = start('--name', 'order holder', '--estimate', '3s', stamp('holder', log, 3))
    wait_for(lambda: holder_label() == 'order holder', 10)
    long_job = start('--name', 'order long', '--estimate', '10m', stamp('long', log, 0.2))
    time.sleep(0.5)
    short_job = start('--name', 'order short', '--estimate', '10s', stamp('short', log, 0.2))
    time.sleep(0.5)
    gate = start('--name', 'kpp gate', '--estimate', '2h', stamp('gate', log, 0.2))
    wait_for(lambda: len(tickets()) == 3, 10)
    with open(os.path.join(ROOT, 'status.json'), encoding='utf-8') as f:
        status = json.load(f)
    labels = [j['label'] for j in status['queue']]
    check('status.json shows the line in its order', labels == ['kpp gate', 'order short', 'order long'], labels)
    check('status.json shows the running job', (status['running'] or {}).get('label') == 'order holder', status['running'])
    code, out, err = run('--status')
    check('--status shows the holder and the line', 'running: order holder' in out and 'waiting: 3' in out
          and out.index('kpp gate') < out.index('order short') < out.index('order long'), out)
    for j in (holder, long_job, short_job, gate):
        j.wait(timeout=60)
    spans = marks(log)
    order = [n for n, _ in sorted(spans.items(), key=lambda kv: kv[1]['start'])]
    check('a priority job, then the shorter estimate, go first', order == ['holder', 'gate', 'short', 'long'], order)

    # Nested: a heavy job's own heavy.sh runs at once.
    code, out, err = run('--name', 'nested', f'{HEAVY} --name inner echo inner-ran', timeout=20)
    check('a heavy job\'s own heavy.sh runs at once', code == 0 and 'inner-ran' in out, f'{code} {out!r} {err}')

    # Under CI the lock runs the command at once, even while the slot is taken.
    holder = start('--name', 'ci holder', 'sleep 4')
    wait_for(lambda: holder_label() == 'ci holder', 10)
    began = time.time()
    code, out, err = run('echo ci-ran', CI='true', timeout=20)
    check('under CI the command runs at once', code == 0 and 'ci-ran' in out and time.time() - began < 2, f'{code} {err}')
    holder.wait(timeout=30)

    # A holder killed outright frees the slot, and its job (a program run directly) ends with it.
    holder = start('--name', 'killed holder', '--', 'sleep', '30')
    wait_for(lambda: holder_label() == 'killed holder', 10)
    with open(os.path.join(ROOT, 'holder.json'), encoding='utf-8') as f:
        heavy_pid = json.load(f)['pid']
    sleeper = int(subprocess.run(['pgrep', '-P', str(heavy_pid), 'sleep'], capture_output=True, text=True, check=False).stdout.split()[0])
    os.kill(heavy_pid, signal.SIGKILL)
    holder.wait(timeout=10)
    began = time.time()
    code, out, err = run('echo next-ran', timeout=20)
    check('a holder killed outright frees the slot', code == 0 and time.time() - began < 3, f'{code} {err}')
    check('its job ends with it', wait_for(lambda: not alive(sleeper), 5))

    # SIGTERM to a running heavy: the job's processes end, the slot is free, the history has 143.
    holder = start('--name', 'terminated', 'sleep 30; echo after')
    wait_for(lambda: holder_label() == 'terminated', 10)
    with open(os.path.join(ROOT, 'holder.json'), encoding='utf-8') as f:
        heavy_pid = json.load(f)['pid']
    children = subprocess.run(['pgrep', '-P', str(heavy_pid)], capture_output=True, text=True, check=False).stdout.split()
    grandchildren = subprocess.run(['pgrep', '-P', ','.join(children)], capture_output=True, text=True, check=False).stdout.split()
    os.kill(heavy_pid, signal.SIGTERM)
    code = holder.wait(timeout=20)
    out = holder.stdout.read()
    gone = wait_for(lambda: not any(alive(int(p)) for p in children + grandchildren), 5)
    check('SIGTERM to a running job ends its processes and the lock', code == 143 and 'after' not in out and gone and grandchildren,
          f'{code} {children} {grandchildren}')
    with open(os.path.join(ROOT, 'history.tsv'), encoding='utf-8') as f:
        last = f.read().splitlines()[-1].split('\t')
    check('history.tsv records the job and its code', last[6] == 'terminated' and last[3] == '143' and len(last) == 10, last)

    # SIGTERM to a waiting heavy: it leaves the line.
    holder = start('--name', 'waiting holder', 'sleep 3')
    wait_for(lambda: holder_label() == 'waiting holder', 10)
    waiter = start('--name', 'waiter', 'echo never')
    wait_for(lambda: len(tickets()) == 1, 10)
    waiter.send_signal(signal.SIGTERM)
    code = waiter.wait(timeout=10)
    check('SIGTERM to a waiting job takes it out of the line', code == 143 and not tickets() and 'never' not in waiter.stdout.read(),
          f'{code} {tickets()}')

    # A waiter whose caller is gone leaves the line.
    caller = subprocess.Popen(['sh', '-c', f'{HEAVY} --name orphan echo orphan-ran & echo $!; sleep 30'], cwd=WORK,
                              env=environment(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                              start_new_session=True)
    orphan = int(caller.stdout.readline())
    wait_for(lambda: len(tickets()) == 1, 10)
    os.kill(caller.pid, signal.SIGKILL)
    caller.wait()
    check('a waiter whose caller is gone leaves the line', wait_for(lambda: not tickets() and not alive(orphan), 10), tickets())
    holder.wait(timeout=20)

    # A dead waiter's ticket (its process gone) is dropped.
    os.makedirs(os.path.join(ROOT, 'queue'), exist_ok=True)
    dead = os.path.join(ROOT, 'queue', f'{time.time_ns():020d}-4194000-e60.json')
    with open(dead, 'w', encoding='utf-8') as f:
        json.dump({'pid': 4194000, 'start': 1, 'kind': 'heavy', 'queued': time.time(), 'cwd': WORK, 'thread': '', 'label': 'ghost',
                   'given': 60, 'command': 'true'}, f)
    code, out, err = run('--status')
    check('a dead waiter\'s ticket is dropped', not os.path.exists(dead) and 'ghost' not in out, out)

    # The hold file holds the line until its line 1 says HOLD: no.
    with open(os.path.join(ROOT, 'hold.txt'), 'w', encoding='utf-8') as f:
        f.write('HOLD: yes (closed)\n# line 1 decides\n')
    held = start('--name', 'held job', 'echo held-ran')
    wait_for(lambda: len(tickets()) == 1, 10)
    time.sleep(2.5)
    still = held.poll() is None
    with open(os.path.join(ROOT, 'status.json'), encoding='utf-8') as f:
        status = json.load(f)
    with open(os.path.join(ROOT, 'hold.txt'), 'w', encoding='utf-8') as f:
        f.write('HOLD: no\n')
    code = held.wait(timeout=10)
    check('a hold keeps jobs waiting, and its end lets them run', still and code == 0 and 'held-ran' in held.stdout.read()
          and "hold.txt line 1 is 'HOLD: yes (closed)'" in status.get('held', ''), status.get('held'))

    # --exclusive: the quiet flag while it runs, gone after; a no-benchmarks machine refuses it.
    flag = os.path.join(ROOT, 'quiet.flag')
    code, out, err = run('--exclusive', '--name', 'timing', f'cat {flag}', timeout=30)
    check('an exclusive job holds the quiet flag while it runs', code == 0 and 'heavy pid' in out and not os.path.exists(flag),
          f'{code} {out!r} {err}')
    configure(idleLoad=-1, idleSeconds=2)
    busy = start('--exclusive', '--name', 'never idle', 'echo idle-ran')
    time.sleep(4)
    waited = busy.poll() is None
    busy.send_signal(signal.SIGTERM)
    busy.wait(timeout=10)
    check('an exclusive job waits for an idle machine', waited and 'waiting for the machine to go idle' in busy.stderr.read()
          and not os.path.exists(flag))
    configure()
    open(os.path.join(ROOT, 'no-benchmarks'), 'w').close()
    code, out, err = run('--exclusive', 'echo bench-ran')
    os.remove(os.path.join(ROOT, 'no-benchmarks'))
    check('no-benchmarks refuses an exclusive job', code == 2 and 'bench-ran' not in out, err)

    # --detach: returns at once; the log, then LOG.exit with the code.
    detached_log = os.path.join(WORK, 'detached.log')
    began = time.time()
    code, out, err = run('--detach', '--log', 'detached.log', '--name', 'detached', '--thread', '⏳ my "thread"',
                         'echo detached-ran; sleep 1; exit 4', SOME_TOKEN='hidden')
    quick = time.time() - began < 5
    ended = wait_for(lambda: os.path.exists(detached_log + '.exit'), 30)
    with open(detached_log, encoding='utf-8') as f:
        text = f.read()
    with open(detached_log + '.exit', encoding='utf-8') as f:
        exit_text = f.read().strip()
    check('--detach returns at once, then LOG.exit holds the exit code', code == 0 and quick and ended and exit_text == '4'
          and 'detached-ran' in text and 'with exit code 4.' in text, f'{code} {exit_text!r} {text!r}')
    with open(os.path.join(ROOT, 'history.tsv'), encoding='utf-8') as f:
        last = f.read().splitlines()[-1].split('\t')
    check('a thread title is shown plain', last[7] == 'my thread', last)
    code, out, err = run('--detach', '--log', 'env.log', 'echo token=${SOME_TOKEN:-none}', SOME_TOKEN='hidden')
    wait_for(lambda: os.path.exists(os.path.join(WORK, 'env.log.exit')), 30)
    with open(os.path.join(WORK, 'env.log'), encoding='utf-8') as f:
        text = f.read()
    check('a detached job\'s environment leaves secrets out', 'token=none' in text, text)
    home = os.path.join(WORK, 'home')
    os.makedirs(os.path.join(home, '.config', 'Claude', 'claude-code-sessions', 'account'))
    with open(os.path.join(home, '.config', 'Claude', 'claude-code-sessions', 'account', 'local_abc-123.json'), 'w', encoding='utf-8') as f:
        json.dump({'title': 'Port the "thing"', 'other': 1}, f)
    code, out, err = run('--name', 'titled', 'true', HOME=home, CLAUDE_CODE_HOST_SESSION_ID='local_abc-123')
    with open(os.path.join(ROOT, 'history.tsv'), encoding='utf-8') as f:
        last = f.read().splitlines()[-1].split('\t')
    check('a job without --thread shows its desktop session\'s title', last[7] == 'Port the thing', last)
    code, out, err = run('--name', 'detach inside', f'{HEAVY} --detach echo x')
    check('--detach inside a heavy job is refused', code == 2 and 'inside a heavy job' in err, err)

    # Estimates: a job's earlier runs under the same name give its estimate.
    for _ in range(3):
        run('--name', 'estimated job 7', 'sleep 1')
    holder = start('--name', 'estimate holder', 'sleep 3')
    wait_for(lambda: holder_label() == 'estimate holder', 10)
    waiter = start('--name', 'estimated job 8', 'true')
    wait_for(lambda: len(tickets()) == 1, 10)
    run('--status')
    with open(os.path.join(ROOT, 'status.json'), encoding='utf-8') as f:
        status = json.load(f)
    entry = status['queue'][0] if status['queue'] else {}
    check('an estimate comes from earlier runs of the same name', entry.get('basis') == 'name' and 1 <= entry.get('estimate', 0) <= 2
          and 'starts' in entry and 'done' in entry, entry)
    holder.wait(timeout=20)
    waiter.wait(timeout=20)
    with open(os.path.join(ROOT, 'status.md'), encoding='utf-8') as f:
        md = f.read()
    with open(os.path.join(ROOT, 'status.html'), encoding='utf-8') as f:
        page = f.read()
    check('status.md and status.html are written', '## Finished' in md and 'estimated job 8' in md and '<h2>Waiting</h2>' in page)
    check('no page error', not os.path.exists(os.path.join(ROOT, 'page-error.txt')))
    posts = []

    class Board(http.server.BaseHTTPRequestHandler):
        """A stand-in for the board's POST ?update&machine=NAME: 204 with the posting password, else 403."""

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            posts.append((self.path, body))
            self.send_response(204 if self.headers.get('X-Heavy-Password') == 'pass word' else 403)
            self.end_headers()

        def log_message(self, *_args):
            pass

    board = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Board)
    threading.Thread(target=board.serve_forever, daemon=True).start()
    with open(os.path.join(ROOT, 'publish.txt'), 'wb') as f: # (as a copy of a Windows machine's may be: a byte order mark, CRLF)
        f.write(f'\ufeffhttp://127.0.0.1:{board.server_port}/heavy/index.cgi\r\npass word\r\n'.encode('utf-8'))
    log = os.path.join(ROOT, 'publish.log')
    run('--status', NO_PROXY='127.0.0.1', no_proxy='127.0.0.1')
    wait_for(lambda: os.path.exists(log), 15)
    board.shutdown()
    os.remove(os.path.join(ROOT, 'publish.txt'))
    with open(log, encoding='utf-8') if os.path.exists(log) else open(os.devnull, encoding='utf-8') as f:
        logged = f.read()
    try:
        posted = json.loads(posts[0][1]) if posts else None
    except ValueError:
        posted = None
    check('with publish.txt, the status goes to the board', len(posts) == 1
          and posts[0][0] == '/heavy/index.cgi?update&machine=testbox' and isinstance(posted, dict) and posted.get('finished')
          and 'status 204' in logged and 'pass word' not in logged, f'{[p[0] for p in posts]} {logged!r}')
    leftovers = [n for n in os.listdir(ROOT) if n.endswith('.tmp')] + [n for n in os.listdir(os.path.join(ROOT, 'queue'))]
    check('nothing is left behind', not leftovers and not os.path.exists(os.path.join(ROOT, 'holder.json')), leftovers)

    print('ALL PASSED' if not FAILED else f'{len(FAILED)} FAILED: ' + '; '.join(FAILED))
    return 1 if FAILED else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
