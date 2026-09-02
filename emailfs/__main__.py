import argparse
import json
import logging
import os
import sys

from emailfs.mail import Account
from emailfs.fs import EmailFS
from emailfs._fuse import FUSE

log = logging.getLogger('emailfs')


def setup_logging(log_file, level, foreground):
    log.setLevel(level)
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s')

    if log_file:
        fh = logging.FileHandler(log_file)
        fh.setFormatter(fmt)
        log.addHandler(fh)

    # In foreground the terminal is still attached, so mirror to stderr.
    # In the background the process daemonizes and stderr goes nowhere.
    if foreground:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(sh)

    if not log.handlers:
        log.addHandler(logging.NullHandler())


def main():
    parser = argparse.ArgumentParser(
        prog='emailfs',
        description='Mount your email as a FUSE filesystem.',
    )
    parser.add_argument('mountpoint', help='Directory to mount the filesystem on')
    default_config = os.path.expanduser('~/.config/emailfs/config.json')
    parser.add_argument('-c', '--config', default=default_config, help=f'Path to config file (default: {default_config})')
    parser.add_argument('--cache', default=os.path.expanduser('~/.cache/emailfs'), help='Cache directory (default: ~/.cache/emailfs)')
    parser.add_argument('-f', '--foreground', action='store_true', help='Run in foreground instead of daemonizing')
    parser.add_argument('-d', '--debug', action='store_true', help='Enable FUSE debug output (implies foreground)')
    parser.add_argument('--allow-other', action='store_true', help='Allow other users to access the mount (needs user_allow_other in /etc/fuse.conf)')
    parser.add_argument('--log-file', help='Write logs to this file (default: none; foreground logs to stderr)')
    parser.add_argument('--log-level', default='INFO', help='Log level: DEBUG, INFO, WARNING, ERROR (default: INFO)')
    args = parser.parse_args()

    if not os.path.exists(args.config):
        print(f'Config file not found: {args.config}', file=sys.stderr)
        print('Create one based on config.example.json', file=sys.stderr)
        sys.exit(1)

    try:
        with open(args.config) as f:
            config = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f'Failed to read config {args.config}: {e}', file=sys.stderr)
        sys.exit(1)

    os.makedirs(args.mountpoint, exist_ok=True)
    os.makedirs(args.cache, exist_ok=True)

    level = getattr(logging, args.log_level.upper(), logging.INFO)
    foreground = args.foreground or args.debug
    setup_logging(args.log_file, level, foreground)
    log.info('Starting emailfs, log level %s', logging.getLevelName(level))

    page_size = config.get('page_size', 50)
    accounts = {}

    for name, acct_config in config.get('accounts', {}).items():
        print(f'Connecting to {name}...')
        log.info('Connecting to account %s', name)
        try:
            acct = Account(name, acct_config, args.cache, page_size=page_size)
            acct.connect()
            print(f'  Listing folders...')
            folders = acct.list_folders()
            print(f'  Found {len(folders)} folders')
            log.info('Account %s: %d folders', name, len(folders))
            for folder in folders:
                print(f'  Loading {folder}...')
                try:
                    acct.fetch_initial(folder)
                    loaded = acct.get_loaded_count(folder)
                    total = acct.get_total_count(folder)
                    print(f'    {loaded}/{total} emails loaded')
                    log.info('Account %s folder %s: %d/%d loaded', name, folder, loaded, total)
                except Exception as e:
                    print(f'    Failed: {e}')
                    log.exception('Failed to load folder %s on %s', folder, name)
            accounts[name] = acct
        except Exception as e:
            print(f'  Failed to connect: {e}', file=sys.stderr)
            log.exception('Failed to connect account %s', name)
            sys.exit(1)

    if not accounts:
        print('No accounts configured', file=sys.stderr)
        log.error('No accounts configured')
        sys.exit(1)

    fuse_opts = {}
    if args.allow_other:
        fuse_opts['allow_other'] = True

    fs = EmailFS(accounts)
    print(f'Mounting at {args.mountpoint}')
    log.info('Mounting at %s', args.mountpoint)
    try:
        FUSE(fs, args.mountpoint, foreground=foreground,
             debug=args.debug, nothreads=False, **fuse_opts)
    except Exception:
        log.exception('FUSE mount failed')
        raise
    finally:
        log.info('Unmounting, disconnecting accounts')
        for acct in accounts.values():
            acct.disconnect()


if __name__ == '__main__':
    main()
