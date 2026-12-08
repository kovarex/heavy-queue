# heavy-queue

One heavy job at a time per machine, a time estimate for every job, waiting jobs that travel to an idle
machine, and a public board that shows every machine's queue.

- `lock/`: `heavy.cmd [--exclusive] [--name TEXT] [--estimate 10m] [--local | --travel] COMMAND LINE...`
  runs a command while holding the machine's one heavy slot, in arrival order. `--exclusive` (benchmarks,
  timing runs) also waits until the machine is otherwise idle. A waiting job may run on an idle worker
  instead, in the same folder, with its output and exit code coming back. It writes status.html,
  status.md and status.json into its data folder whenever a job queues, starts or finishes, and
  history.tsv when one ends. lock\README.md. On Linux, `lock/heavy.sh` is the same lock without travel: a
  Linux machine has a queue of its own (lock\README.md, Linux).
- `board/`: heavyboard, the CGI program (written in kpp) that shows all machines on one page, with
  Open / Close / Close now buttons for the machines whose gate asks it. board\README.md.
- `machine/`: what runs on each machine besides the lock: publish.ps1 (posts the status to the board),
  machine-gate.ps1 (opens and closes the machine from the board), worker.ps1 (runs another machine's
  jobs), and the setups: setup-machine.ps1 and setup-worker.ps1 (a machine that runs others' jobs).
- `deploy/`: uploading a new board program, or a page, to its host.

Windows machines (PowerShell 5.1) and Linux machines (Python 3); the board runs as a CGI program on a FreeBSD web host.

## Setting up

- **A machine:** clone this repository on it, copy config.example.json to config.json and set what
  differs from the defaults (lock\README.md lists them), then run
  `machine\setup-machine.ps1 -PublishFile PATH` with a publish.txt (machine\publish.example.txt).
- **A Linux machine:** clone this repository on it, copy config.example.json to config.json and set what differs
  from the defaults (lock\README.md, Linux), and call `lock/heavy.sh`; with a publish.txt in its data folder, it
  posts its status to the board.
- **Jobs that travel:** on every machine, set `travelExchange` (a folder all of them see, such as a NAS
  share) and, on a machine whose jobs travel, `fingerprint` in config.json; on each worker, run
  machine\setup-worker.ps1 (it runs setup-machine.ps1 too).
- **The board:** board\README.md, Install.

## Secrets

None are in this repository, and .gitignore keeps them out: the posting password (publish.txt on each
machine, `password` on the host), the buttons' password (`control-password`), the host's SSH login
(deploy\site.txt) and each machine's config.json. A travelling job's environment leaves its secrets at
home.
