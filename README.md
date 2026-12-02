# emailfs

A FUSE filesystem for IMAP email. Each account becomes a directory, folders are subdirectories, and every message is a directory of files. Read, search, compose, reply, forward, move, and delete mail with `cat`, `grep`, `cp`, `mv`, `rm`, and a text editor. Nothing to install beyond the Python standard library and libfuse.

## Features

- **Mail as files.** A folder is a directory; a message is a directory holding `info`, `body.txt`, `body.html`, and `attachments/`. Read with `cat`, search bodies with `grep`.
- **Unread marker.** Unread messages get a `+` prefix that sorts them to the top of the listing. Reading the body marks the message read and drops the prefix.
- **Compose, reply, forward.** Write `to`, `subject`, and `body.txt`, drop files in `attachments/`, then `touch send`. Replies pre-fill the recipient and set the threading headers; forwards carry the original body and attachments.
- **Move and delete.** `mv` between folders runs an IMAP move; `rmdir` deletes.
- **Search.** Write a query to `search/query` and read the matches as symlinks under `search/results/`. Plain text or raw IMAP terms.
- **Background sync.** A poller refreshes each folder on an interval for new mail, read/unread changes, and deletions made elsewhere, so `ls` never touches the network.
- **On-disk cache.** Headers and bodies are cached and reloaded on the next mount, so restarts are fast and already-fetched mail reads offline.
- **Multiple accounts**, each a top-level directory.

## Requirements

- Python 3.8+
- libfuse (fuse2) and `fusermount`
- An IMAP/SMTP account and an app password

## Install

```bash
git clone https://github.com/flipphoneguy/emailfs
cd emailfs
pip install .
```

This installs an `emailfs` command. Use `pip install -e .` instead to run straight from the checkout, so edits take effect without reinstalling. Without installing, `python -m emailfs` works from inside the repo directory.

## Configuration

Copy `config.example.json` to `~/.config/emailfs/config.json` and fill in your accounts:

```json
{
    "accounts": {
        "gmail": {
            "email": "you@gmail.com",
            "password": "your-app-password",
            "imap_host": "imap.gmail.com",
            "imap_port": 993,
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_starttls": true
        }
    },
    "page_size": 50
}
```

Use an app password, not your login password. Providers issue one after you enable two-factor auth.

Each account listed becomes a top-level directory. Per-account options: `imap_ssl` (default true), `smtp_ssl` (default false), `smtp_starttls` (default true), `timeout` seconds (default 15), `retry` (default 3), `poll_interval` seconds (default 30), `prefetch_batch` bodies per poll (default 20). Top-level `page_size` is how many messages load per folder at first (default 50).

## Usage

```bash
emailfs MOUNTPOINT -c config.json
```

Runs in the background by default. Unmount with `fusermount -u MOUNTPOINT`.

| Flag | Description |
| --- | --- |
| `-c, --config` | Config file (default `~/.config/emailfs/config.json`) |
| `--cache` | Cache directory (default `~/.cache/emailfs`) |
| `-f, --foreground` | Stay in the foreground and log to stderr |
| `-d, --debug` | FUSE debug output (implies foreground) |
| `--allow-other` | Let other users access the mount |
| `--log-file PATH` | Write logs to a file (off by default) |
| `--log-level` | DEBUG, INFO, WARNING, ERROR (default INFO) |

Nothing is logged unless you ask for it. When something fails, mount with `--log-file` or `-f` to see why.

### Layout

```
~/mail/
  gmail/                     one directory per account
    INBOX/
    [Gmail]/Sent Mail/       IMAP folders nest as subdirectories
    new/                     compose a message
    search/                  search the account
```

A folder holds one directory per message, plus two dotfiles:

```
INBOX/
  +20260902-102320.jane@example.com/    unread (the + sorts it first)
  20260901-2b0f1a.bob@example.com/      read
  .index                                one line per message, * marks unread
  .more                                 load older messages
```

A message directory:

```
info            headers and read state
body.txt        plain text body
body.html       HTML body, present only if the message has one
attachments/    one file per attachment
.reply/         reply to this message
.forward/       forward it
```

### Reading

```bash
cat INBOX/.index                       # overview
cat INBOX/*jane*/body.txt              # read (marks it read)
cp  INBOX/*bob*/attachments/report.pdf ~/
```

Folders load their newest messages first. Load older ones by touching `.more`:

```bash
cat INBOX/.more      # 50 of 5533
touch INBOX/.more
cat INBOX/.more      # 100 of 5533
```

### Sending

Compose:

```bash
echo "them@example.com" > new/to
echo "Subject"          > new/subject
echo "Body text"        > new/body.txt
cp file.pdf             new/attachments/
touch new/send
```

Reply (recipient and threading headers are pre-filled):

```bash
echo "My reply" > INBOX/*jane*/.reply/body.txt
touch INBOX/*jane*/.reply/send
```

Forward (includes the original body and attachments):

```bash
echo "them@example.com" > INBOX/*jane*/.forward/to
touch INBOX/*jane*/.forward/send
```

On success the compose directory is cleared and the message shows up in Sent. On failure an `.error` file appears next to `send` with the reason.

### Moving and deleting

```bash
mv INBOX/*jane* "[Gmail]/Spam/"      # IMAP move
rmdir INBOX/*bob*                    # delete (Trash on Gmail)
```

### Searching

```bash
echo "invoice" > search/query
ls search/results/
```

A bare word runs a full-text search across every folder. Raw IMAP terms also work, for example `FROM boss@example.com`, `UNSEEN`, or `SINCE 1-Jan-2026`.

### Quota

```bash
df -h ~/mail/gmail
```

## How it works

Each account keeps two IMAP connections: one for foreground actions (reading a body, marking read, moving, deleting, searching) and one for background work. A background thread polls every folder every `poll_interval` seconds and reconciles three things: new messages (a UID search above the highest known UID), read/unread flags (a FLAGS fetch over the loaded messages), and deletions (when the server's message count drops below what is cached, it re-lists the folder). Because the poller owns refreshing, `readdir` only reads the in-memory cache and returns with no network call, so `ls` is instant.

Message bodies are prefetched in the background so `grep` across a folder works without fetching each message by hand. Headers and bodies are cached under `~/.cache/emailfs/<account>/` and reloaded at startup; the cache is written atomically on unmount. Marking a message read is recorded locally as pending until the server confirms it, so a poll in between never restores the unread marker.

Sending opens a fresh SMTP connection per message. A move runs `COPY`, then `STORE \Deleted` and `EXPUNGE`, then pulls the new copy into the destination so it appears immediately instead of on the next poll.

## Limitations

- Folder names in IMAP modified UTF-7 (non-ASCII) are not decoded.
- A selectable folder that also has selectable subfolders lists its own mail but not the children. Gmail is unaffected, since its containers such as `[Gmail]` are not selectable.
- Search scans every folder, so the write to `search/query` blocks until it finishes.

## License

GNU GPLv3, see [LICENSE](LICENSE).
