# One CLI for macOS, Linux and Windows

How to write and test cinna-cli code that works on all three systems, for someone who
works on a Mac and has never used Windows. The rules come first in each section, then
the reason.

"Seen in tests" means: it happened on Windows 11 x64 with this CLI. Other statements
about Windows are its documented behaviour or were read from the code.

Functions without a module name are in `src/cinna/platform_compat.py`.

## Principles

1. **One module checks the OS.** `platform_compat` does it; every other module asks it.
   Need a new difference? Add a function there, named after what the caller wants
   (`remove_tree`), not after the system (`windows_delete`). Labels that only tell the
   server which computer this is (`platform.system()`) are fine anywhere.
2. **A missing capability is an error, never a silent no-op.** A lock that does nothing
   where the system has no `fcntl` looks fine until two commands lose each other's data.
   If something cannot work, raise, or leave it out *and say so* (`describe_unstorable()`
   in `src/cinna/sync_scope.py`).
3. **The same code path on every system where possible.** A difference that is only a
   value (`DETACHED`, `CHANGED_NAMES`) keeps the code around it tested on your Mac. The
   shim reads stdin in a thread everywhere, although only Windows needs it.
4. **Keep `platform_compat` light to import.** The ssh shim loads it for every sync
   tunnel. Standard library only, and nothing from `cinna` in it.

## Rules by topic

### Text and encodings

- **Write `encoding="utf-8"` in every `read_text`, `write_text`, text-mode `open` and
  `subprocess.run(text=True)`.** Without it Python uses the local code page on Windows,
  such as cp1252. The templates then come out garbled, and a "✓" raises
  `UnicodeEncodeError` (both seen in tests).
- **Print through `cinna.console`.** It calls `utf8_output()`, so piped output is UTF-8
  too. An entry point that does not import it has to call that itself.
- **Pass `newline="\n"` to `write_text` when the exact bytes matter:** a script that runs
  in the container, or a file that is hashed. Text mode writes `\r\n` on Windows.
  This covers `cinna-agent.json` and `publications.json` (both are in the content
  hash), the requirements file, the manifest of the sync scope, the prompt files, and
  `.gitignore`. Files that only the local machine reads (`~/.cinna`, `.cinna/`, the
  generated `CLAUDE.md` and `.mcp.json`) stay in text mode.
- **A file the user owns keeps its line ends when cinna edits it.** Ask
  `line_end_of(path)` and pass the answer as `newline=`: `.git/info/exclude`,
  `.claude/settings.json` and the shell's rc file are written like this. A file with
  mixed line ends comes back with one kind.
- **Reading accepts both.** `read_text()` turns CRLF into LF, so a `cinna-agent.json`
  that an older version wrote with CRLF compares equal to the new one and is not
  rewritten for that reason alone.
- **Compare bytes in binary mode.** `read_bytes()` shows what is on disk; `read_text()`
  hides a different line end.

### Paths, separators, drives and names

- **Put `/` into everything that is stored, compared, matched or sent**: `as_posix()`,
  `PurePosixPath`, `posixpath`. Use `Path` only to reach the local disk. An ignore rule
  that went through `os.path` had `\` in it and matched nothing, so excluded files
  counted as included (seen in tests).
- **Build a URL with `as_uri()`**, never `"file://" + path`.
- **Check the name of every archive entry with `leaves_folder()`, then `storable()`.**
  `D:x` is not an absolute path for Python but leaves the folder, and `\` separates
  folders on Windows. (`tests/test_not_syncing.py`.)
- **Refuse or report a name that cannot be stored; never change it.** Windows refuses
  `< > : " | ? *`, and drops a dot or space at the end *without an error*. Mutagen then
  carried the new name to the container as a rename (seen in tests). `CHANGED_NAMES`
  holds the ignore patterns against that.
- **Do not rely on letter case.** Windows and macOS normally treat `Read.txt` and
  `read.txt` as one file. If the container has both, one arrives and the other is
  reported; neither is lost there (seen in tests).
- `aux` and `con` as file names work on Windows 11 (seen in tests). Older versions refuse
  them.

### Executable bit and line ends

- **Run scripts in the container as `sh run.sh` or `python main.py`, never `./run.sh`,**
  also in texts for users and agents. Windows has no executable bit: a script created
  there arrives as `600`, and renaming an executable script there removes the bit.
  Editing it keeps the bit (seen in tests).
- **Never test `st_mode` to learn whether a local file can run.** Use `shutil.which()`.
- **Save `.sh` files with LF.** Sync does not change line ends. With CRLF, `sh x.sh`
  passes a `\r` along, and `./x.sh` fails with "not found" (seen in tests).

### Symlinks

- **Do not need a symlink; have a copy as the alternative.** Windows creates one only in
  developer mode or with a special right. `install_ssh_launcher()` links on macOS and
  Linux and copies on Windows.
- **Ask `symlinks_allowed()`; do not try and see.** The answer is part of the sync scope,
  so it has to be the same in every process, with and without administrator rights.
- **Let no symlink reach Mutagen where it cannot be created.** A single one caused 4 to 5
  sync cycles per second without end (seen in tests). Sessions get
  `--symlink-mode=ignore` there.

### File locks and files in use

- **Lock with `lock_file()` / `unlock_file()`.** They work between processes on every
  system, and the system drops the lock when the process ends, also when it is killed.
  (`tests/test_platform_compat.py`.)
- **Lock a file beside the data, not the data file itself**, when the data file gets
  replaced: the lock would stay on the old file. `~/.cinna/agents.lock` protects
  `agents.json`.
- **Read, change and write shared state as one step under the lock.** See
  `_registry_change()` in `src/cinna/config.py`. Two commands that each wrote a correct
  file lost entries of each other (seen in tests).
- **What was read before waiting for a lock is old.** Check it again under the lock, and
  keep the lock until a removal is complete. A command that waited while the folder was
  disconnected synced it again, and deleting the folder then deleted the files in the
  container (seen in tests). See `require_connected()` and `locked_to_remove()` in
  `src/cinna/sync_session.py`.
- **A file that cannot be read is not an empty file.** Only `FileNotFoundError` means
  empty. `agents.json` counted as empty while another process had it open, and the next
  write dropped every other agent's token (seen in tests). Now it is `RegistryError`.
- **Expect files in use.** Windows does not replace, rename or delete a file that a
  program has open, unless that program allows it. This holds for running programs too,
  so an upgrade while cinna runs breaks the install (seen in tests).

### Replacing and deleting files

- **Write to a temporary file with the process id in its name, then `replace()` it.**
  Wrap the `replace()`, and reads of the same file, in `when_free()`: on Windows both can
  fail for a moment. On macOS and Linux it runs the action once.
- **Delete folders with `remove_tree()`, not `shutil.rmtree()`.** git makes its objects
  read-only, and Windows then refuses to delete them; clones were left behind (seen in
  tests).
- **Search what you delete as far as the delete goes.** `remove_tree()` does not go into
  links, so use `is_link()`, which knows Windows junctions too. `Path.is_symlink()` and
  `os.walk()` before Python 3.12 take a junction for a normal folder.
- **Close your own files first.** `close_log()` in `src/cinna/logging.py` runs before a
  command deletes the folder with `cinna.log` in it.
- **A file that cannot be deleted must not stop the rest.** Name it and go on, as
  `remove_workspace_artifacts()` in `src/cinna/bootstrap.py` does.

### Logs that several processes write

- **Use `LogFileHandler`.** Two commands and the MCP proxy can write one `cinna.log`.
  Python's own handler loses lines on Windows: its append seeks and then writes, and it
  cannot rotate a file that another process has open (seen in tests).
- `LogFileHandler` opens the file so that each write lands at the end, and one process at
  a time moves the files at 5 MB. While another program blocks the move, the log grows
  and a later line tries again. (`tests/test_logging.py`.)

### Starting, detaching and stopping processes

- **Start programs as a list, without a shell.** With `shell=True` Windows uses
  `cmd.exe`, with other quoting and no `$VAR`.
- **A script is not a program on Windows.** Only an `.exe` can be started everywhere.
  Mutagen looks for exactly `ssh.exe`, so the launcher is a copy of the installed
  `cinna-sync-ssh.exe`.
- **Find programs with `shutil.which()`**, which adds `.exe`.
- **Pass `**DETACHED` for a child that must outlive us or must not get our Ctrl+C.**
  Ctrl+C reaches every process in the same console, and Windows ignores
  `start_new_session` (seen in tests).
- **Start every `mutagen` command with `cwd=mutagen_cwd()`.** Most of them can start the
  daemon, which keeps its first folder as the current one until it ends, and Windows does
  not delete the current folder of a process: `disconnect-all` emptied an agent's folder
  and then failed on it (seen in tests). The same goes for any other child that outlives
  its command.
- **A stop on Windows is always a hard kill.** `terminate()` and `kill()` do the same, so
  a child gets no chance to clean up. Let it end by itself, for example by closing its
  stdin, and keep state that survives a kill.
- **Kill the tree, not the process.** The `python.exe` of a virtual environment starts
  the real Python as a child, which survives its parent (seen in tests). `kill()` in
  `tests/test_platform_compat.py` uses `taskkill /T`.
- **Put no `#!/bin/sh` file on a path that Windows uses**, in tests too.

### Stdin and pipes

- **Read text from a pipe with `read_stdin_text()`, not `sys.stdin.read()`.** On Windows
  the latter decodes with the local code page. The helper reads the bytes and decodes
  them as UTF-8, drops a leading BOM (PowerShell 5.1 can send two) and raises `StdinNotUtf8` for anything else; the
  caller turns that into a command error. An interactive terminal is not affected, and
  `console.prompt()` keeps reading a terminal as before.
- **PowerShell 5.1 changes text before a program gets it.** By default it pipes ASCII, so
  `ü` arrives as `?`, and no program can notice that. `$OutputEncoding` sets the encoding
  (seen in tests). Test pipes from cmd or Git Bash too, which pass the bytes on.
- **Do not wait for a pipe in the asyncio event loop.** Windows cannot connect stdin to
  it. Read in a thread, as `_StdinReader` in `src/cinna/sync_ssh_shim.py` does.
- **Call `plain_reads(fd)` before `os.read()` on a pipe that carries bytes.** On Windows
  it turns text mode off, which changes line ends and takes `0x1A` as the end. On macOS
  and Linux it makes the pipe blocking: the other side may have set it to non-blocking,
  and "no data yet" would then look like the end.
- **Test with all 256 byte values**, long runs of `0x1A` and `\r\n`, as
  `test_bytes_survive_both_ways_through_the_launcher` does.

### Permissions and secrets

- **Keep `chmod(0o600)`, but promise nothing for Windows.** There it only sets or clears
  "read-only". What keeps other users out is the user's profile folder, where `~/.cinna`
  is. A workspace outside the profile folder has the rights of the folder it is in.
- **Any program of the same user can read the tokens**, on every system.
- Mark a test of a mode with `needs_posix_modes` from `tests/conftest.py`.

### Secrets in logs and error texts

This is the same on every system, and easy to miss.

- **Never log or show a whole setup address.** The setup token is part of it. Name the
  server only, as `CinnaGroup` in `src/cinna/main.py` does for network errors.
- **Never log the answer to a setup request.** A good answer holds the CLI token.
- **Mask a token before you cut a text**, or half of it is left at the cut. An error page
  can repeat the address, so mask what the server sends too: `refusal_detail()` in
  `src/cinna/bootstrap.py`.
- `tests/test_logging.py` runs the real commands against a server that repeats the
  address, and checks output and log.

### Git

- **Delete clones with `remove_tree()`** (see above).
- **Do not trust modes.** Linked clones get `core.fileMode false`.
- **Do not call a repository broken because one git command failed.** git for Windows
  sometimes fails on its own new files, with `unable to write file .git/objects/…:
  Permission denied`. With 8 parallel workers and no cinna involved, 21 of 3699 commands
  failed; the cause is unknown (seen in tests). Show git's message, run few git commands
  at once, and let the user try again.
- **`core.autocrlf` is the user's setting.** Git for Windows often turns LF into CRLF at
  checkout, and sync carries that into the container. cinna does not change it.

## What users see differently

| | macOS | Linux | Windows |
|---|---|---|---|
| Install | `uv tool install cinna-cli` | the same | the same, with `--python 3.13` |
| Upgrade | any time | any time | stop every cinna process first |
| Mutagen install hint | Homebrew | link to the documentation | the zip of the pinned version |
| Launcher in `~/.cinna/mutagen-ssh/` | `ssh`, a symlink | `ssh`, a symlink | `ssh.exe`, a copy |
| Names that end in a dot or space | sync | sync | stay in the container, reported |
| Symlinks | sync | sync | stay in the container, reported (without developer mode) |
| Symlinks to an absolute path | not synced by Mutagen | the same | the same |
| Executable bit of a new script | arrives | arrives | does not arrive |
| File that is open in a program | updated | updated | may keep its old content, reported |
| Who can read `agents.json` | the user (`0600`) | the user (`0600`) | whoever may read the profile folder |
| Shell completion | zsh, bash, fish | zsh, bash, fish | Git Bash only |
| After a restart of the computer | the next command resumes sync | the same | the same |

The details for users are in the [README](../../README.md#windows) and in
[Live Sync](../features/live_sync/live_sync.md).

## How to test

### The suite

```bash
uv sync --extra dev
.venv/bin/python scripts/run_tests.py            # Windows: .venv\Scripts\python scripts\run_tests.py
```

`scripts/run_tests.py` splits the suite into parts that run at the same time. Each has a
home folder and a temporary folder of its own, so parts cannot disturb each other, your
`~/.cinna` or your Mutagen daemon. It puts the virtual environment first on PATH;
otherwise the tests start a globally installed `cinna-sync-ssh` and check the wrong code.
Name test files to run only those.

On Windows use Python 3.13 (`uv sync --python 3.13 --extra dev`): with 3.15 the install
once failed, because `pywin32` had no ready-made package for it. Later the wheel installed
and started on 3.15.2, but the suite did not run there.

On Windows a git test can fail because git itself reports `Permission denied` for a file in
`.git/objects` (see [Git](#git)). Look for that text in the log of the part and run the file
again. Any other failure is real.

### The real-Mutagen tests

`tests/test_sync_session_real_mutagen.py` and
`tests/test_sync_lifecycle_real_mutagen.py` start a real Mutagen daemon, the real shim and
a real `mutagen-agent`, with `tests/fake_core.py` as the platform. They are skipped when
`mutagen` is not installed, so look at the list of skipped tests: "mutagen is not
installed" must not be in it. `mutagen-agents.tar.gz`
has to be next to the binary, or in `libexec` as with Homebrew.

Use `short_tmp()` for their folders: the path of a Unix socket has to stay under about
100 characters.

### Linux

```bash
git archive HEAD | docker build -t cinna-cli-tests -f scripts/linux-tests.Dockerfile -
docker run --rm --init cinna-cli-tests
```

It runs the suite **as a normal user**. Root may read and write everything, so as root the
tests for files that cannot be read fail.

### An upgrade

`scripts/check_upgrade.py` (macOS and Linux) lets an older version create a sync session,
continues it with this checkout while the same daemon runs, and goes back again. Run it
when you change the launcher, the shim, the session's name or labels, or a file in
`~/.cinna`. Its first lines say how.

### Windows rules on a Mac

- The `windows` fixture in `tests/test_not_syncing.py` switches on the rules for names,
  symlinks and archives. That tests our decisions, not what Windows does.
- `if WINDOWS` branches with `ctypes`, `msvcrt` or `winreg` run only on Windows. Say in
  the pull request when you changed one and could not run it.

### Wrong assumptions that tests often make

| Assumption | Instead |
|---|---|
| `/tmp` exists | `tmp_path`, or `short_tmp()` for Mutagen |
| `HOME` is the home folder | `HOME_ENV` in `tests/fake_core.py`; Windows uses `USERPROFILE` |
| output has `agents/x` | `str(Path("agents/x"))` |
| a mode is `0600` | `needs_posix_modes` |
| a symlink can be made | `needs_symlinks` |
| `read_text()` gives UTF-8 | name the encoding, in tests too |
| a fake program is a shell script | a `.cmd` on Windows |
| `process.kill()` ends the child | `kill()` in `tests/test_platform_compat.py` |
| two quick writes have two dates | change the size too |
| output is not wrapped | `" ".join(output.split())`; `"".join(…)` for a path, which breaks anywhere |

### What only a real Linux container shows

The fake platform finds most problems, but its "container" is a folder on your computer,
with your computer's rules. With a Windows client, only a real container showed:

- names with a dot or space at the end being renamed in the container,
- the endless sync cycles because of a symlink,
- scripts that lose their executable bit.

So check a change to the sync scope, names or modes against a test agent too. The
scenarios are in [the acceptance file](../features/live_sync/live_sync_acceptance.md).

## Checklist for a new feature or a review

- [ ] No OS check outside `platform_compat`; nothing skipped in silence.
- [ ] Every text read, write and subprocess names UTF-8; `newline="\n"` where bytes matter,
      `line_end_of()` for a file the user owns.
- [ ] Stored, compared and sent paths use `/`.
- [ ] Names from outside go through `leaves_folder()` and `storable()`.
- [ ] No symlink, mode or executable bit is required.
- [ ] Shared files: lock, read, change, replace; an unreadable one is an error.
- [ ] `replace()` in `when_free()`; folders deleted with `remove_tree()`; own files closed.
- [ ] Children started without a shell; `**DETACHED` if they must survive Ctrl+C;
      `mutagen` with `mutagen_cwd()`.
- [ ] No token in a log, an error text or the arguments of a child process.
- [ ] Tests use `tmp_path`, the markers and both separators.
- [ ] Suite run on macOS and on Linux as a normal user, and on Windows for a change to a
      Windows branch.
- [ ] User documentation says what differs.

## Never tested

- Windows on ARM. The install hint names an ARM download, nothing more is known.
- Windows with developer mode on, where symlinks are not left out but synced.
- pip and pipx installs on Windows. uv's launcher lets the process that pauses a session
  outlive the shim (seen in tests); other launchers may not.
- The repairs of `cinna doctor` on Windows. Only `doctor --dry-run` ran against a real
  container.
- Linux on x64. The suite ran on ARM64.
- Paths over 260 characters on Windows.
- Replacing `ssh.exe` in a real upgrade to a version with a different launcher. A test
  covers the step itself.
