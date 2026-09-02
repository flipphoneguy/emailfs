import imaplib
import logging
import smtplib
import email
import email.header
import email.utils
import email.mime.multipart
import email.mime.text
import email.mime.base
import email.encoders
import socket
import threading
import json
import os
import re
from datetime import datetime
from dataclasses import dataclass, field

log = logging.getLogger('emailfs.mail')

# IMAP status responses arrive as bytes; anything non-OK we treat as a failure.
_TRANSIENT = (imaplib.IMAP4.error, imaplib.IMAP4.abort, socket.timeout, OSError, ConnectionError)


def safe_filename(name):
    """Reduce a sender-supplied attachment name to a single safe readdir entry: drop control characters (folded MIME headers leave newlines) and strip any path components."""
    name = ''.join(' ' if ord(c) < 32 else c for c in name)
    name = os.path.basename(name.replace('\\', '/')).strip()
    if name in ('', '.', '..'):
        return 'unnamed'
    return name


def decode_header_value(value):
    if not value:
        return ''
    parts = email.header.decode_header(value)
    result = []
    for data, charset in parts:
        if isinstance(data, bytes):
            try:
                result.append(data.decode(charset or 'utf-8', errors='replace'))
            except (LookupError, UnicodeDecodeError):
                result.append(data.decode('utf-8', errors='replace'))
        else:
            result.append(data)
    return ''.join(result)


def parse_address(value):
    if not value:
        return '', ''
    decoded = decode_header_value(value)
    name, addr = email.utils.parseaddr(decoded)
    return name, addr


def sanitize_for_dirname(s, max_len=60):
    s = s.replace('/', '_').replace('\0', '').replace('\n', ' ').replace('\r', '')
    if len(s) > max_len:
        s = s[:max_len]
    return s or 'unknown'


def decode_payload(part, fallback_charset='utf-8'):
    data = part.get_payload(decode=True)
    if data is None:
        return ''
    charset = part.get_content_charset() or fallback_charset
    for enc in [charset, 'utf-8', 'latin-1']:
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode('utf-8', errors='replace')


@dataclass
class Email:
    uid: str
    from_addr: str
    from_name: str
    to: str
    to_name: str
    cc: str
    subject: str
    timestamp: float
    message_id: str
    read: bool
    dirname: str
    body_text: str = None
    body_html: str = None
    has_attachments: bool = False
    attachment_list: list = field(default_factory=list)
    _body_fetched: bool = field(default=False, repr=False)
    _attach_fetched: bool = field(default=False, repr=False)
    _attach_data: list = field(default_factory=list, repr=False)

    def to_cache_dict(self):
        return {
            'uid': self.uid, 'from_addr': self.from_addr,
            'from_name': self.from_name, 'to': self.to,
            'to_name': self.to_name, 'cc': self.cc,
            'subject': self.subject, 'timestamp': self.timestamp,
            'message_id': self.message_id, 'read': self.read,
            'dirname': self.dirname, 'has_attachments': self.has_attachments,
            'attachment_list': self.attachment_list,
        }

    @classmethod
    def from_cache_dict(cls, d):
        return cls(
            uid=d['uid'], from_addr=d['from_addr'], from_name=d['from_name'],
            to=d['to'], to_name=d.get('to_name', ''), cc=d.get('cc', ''),
            subject=d['subject'], timestamp=d['timestamp'],
            message_id=d.get('message_id', ''), read=d.get('read', False),
            dirname=d['dirname'], has_attachments=d.get('has_attachments', False),
            attachment_list=d.get('attachment_list', []),
        )

    def info_text(self):
        dt = datetime.fromtimestamp(self.timestamp).strftime('%Y-%m-%d %H:%M:%S')
        from_display = f'{self.from_name} <{self.from_addr}>' if self.from_name else self.from_addr
        lines = [
            f'From: {from_display}',
            f'To: {self.to}',
        ]
        if self.cc:
            lines.append(f'CC: {self.cc}')
        lines.extend([
            f'Subject: {self.subject}',
            f'Date: {dt}',
            f'Message-ID: {self.message_id}',
            f'Read: {"yes" if self.read else "no"}',
            f'UID: {self.uid}',
        ])
        if self.attachment_list:
            lines.append(f'Attachments: {", ".join(a["name"] for a in self.attachment_list)}')
        return '\n'.join(lines) + '\n'


class ImapConnection:
    """One IMAP socket with its own lock, selected-folder tracking, and reconnect-on-failure retry. imaplib is not thread-safe, so every network operation runs through run(), which holds the lock for the whole op."""

    def __init__(self, label, host, port, use_ssl, user, password, timeout, retry):
        self.label = label
        self.host = host
        self.port = port
        self.use_ssl = use_ssl
        self.user = user
        self.password = password
        self.timeout = timeout
        self.retry = max(1, retry)
        self.lock = threading.RLock()
        self._imap = None
        self._selected = None

    def connect(self):
        self.close()
        if self.use_ssl:
            self._imap = imaplib.IMAP4_SSL(self.host, self.port, timeout=self.timeout)
        else:
            self._imap = imaplib.IMAP4(self.host, self.port, timeout=self.timeout)
        self._imap.login(self.user, self.password)
        self._selected = None
        log.info('IMAP connected (%s) to %s:%s', self.label, self.host, self.port)

    def close(self):
        if self._imap is not None:
            try:
                self._imap.logout()
            except Exception:
                pass
            self._imap = None
            self._selected = None

    def select(self, folder, force=False):
        """Select folder if not already selected. Must be called from inside run() (the lock is held there). Returns the EXISTS count, or None. Pass force=True to reselect and get a fresh count even when it is already the current folder."""
        if not force and self._selected == folder:
            return None
        status, data = self._imap.select(f'"{folder}"')
        if status != 'OK':
            raise imaplib.IMAP4.error(f'SELECT {folder!r} failed: {status}')
        self._selected = folder
        try:
            return int(data[0])
        except (TypeError, ValueError, IndexError):
            return None

    def run(self, func):
        """Run func(imap) under the lock, reconnecting and retrying on transient network/IMAP errors."""
        with self.lock:
            if self._imap is None:
                self.connect()
            for attempt in range(self.retry):
                try:
                    return func(self._imap)
                except _TRANSIENT as e:
                    if attempt == self.retry - 1:
                        log.error('IMAP op failed (%s) after %d attempts: %s',
                                  self.label, self.retry, e)
                        raise
                    log.warning('IMAP op failed (%s) attempt %d/%d, reconnecting: %s',
                                self.label, attempt + 1, self.retry, e)
                    try:
                        self.connect()
                    except _TRANSIENT as ce:
                        log.warning('reconnect failed (%s): %s', self.label, ce)


class Account:
    def __init__(self, name, config, cache_dir, page_size=50):
        self.name = name
        self.email_address = config['email']
        self.password = config['password']
        self.imap_host = config['imap_host']
        self.imap_port = config.get('imap_port', 993)
        self.imap_ssl = config.get('imap_ssl', True)
        self.smtp_host = config['smtp_host']
        self.smtp_port = config.get('smtp_port', 587)
        self.smtp_ssl = config.get('smtp_ssl', False)
        self.smtp_starttls = config.get('smtp_starttls', True)
        self.timeout = config.get('timeout', 15)
        self.retry = config.get('retry', 3)
        self.page_size = page_size
        self.poll_interval = config.get('poll_interval', 30)
        self.prefetch_batch = config.get('prefetch_batch', 20)

        self.cache_dir = os.path.join(cache_dir, name)
        os.makedirs(self.cache_dir, exist_ok=True)
        os.makedirs(os.path.join(self.cache_dir, 'bodies'), exist_ok=True)

        self.primary = ImapConnection('primary', self.imap_host, self.imap_port,
                                      self.imap_ssl, self.email_address,
                                      self.password, self.timeout, self.retry)
        self.background = ImapConnection('background', self.imap_host, self.imap_port,
                                         self.imap_ssl, self.email_address,
                                         self.password, self.timeout, self.retry)

        # data_lock guards all the in-memory state below. Held only for the brief dict updates, never across a network round-trip.
        self.data_lock = threading.RLock()
        self.folder_list = []
        self.folder_delimiter = '/'
        self.emails = {}
        self.dir_to_uid = {}
        self.all_uids = {}
        self.total_counts = {}
        self.all_loaded = {}

        self._load_cache()
        self._bg_thread = None
        self._bg_stop = threading.Event()

    # -- connection lifecycle --

    def connect(self):
        """Establish the primary connection (called before mount)."""
        self.primary.connect()

    def reconnect_primary(self):
        """Re-open the primary connection. Called from init() after libfuse may have forked, so the daemonized process gets its own fresh socket rather than one inherited across fork()."""
        try:
            self.primary.connect()
        except Exception:
            log.exception('primary reconnect failed for %s', self.name)

    def disconnect(self):
        self.stop_background()
        try:
            self.save_cache()
        except Exception:
            log.exception('save_cache failed for %s', self.name)
        self.primary.close()
        self.background.close()

    # -- folders --

    def list_folders(self):
        def op(imap):
            status, data = imap.list()
            if status != 'OK':
                raise imaplib.IMAP4.error('LIST failed')
            folders = []
            delimiter = '/'
            for item in data:
                if isinstance(item, bytes):
                    item = item.decode('utf-8', errors='replace')
                match = re.match(r'\(([^)]*)\)\s+"(.+)"\s+"?(.+?)"?\s*$', item)
                if match:
                    flags, delim, folder_name = match.groups()
                    delimiter = delim
                    folder_name = folder_name.strip('"')
                    if '\\Noselect' not in flags:
                        folders.append(folder_name)
            with self.data_lock:
                self.folder_delimiter = delimiter
                self.folder_list = folders
            return folders

        return self.primary.run(op)

    def get_folder_tree(self):
        with self.data_lock:
            folders = list(self.folder_list)
            delim = self.folder_delimiter
        tree = {}
        for folder in folders:
            node = tree
            for part in folder.split(delim):
                node = node.setdefault(part, {})
        return tree

    # -- initial load --

    def fetch_initial(self, folder):
        def op(imap):
            self.primary.select(folder)
            status, data = imap.uid('SEARCH', None, 'ALL')
            if status != 'OK':
                log.warning('fetch_initial SEARCH failed on %s/%s: %s', self.name, folder, status)
                return
            uid_list = data[0].decode().split() if data[0] else []
            with self.data_lock:
                self.all_uids[folder] = uid_list
                self.total_counts[folder] = len(uid_list)
                self.emails.setdefault(folder, {})
                self.dir_to_uid.setdefault(folder, {})

            if not uid_list:
                with self.data_lock:
                    self.all_loaded[folder] = True
                return

            with self.data_lock:
                cached = set(self.emails.get(folder, {}).keys())
            to_fetch = [u for u in uid_list[-self.page_size:] if u not in cached]
            if to_fetch:
                self._fetch_headers(imap, folder, to_fetch)

            if len(uid_list) <= self.page_size:
                with self.data_lock:
                    self.all_loaded[folder] = True

        self.primary.run(op)

    def fetch_more(self, folder):
        with self.data_lock:
            if self.all_loaded.get(folder, False):
                return 0
            all_uids = list(self.all_uids.get(folder, []))
            loaded = set(self.emails.get(folder, {}).keys())
        unloaded = [u for u in all_uids if u not in loaded]
        if not unloaded:
            with self.data_lock:
                self.all_loaded[folder] = True
            return 0

        to_fetch = unloaded[-self.page_size:]

        def op(imap):
            self.primary.select(folder)
            self._fetch_headers(imap, folder, to_fetch)

        self.primary.run(op)

        with self.data_lock:
            loaded_now = set(self.emails.get(folder, {}).keys())
            if not [u for u in self.all_uids.get(folder, []) if u not in loaded_now]:
                self.all_loaded[folder] = True
        return len(to_fetch)

    def _fetch_headers(self, imap, folder, uids):
        """Fetch and store headers for uids. Runs on whichever connection the caller holds (imap arg); the folder must already be selected."""
        if not uids:
            return
        status, data = imap.uid('FETCH', ','.join(uids),
            '(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)] BODYSTRUCTURE)')
        if status != 'OK':
            log.warning('_fetch_headers FETCH failed on %s/%s: %s', self.name, folder, status)
            return

        parsed = []
        i = 0
        while i < len(data):
            item = data[i]
            if isinstance(item, tuple) and len(item) >= 2:
                meta_line = item[0]
                header_data = item[1]
                if isinstance(meta_line, bytes):
                    meta_line = meta_line.decode('utf-8', errors='replace')

                uid_match = re.search(r'UID\s+(\d+)', meta_line)
                if not uid_match:
                    i += 1
                    continue
                flag_match = re.search(r'FLAGS\s+\(([^)]*)\)', meta_line)
                uid = uid_match.group(1)
                flags = flag_match.group(1).split() if flag_match else []
                has_attach = '"attachment"' in meta_line.lower()

                msg = email.message_from_bytes(header_data)
                from_name, from_addr = parse_address(msg.get('From', ''))
                to_name, to_addr = parse_address(msg.get('To', ''))
                cc = decode_header_value(msg.get('CC', ''))
                subject = decode_header_value(msg.get('Subject', ''))
                message_id = (msg.get('Message-ID', '') or '').strip()
                try:
                    timestamp = email.utils.parsedate_to_datetime(msg.get('Date', '')).timestamp()
                except Exception:
                    timestamp = 0.0

                parsed.append({
                    'uid': uid, 'from_addr': from_addr, 'from_name': from_name,
                    'to': to_addr, 'to_name': to_name, 'cc': cc, 'subject': subject,
                    'timestamp': timestamp, 'message_id': message_id,
                    'read': '\\Seen' in flags, 'has_attach': has_attach,
                })
            i += 1

        with self.data_lock:
            self.emails.setdefault(folder, {})
            self.dir_to_uid.setdefault(folder, {})
            for h in parsed:
                dirname = self._make_dirname_locked(h['timestamp'], h['from_addr'], folder)
                em = Email(
                    uid=h['uid'], from_addr=h['from_addr'], from_name=h['from_name'],
                    to=h['to'], to_name=h['to_name'], cc=h['cc'], subject=h['subject'],
                    timestamp=h['timestamp'], message_id=h['message_id'], read=h['read'],
                    dirname=dirname, has_attachments=h['has_attach'],
                )
                self._load_cached_body(folder, em)
                self.emails[folder][h['uid']] = em
                self.dir_to_uid[folder][em.dirname] = h['uid']

    def _load_cached_body(self, folder, em):
        for ext, attr in (('txt', 'body_text'), ('html', 'body_html')):
            path = self._body_path(folder, em.uid, ext)
            if os.path.exists(path):
                try:
                    with open(path, 'r', errors='replace') as f:
                        setattr(em, attr, f.read())
                    em._body_fetched = True
                except OSError:
                    log.warning('failed reading cached body %s', path)

    def _make_dirname_locked(self, timestamp, from_addr, folder):
        if timestamp > 0:
            date_part = datetime.fromtimestamp(timestamp).strftime('%Y%m%d-%H%M%S')
        else:
            date_part = '00000000-000000'
        sender = sanitize_for_dirname(from_addr) if from_addr else 'unknown'
        base = f'{date_part}.{sender}'
        existing = self.dir_to_uid.get(folder, {})
        if base not in existing:
            return base
        n = 2
        while f'{base}-{n}' in existing:
            n += 1
        return f'{base}-{n}'

    # -- lookups (read-only, cache) --

    def get_email_by_dirname(self, folder, dirname):
        if dirname.startswith('+'):
            dirname = dirname[1:]
        with self.data_lock:
            uid = self.dir_to_uid.get(folder, {}).get(dirname)
            if uid:
                return self.emails.get(folder, {}).get(uid)
        return None

    def get_email(self, folder, uid):
        with self.data_lock:
            return self.emails.get(folder, {}).get(uid)

    def get_display_dirname(self, em):
        return em.dirname if em.read else '+' + em.dirname

    def get_folder_emails(self, folder):
        with self.data_lock:
            return list(self.emails.get(folder, {}).values())

    def get_loaded_count(self, folder):
        with self.data_lock:
            return len(self.emails.get(folder, {}))

    def get_total_count(self, folder):
        with self.data_lock:
            return self.total_counts.get(folder, 0)

    def is_all_loaded(self, folder):
        with self.data_lock:
            return self.all_loaded.get(folder, False)

    # -- bodies / attachments --

    def fetch_body(self, folder, uid):
        with self.data_lock:
            em = self.emails.get(folder, {}).get(uid)
        if not em or em._body_fetched:
            return em
        return self._fetch_full(self.primary, folder, uid)

    def _fetch_full(self, conn, folder, uid):
        """Fetch the whole message and parse body + attachments. Bodies are cached to disk but attachment data is not, so this is the only way to get attachment bytes even when the body is already cached."""
        with self.data_lock:
            em = self.emails.get(folder, {}).get(uid)
        if not em:
            return None

        def op(imap):
            conn.select(folder)
            status, data = imap.uid('FETCH', uid, '(BODY.PEEK[])')
            if status != 'OK':
                log.warning('fetch body FETCH failed on %s/%s uid %s: %s',
                            self.name, folder, uid, status)
                return
            for item in data:
                if isinstance(item, tuple) and len(item) >= 2:
                    self._parse_and_store_body(folder, em, item[1])
                    break

        conn.run(op)
        return em

    def _parse_and_store_body(self, folder, em, raw):
        msg = email.message_from_bytes(raw)
        text_parts = []
        html_parts = []
        attachments = []

        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                disposition = str(part.get('Content-Disposition', ''))
                if 'attachment' in disposition:
                    fname = part.get_filename()
                    fname = decode_header_value(fname) if fname else 'unnamed'
                    fname = safe_filename(fname)
                    payload = part.get_payload(decode=True)
                    attachments.append({'name': fname, 'size': len(payload) if payload else 0,
                                        'data': payload})
                elif content_type == 'text/plain':
                    text_parts.append(decode_payload(part))
                elif content_type == 'text/html':
                    html_parts.append(decode_payload(part))
        else:
            content_type = msg.get_content_type()
            if content_type == 'text/html':
                html_parts.append(decode_payload(msg))
            else:
                text_parts.append(decode_payload(msg))

        with self.data_lock:
            em.body_text = '\n'.join(text_parts) if text_parts else None
            em.body_html = '\n'.join(html_parts) if html_parts else None
            em.has_attachments = len(attachments) > 0
            em.attachment_list = [{'name': a['name'], 'size': a['size']} for a in attachments]
            em._attach_data = attachments
            em._attach_fetched = True
            em._body_fetched = True

        self._write_body_cache(folder, em)

    def _write_body_cache(self, folder, em):
        folder_dir = os.path.join(self.cache_dir, 'bodies', folder.replace('/', '_'))
        try:
            os.makedirs(folder_dir, exist_ok=True)
            if em.body_text:
                with open(os.path.join(folder_dir, f'{em.uid}.txt'), 'w') as f:
                    f.write(em.body_text)
            if em.body_html:
                with open(os.path.join(folder_dir, f'{em.uid}.html'), 'w') as f:
                    f.write(em.body_html)
        except OSError:
            log.warning('failed writing body cache for %s/%s uid %s', self.name, folder, em.uid)

    def _body_path(self, folder, uid, ext):
        return os.path.join(self.cache_dir, 'bodies', folder.replace('/', '_'), f'{uid}.{ext}')

    def fetch_attachment_data(self, folder, uid):
        with self.data_lock:
            em = self.emails.get(folder, {}).get(uid)
            if em and em._attach_fetched:
                return em._attach_data
        if not em:
            return []
        # Force a full fetch even if the body is already cached: attachment bytes are never stored on disk.
        self._fetch_full(self.primary, folder, uid)
        return em._attach_data

    # -- mutations --

    def mark_read(self, folder, uid):
        with self.data_lock:
            em = self.emails.get(folder, {}).get(uid)
            if not em or em.read:
                return

        def op(imap):
            self.primary.select(folder)
            imap.uid('STORE', uid, '+FLAGS', '(\\Seen)')

        try:
            self.primary.run(op)
            with self.data_lock:
                em.read = True
        except Exception:
            # Leave it unread: the poller stays truthful to the server and the next body read retries the STORE.
            log.warning('mark_read failed on %s/%s uid %s, leaving it unread',
                        self.name, folder, uid)

    def move_email(self, src_folder, uid, dest_folder):
        def op(imap):
            self.primary.select(src_folder)
            status, _ = imap.uid('COPY', uid, f'"{dest_folder}"')
            if status != 'OK':
                raise imaplib.IMAP4.error(f'COPY to {dest_folder} failed')
            imap.uid('STORE', uid, '+FLAGS', '(\\Deleted)')
            self._expunge_uid(imap, uid)
            # COPY gives the message a new UID in the destination; pull it in now so it shows without waiting for a poll.
            self._pull_new_uids(self.primary, dest_folder)

        self.primary.run(op)
        self._forget_uid(src_folder, uid)
        log.info('moved %s uid %s: %s -> %s', self.name, uid, src_folder, dest_folder)

    def delete_email(self, folder, uid):
        def op(imap):
            self.primary.select(folder)
            imap.uid('STORE', uid, '+FLAGS', '(\\Deleted)')
            self._expunge_uid(imap, uid)

        self.primary.run(op)
        self._forget_uid(folder, uid)
        log.info('deleted %s/%s uid %s', self.name, folder, uid)

    def _expunge_uid(self, imap, uid):
        """Expunge just this UID via UIDPLUS when available, so other \\Deleted messages in the folder are left untouched."""
        if 'UIDPLUS' in getattr(imap, 'capabilities', ()):
            imap.uid('EXPUNGE', uid)
        else:
            imap.expunge()

    def _forget_uid(self, folder, uid):
        with self.data_lock:
            em = self.emails.get(folder, {}).pop(uid, None)
            if em:
                self.dir_to_uid.get(folder, {}).pop(em.dirname, None)
            uids = self.all_uids.get(folder)
            if uids and uid in uids:
                uids.remove(uid)
                self.total_counts[folder] = len(uids)

    # -- search --

    def search(self, folder, query):
        def op(imap):
            self.primary.select(folder)
            q = query.strip()
            upper = q.upper()
            keywords = ('FROM', 'TO', 'SUBJECT', 'BODY', 'SINCE', 'BEFORE', 'ON', 'ALL',
                        'UNSEEN', 'SEEN', 'FLAGGED', 'UNFLAGGED', 'TEXT', 'OR', 'NOT',
                        'NEW', 'OLD', 'RECENT')
            if any(upper.startswith(k) for k in keywords):
                search_query = q
            else:
                escaped = q.replace('\\', '\\\\').replace('"', '\\"')
                search_query = f'TEXT "{escaped}"'
            status, data = imap.uid('SEARCH', None, search_query)
            if status != 'OK':
                log.warning('search failed on %s/%s: %s', self.name, folder, status)
                return []
            return data[0].decode().split() if data[0] else []

        return self.primary.run(op)

    def load_uids(self, folder, uids, cap=100):
        if not uids:
            return
        with self.data_lock:
            loaded = set(self.emails.get(folder, {}).keys())
        missing = [u for u in uids if u not in loaded][:cap]
        if not missing:
            return

        def op(imap):
            self.primary.select(folder)
            self._fetch_headers(imap, folder, missing)

        self.primary.run(op)

    # -- sending --

    def send_email(self, to_addrs, subject, body_text, body_html=None,
                   cc=None, bcc=None, attachments=None,
                   in_reply_to=None, references=None):
        msg = email.mime.multipart.MIMEMultipart('mixed')
        msg['From'] = self.email_address
        msg['To'] = ', '.join(to_addrs) if isinstance(to_addrs, list) else to_addrs
        if cc:
            msg['Cc'] = ', '.join(cc) if isinstance(cc, list) else cc
        msg['Subject'] = str(email.header.Header(subject, 'utf-8'))
        msg['Date'] = email.utils.formatdate(localtime=True)
        msg['Message-ID'] = email.utils.make_msgid()
        if in_reply_to:
            msg['In-Reply-To'] = in_reply_to
        if references:
            msg['References'] = references

        body_part = email.mime.multipart.MIMEMultipart('alternative')
        if body_text:
            body_part.attach(email.mime.text.MIMEText(body_text, 'plain', 'utf-8'))
        if body_html:
            body_part.attach(email.mime.text.MIMEText(body_html, 'html', 'utf-8'))
        if not body_text and not body_html:
            body_part.attach(email.mime.text.MIMEText('', 'plain', 'utf-8'))
        msg.attach(body_part)

        if attachments:
            for att in attachments:
                part = email.mime.base.MIMEBase('application', 'octet-stream')
                part.set_payload(att['data'] or b'')
                email.encoders.encode_base64(part)
                part.add_header('Content-Disposition', 'attachment', filename=att['name'])
                msg.attach(part)

        recipients = []
        for group in (to_addrs, cc, bcc):
            if not group:
                continue
            recipients.extend(group if isinstance(group, list) else [group])

        last_err = None
        for attempt in range(self.retry):
            try:
                self._smtp_send(recipients, msg)
                return
            except (smtplib.SMTPException, socket.timeout, OSError, ConnectionError) as e:
                last_err = e
                log.warning('SMTP send attempt %d/%d failed on %s: %s',
                            attempt + 1, self.retry, self.name, e)
        log.error('SMTP send failed on %s after %d attempts', self.name, self.retry)
        raise last_err

    def _smtp_send(self, recipients, msg):
        if self.smtp_ssl:
            smtp = smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=self.timeout)
        else:
            smtp = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=self.timeout)
        try:
            if not self.smtp_ssl and self.smtp_starttls:
                smtp.starttls()
            smtp.login(self.email_address, self.password)
            smtp.sendmail(self.email_address, recipients, msg.as_bytes())
        finally:
            try:
                smtp.quit()
            except Exception:
                pass

    # -- quota / index --

    def get_quota(self):
        def op(imap):
            status, data = imap.getquotaroot('INBOX')
            if status != 'OK':
                return None
            # Response items may be bytes, str, or a nested list of them.
            flat = []
            for item in data:
                flat.extend(item if isinstance(item, list) else [item])
            for item in flat:
                if isinstance(item, bytes):
                    item = item.decode(errors='replace')
                if isinstance(item, str):
                    m = re.search(r'STORAGE\s+(\d+)\s+(\d+)', item)
                    if m:
                        return {'used': int(m.group(1)) * 1024, 'total': int(m.group(2)) * 1024}
            return None

        try:
            return self.primary.run(op)
        except Exception as e:
            log.warning('get_quota failed on %s: %s', self.name, e)
            return None

    def generate_index(self, folder):
        emails = sorted(self.get_folder_emails(folder), key=lambda e: e.timestamp, reverse=True)
        total = self.get_total_count(folder)
        if not emails:
            return f'No emails loaded. Total: {total}\n'
        lines = []
        for em in emails:
            flag = '*' if not em.read else ' '
            dt = datetime.fromtimestamp(em.timestamp).strftime('%Y-%m-%d %H:%M')
            sender = em.from_addr[:30].ljust(30)
            att = '+' if em.has_attachments else ' '
            lines.append(f'{flag}{att} {dt}  {sender}  {em.subject[:50]}')
        header = f'Showing {len(emails)} of {total}\n' + '-' * 80 + '\n'
        return header + '\n'.join(lines) + '\n'

    # -- background sync + prefetch --

    def start_background(self):
        if self._bg_thread and self._bg_thread.is_alive():
            return
        self._bg_stop.clear()
        self._bg_thread = threading.Thread(target=self._background_loop,
                                            name=f'emailfs-bg-{self.name}', daemon=True)
        self._bg_thread.start()

    def stop_background(self):
        self._bg_stop.set()

    def _background_loop(self):
        # The connection is opened here, inside the post-fork thread, never before mount, so it survives libfuse's daemonize fork.
        try:
            self.background.connect()
        except Exception:
            log.exception('background connect failed for %s', self.name)
            return
        log.info('background loop started for %s (poll every %ss)', self.name, self.poll_interval)
        while not self._bg_stop.is_set():
            try:
                self._poll_all_folders()
            except Exception:
                log.exception('poll cycle failed for %s', self.name)
            try:
                self._prefetch_batch(self.prefetch_batch)
            except Exception:
                log.exception('prefetch batch failed for %s', self.name)
            self._bg_stop.wait(self.poll_interval)
        self.background.close()
        log.info('background loop stopped for %s', self.name)

    def _poll_all_folders(self):
        with self.data_lock:
            folders = list(self.folder_list)
        for folder in folders:
            if self._bg_stop.is_set():
                return
            try:
                self._sync_folder(folder)
            except Exception:
                log.exception('sync failed for %s/%s', self.name, folder)

    def _pull_new_uids(self, conn, folder):
        """Select folder and fetch headers for any UIDs above our highest known one. Returns the list of new UIDs. Runs on the given connection."""
        conn.select(folder)
        imap = conn._imap
        with self.data_lock:
            cached = list(self.all_uids.get(folder, []))
        cached_set = set(cached)
        if cached:
            max_uid = max(int(u) for u in cached)
            status, data = imap.uid('SEARCH', None, f'UID {max_uid + 1}:*')
        else:
            status, data = imap.uid('SEARCH', None, 'ALL')
        found = data[0].decode().split() if (status == 'OK' and data and data[0]) else []
        new_uids = [u for u in found if u not in cached_set]
        if not new_uids:
            return []
        with self.data_lock:
            loaded = set(self.emails.get(folder, {}).keys())
        to_fetch = [u for u in new_uids if u not in loaded]
        if to_fetch:
            self._fetch_headers(imap, folder, to_fetch)
        with self.data_lock:
            uids = self.all_uids.setdefault(folder, [])
            for u in new_uids:
                if u not in uids:
                    uids.append(u)
            self.total_counts[folder] = len(uids)
        return new_uids

    def _sync_folder(self, folder):
        def op(imap):
            # force=True so we get a current EXISTS even when this is already the selected folder (single-folder accounts never switch away).
            exists = self.background.select(folder, force=True)
            new_uids = self._pull_new_uids(self.background, folder)
            if new_uids:
                log.info('poll %s/%s: %d new', self.name, folder, len(new_uids))

            # Deletions: server's message count is below what we now know about.
            with self.data_lock:
                known = len(self.all_uids.get(folder, []))
            if exists is not None and exists < known:
                status, data = imap.uid('SEARCH', None, 'ALL')
                server = data[0].decode().split() if (status == 'OK' and data and data[0]) else []
                self._reconcile_uids(folder, server)

            # Flag sync for the headers we have loaded.
            with self.data_lock:
                loaded_uids = list(self.emails.get(folder, {}).keys())
            if loaded_uids:
                status, data = imap.uid('FETCH', ','.join(loaded_uids), '(FLAGS)')
                if status == 'OK':
                    self._apply_flags(folder, data)

        self.background.run(op)

    def _reconcile_uids(self, folder, server_uids):
        server_set = set(server_uids)
        with self.data_lock:
            removed = [u for u in self.all_uids.get(folder, []) if u not in server_set]
            for u in removed:
                em = self.emails.get(folder, {}).pop(u, None)
                if em:
                    self.dir_to_uid.get(folder, {}).pop(em.dirname, None)
            self.all_uids[folder] = list(server_uids)
            self.total_counts[folder] = len(server_uids)
        if removed:
            log.info('poll %s/%s: %d deleted elsewhere', self.name, folder, len(removed))

    def _apply_flags(self, folder, data):
        updates = []
        for item in data:
            line = item[0] if isinstance(item, tuple) else item
            if isinstance(line, bytes):
                line = line.decode('utf-8', errors='replace')
            if not isinstance(line, str):
                continue
            uid_match = re.search(r'UID\s+(\d+)', line)
            flag_match = re.search(r'FLAGS\s+\(([^)]*)\)', line)
            if not uid_match:
                continue
            updates.append((uid_match.group(1),
                            '\\Seen' in (flag_match.group(1).split() if flag_match else [])))
        with self.data_lock:
            folder_emails = self.emails.get(folder, {})
            for uid, seen in updates:
                em = folder_emails.get(uid)
                if em:
                    em.read = seen

    def _prefetch_batch(self, limit):
        with self.data_lock:
            pending = []
            for folder, emails in self.emails.items():
                for uid, em in emails.items():
                    if not em._body_fetched:
                        pending.append((folder, uid))
                        if len(pending) >= limit:
                            break
                if len(pending) >= limit:
                    break
        for folder, uid in pending:
            if self._bg_stop.is_set():
                return
            try:
                self._fetch_full(self.background, folder, uid)
            except Exception:
                log.debug('prefetch body failed %s/%s uid %s', self.name, folder, uid, exc_info=True)

    # -- cache persistence --

    def _cache_path(self):
        return os.path.join(self.cache_dir, 'cache.json')

    def _load_cache(self):
        path = self._cache_path()
        if not os.path.exists(path):
            return
        try:
            with open(path, 'r') as f:
                data = json.load(f)
            self.folder_list = data.get('folders', [])
            self.folder_delimiter = data.get('delimiter', '/')
            self.total_counts = data.get('totals', {})
            self.all_uids = data.get('uids', {})
            self.all_loaded = data.get('all_loaded', {})
            for folder, emails_dict in data.get('emails', {}).items():
                self.emails[folder] = {}
                self.dir_to_uid[folder] = {}
                for uid, edata in emails_dict.items():
                    em = Email.from_cache_dict(edata)
                    self._load_cached_body(folder, em)
                    self.emails[folder][uid] = em
                    self.dir_to_uid[folder][em.dirname] = uid
        except (json.JSONDecodeError, KeyError, TypeError, OSError) as e:
            log.warning('failed to load cache for %s, ignoring: %s', self.name, e)

    def save_cache(self):
        with self.data_lock:
            data = {
                'folders': list(self.folder_list),
                'delimiter': self.folder_delimiter,
                'totals': dict(self.total_counts),
                'uids': {f: list(u) for f, u in self.all_uids.items()},
                'all_loaded': dict(self.all_loaded),
                'emails': {f: {uid: em.to_cache_dict() for uid, em in emails.items()}
                           for f, emails in self.emails.items()},
            }
        path = self._cache_path()
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(data, f)
        os.replace(tmp, path)
