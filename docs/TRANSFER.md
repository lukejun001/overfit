# Move Overfit to another computer

A clone includes the application, agent instructions and published examples. Your local experiment
ledger, paper accounts, credentials and AI sign-ins live outside Git. Use a private snapshot to carry
your research to the next computer.

## Before switching computers

1. Finish any research round on the old computer. Use Control-C in the observer terminal when
   ready to switch. Only one computer should advance your accounts. Each machine has its own
   local database.
2. From the old checkout, run the snapshot command using its environment.

```bash
.venv/bin/python -m mqlab snapshot ../overfit-state.zip
```

Windows uses `.venv\Scripts\python.exe`. The snapshot copies SQLite databases through SQLite's
backup API and includes the strategy implementations, recent session journals and verification
results. The export omits secret files, raw feeds, downloaded WRDS files, personal model logins
and machine-specific caches. Keep the ZIP private. Only restore a snapshot you trust.

## First run on the new computer

Install Python 3.12, Git and Docker with Linux containers. Start Docker. For the private GitHub
options, install GitHub CLI and sign in using `gh auth login`. Clone the repository into a
user-owned folder, such as a local development directory. On Windows a short path is best.

Copy the snapshot next to the new repository. Run this inside the fresh checkout, before using the
ordinary setup command. Replace `OWNER/KEYS` with your private settings repository.

```bash
python3.12 setup_overfit.py --full --restore ../overfit-state.zip --keys-from OWNER/KEYS --check-paper
```

On Windows replace `python3.12` with `py -3.12`. If you keep the snapshot as an asset called
`overfit-state.zip` on a private GitHub release tagged `overfit-state`, replace
`--restore ../overfit-state.zip` with `--state-from OWNER/PRIVATE-REPO`. The installer uses
the signed-in GitHub CLI for both reads. A repeat run recognizes the same snapshot and preserves
subsequent observations. A different snapshot requires a fresh checkout.

To upgrade an existing observer, pause polling with Control-C, run `git pull --ff-only`,
then use the existing environment to run `mqlab verification migrate --session ID` and
`mqlab verification review --session ID --refresh`. Resume polling with the command below.
Migration is safe to repeat. It may need the original feeds and Docker for missing evidence.
Snapshots made after migration include the saved evidence, enrollment protocols and paper marks.

The settings repository supplies `overfit.env` and an optional WRDS `pgpass.conf`. Setup copies
known keys, rewrites the password file path for this computer, defaults to temporary session
caches and sets the Turso mirror to read-only. Existing nonempty settings take priority. You can
also omit `--keys-from` and configure a private `.env` from `.env.example` before running setup.
The observer needs both Alpaca keys. The installer validates local configuration and runs a
synthetic Docker signal. Market access is checked when market data is requested.

## Start and monitor

Add `--watch` to start paper observation in the current terminal. Add `--autostart` to register
a separate launcher for subsequent logins. You can combine them on first install. The login
launcher retries while waiting for Docker. Set Docker to start at login and allow the computer
to stay awake. Windows uses the current user's Startup folder, macOS uses a LaunchAgent and
Linux uses a systemd user service. A login is required. Logs are under
`data/verification/observer.log` for automatic starts. The existing experiment browser is under
`data/app/ideas.html`.

```bash
.venv/bin/python -m mqlab verification status
.venv/bin/python -m mqlab verification step --watch 300
```

Control-C stops foreground polling. `python3.12 setup_overfit.py --remove-autostart`
removes the future login entry. The observer keeps enrollment and simulates fills locally using
completed bars. Use `mqlab verification stop --session ID` to disable accounts for that session.

An optional model-driven research session needs Codex or Claude Code installed and signed in on
the destination. Paper observation uses Python and Docker. Sign in to WRDS with Duo only when
you request a WRDS connection. See the [research guide](GUIDE.md#on-demand-research).
