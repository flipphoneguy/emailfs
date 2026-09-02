import os
import errno
import logging
import time
import threading
import email.encoders
from stat import S_IFDIR, S_IFREG, S_IFLNK

from emailfs._fuse import Operations, FuseOSError

log = logging.getLogger('emailfs.fs')

SEND_TYPES = ('compose_send', 'reply_send', 'forward_send')


class ComposeState:
    def __init__(self):
        self.to = ''
        self.cc = ''
        self.bcc = ''
        self.subject = ''
        self.body_text = ''
        self.body_html = ''
        self.attachments = {}


class EmailFS(Operations):
    def __init__(self, accounts):
        self.accounts = accounts
        self.fd = 0
        self.fd_lock = threading.Lock()
        self.compose = {}
        self.reply_state = {}
        self.forward_state = {}
        self.search_queries = {}
        self.search_results = {}
        self.open_files = {}
        self._send_fds = {}
        self._search_fds = {}
        self._sending = set()
        self._last_send = {}
        now = time.time()
        self._mount_time = now

    def _next_fd(self):
        with self.fd_lock:
            self.fd += 1
            return self.fd

    def init(self, path):
        # Runs after libfuse may have daemonized (forked). Reconnect and start threads here so nothing that must survive the fork was created in the parent.
        for acct in self.accounts.values():
            acct.reconnect_primary()
            acct.start_background()

    # -- path parsing --

    def _parse_path(self, path):
        parts = [p for p in path.split('/') if p]
        if not parts:
            return {'type': 'root'}

        account_name = parts[0]
        if account_name not in self.accounts:
            return None

        acct = self.accounts[account_name]
        if len(parts) == 1:
            return {'type': 'account', 'account': account_name}

        if parts[1] == 'new':
            return self._parse_compose(account_name, parts[2:])
        if parts[1] == 'search':
            return self._parse_search(account_name, parts[2:])

        folder, remaining = self._resolve_folder(acct, parts[1:])
        if folder is None:
            tree = acct.get_folder_tree()
            node = tree
            for i, part in enumerate(parts[1:]):
                if part in node and isinstance(node[part], dict) and node[part]:
                    if i == len(parts) - 2:
                        return {'type': 'folder_group', 'account': account_name, 'parts': parts[1:]}
                    node = node[part]
                else:
                    break
            return None

        if not remaining:
            return {'type': 'folder', 'account': account_name, 'folder': folder}

        first = remaining[0]
        if first == '.index':
            return {'type': 'index', 'account': account_name, 'folder': folder}
        if first == '.more':
            return {'type': 'more', 'account': account_name, 'folder': folder}

        dirname = first[1:] if first.startswith('+') else first
        em = acct.get_email_by_dirname(folder, dirname)
        if not em:
            return None

        if len(remaining) == 1:
            return {'type': 'email', 'account': account_name, 'folder': folder, 'email': em}

        item = remaining[1]
        base = {'account': account_name, 'folder': folder, 'email': em}

        if item == 'info':
            return {**base, 'type': 'email_info'}
        if item == 'body.txt':
            return {**base, 'type': 'email_body_txt'}
        if item == 'body.html':
            return {**base, 'type': 'email_body_html'}
        if item == 'attachments':
            if len(remaining) == 2:
                return {**base, 'type': 'email_attachments'}
            if len(remaining) == 3:
                return {**base, 'type': 'email_attachment_file', 'filename': remaining[2]}
        if item == '.reply':
            return self._parse_reply(account_name, folder, em, remaining[2:])
        if item == '.forward':
            return self._parse_forward(account_name, folder, em, remaining[2:])

        return None

    def _resolve_folder(self, acct, parts):
        delim = acct.folder_delimiter
        for i in range(len(parts), 0, -1):
            candidate = delim.join(parts[:i])
            if candidate in acct.folder_list:
                return candidate, parts[i:]
        if len(parts) >= 1 and parts[0] == 'INBOX':
            return 'INBOX', parts[1:]
        return None, parts

    def _parse_compose(self, account, parts):
        base = {'account': account}
        if not parts:
            return {**base, 'type': 'compose'}
        if parts[0] == 'to':
            return {**base, 'type': 'compose_to'}
        if parts[0] == 'cc':
            return {**base, 'type': 'compose_cc'}
        if parts[0] == 'bcc':
            return {**base, 'type': 'compose_bcc'}
        if parts[0] == 'subject':
            return {**base, 'type': 'compose_subject'}
        if parts[0] == 'body.txt':
            return {**base, 'type': 'compose_body'}
        if parts[0] == 'attachments':
            if len(parts) == 1:
                return {**base, 'type': 'compose_attachments'}
            return {**base, 'type': 'compose_attachment_file', 'filename': parts[1]}
        if parts[0] == 'send':
            return {**base, 'type': 'compose_send'}
        if parts[0] == '.error':
            return {**base, 'type': 'compose_error'}
        return None

    def _parse_reply(self, account, folder, em, parts):
        key = (account, folder, em.uid)
        base = {'account': account, 'folder': folder, 'email': em, 'key': key}
        if not parts:
            return {**base, 'type': 'reply'}
        if parts[0] == 'to':
            return {**base, 'type': 'reply_to'}
        if parts[0] == 'cc':
            return {**base, 'type': 'reply_cc'}
        if parts[0] == 'body.txt':
            return {**base, 'type': 'reply_body'}
        if parts[0] == 'send':
            return {**base, 'type': 'reply_send'}
        if parts[0] == '.error':
            return {**base, 'type': 'reply_error'}
        return None

    def _parse_forward(self, account, folder, em, parts):
        key = (account, folder, em.uid)
        base = {'account': account, 'folder': folder, 'email': em, 'key': key}
        if not parts:
            return {**base, 'type': 'forward'}
        if parts[0] == 'to':
            return {**base, 'type': 'forward_to'}
        if parts[0] == 'body.txt':
            return {**base, 'type': 'forward_body'}
        if parts[0] == 'send':
            return {**base, 'type': 'forward_send'}
        if parts[0] == '.error':
            return {**base, 'type': 'forward_error'}
        return None

    def _parse_search(self, account, parts):
        base = {'account': account}
        if not parts:
            return {**base, 'type': 'search'}
        if parts[0] == 'query':
            return {**base, 'type': 'search_query'}
        if parts[0] == 'results':
            if len(parts) == 1:
                return {**base, 'type': 'search_results'}
            return {**base, 'type': 'search_result_link', 'name': parts[1]}
        return None

    # -- helpers --

    def _dir_stat(self, t=None):
        t = t or self._mount_time
        return {
            'st_mode': S_IFDIR | 0o755,
            'st_nlink': 2,
            'st_size': 0,
            'st_ctime': t, 'st_mtime': t, 'st_atime': t,
        }

    def _file_stat(self, size, t=None, mode=0o444):
        t = t or self._mount_time
        return {
            'st_mode': S_IFREG | mode,
            'st_nlink': 1,
            'st_size': size,
            'st_ctime': t, 'st_mtime': t, 'st_atime': t,
        }

    def _link_stat(self, t=None):
        t = t or self._mount_time
        return {
            'st_mode': S_IFLNK | 0o777,
            'st_nlink': 1,
            'st_size': 0,
            'st_ctime': t, 'st_mtime': t, 'st_atime': t,
        }

    def _get_compose(self, account):
        if account not in self.compose:
            self.compose[account] = ComposeState()
        return self.compose[account]

    def _get_reply(self, key, em=None):
        if key not in self.reply_state:
            rs = ComposeState()
            if em is not None:
                # Seed the defaults once so an explicitly emptied To/Cc stays empty instead of reverting to the original.
                rs.to = em.from_addr or ''
                rs.cc = em.cc or ''
            self.reply_state[key] = rs
        return self.reply_state[key]

    def _get_forward(self, key):
        if key not in self.forward_state:
            self.forward_state[key] = ComposeState()
        return self.forward_state[key]

    def _ensure_body(self, account, folder, em):
        if not em._body_fetched:
            self.accounts[account].fetch_body(folder, em.uid)

    # -- FUSE ops --

    def getattr(self, path, fh=None):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)

        t = p.get('type')

        if t in ('root', 'account', 'folder', 'folder_group', 'email',
                 'email_attachments', 'compose', 'compose_attachments',
                 'reply', 'forward', 'search', 'search_results'):
            ts = p['email'].timestamp if t == 'email' and 'email' in p else self._mount_time
            return self._dir_stat(ts)

        if t == 'email_info':
            content = p['email'].info_text()
            return self._file_stat(len(content.encode()), p['email'].timestamp)

        if t == 'email_body_txt':
            em = p['email']
            self._ensure_body(p['account'], p['folder'], em)
            text = em.body_text or ''
            return self._file_stat(len(text.encode()), em.timestamp)

        if t == 'email_body_html':
            em = p['email']
            self._ensure_body(p['account'], p['folder'], em)
            html = em.body_html or ''
            if not html:
                raise FuseOSError(errno.ENOENT)
            return self._file_stat(len(html.encode()), em.timestamp)

        if t == 'email_attachment_file':
            em = p['email']
            if not em._attach_fetched:
                self.accounts[p['account']].fetch_attachment_data(p['folder'], em.uid)
            for att in em.attachment_list:
                if att['name'] == p['filename']:
                    return self._file_stat(att['size'], em.timestamp)
            raise FuseOSError(errno.ENOENT)

        if t == 'index':
            acct = self.accounts[p['account']]
            content = acct.generate_index(p['folder'])
            return self._file_stat(len(content.encode()))

        if t == 'more':
            acct = self.accounts[p['account']]
            loaded = acct.get_loaded_count(p['folder'])
            total = acct.get_total_count(p['folder'])
            content = f'{loaded} of {total}\n'
            return self._file_stat(len(content.encode()), mode=0o644)

        if t in ('compose_to', 'compose_cc', 'compose_bcc', 'compose_subject', 'compose_body'):
            cs = self._get_compose(p['account'])
            content = {'compose_to': cs.to, 'compose_cc': cs.cc, 'compose_bcc': cs.bcc,
                       'compose_subject': cs.subject, 'compose_body': cs.body_text}.get(t, '')
            return self._file_stat(len(content.encode()), mode=0o644)

        if t in SEND_TYPES:
            return self._file_stat(0, mode=0o644)

        if t == 'compose_error':
            err = self.compose.get(p['account'] + '_error', '')
            if not err:
                raise FuseOSError(errno.ENOENT)
            return self._file_stat(len(err.encode()))

        if t == 'compose_attachment_file':
            cs = self._get_compose(p['account'])
            if p['filename'] in cs.attachments:
                return self._file_stat(len(cs.attachments[p['filename']]), mode=0o644)
            raise FuseOSError(errno.ENOENT)

        if t in ('reply_to', 'reply_cc', 'reply_body'):
            rs = self._get_reply(p['key'], p['email'])
            if t == 'reply_to':
                content = rs.to
            elif t == 'reply_cc':
                content = rs.cc
            else:
                content = rs.body_text
            return self._file_stat(len(content.encode()), mode=0o644)

        if t == 'reply_error':
            err = self.reply_state.get(str(p['key']) + '_error', '')
            if not err:
                raise FuseOSError(errno.ENOENT)
            return self._file_stat(len(err.encode()))

        if t in ('forward_to', 'forward_body'):
            fs = self._get_forward(p['key'])
            content = fs.to if t == 'forward_to' else fs.body_text
            return self._file_stat(len(content.encode()), mode=0o644)

        if t == 'forward_error':
            err = self.forward_state.get(str(p['key']) + '_error', '')
            if not err:
                raise FuseOSError(errno.ENOENT)
            return self._file_stat(len(err.encode()))

        if t == 'search_query':
            content = self.search_queries.get(p['account'], '')
            return self._file_stat(len(content.encode()), mode=0o644)

        if t == 'search_result_link':
            return self._link_stat()

        raise FuseOSError(errno.ENOENT)

    def readdir(self, path, fh):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)

        t = p.get('type')
        entries = ['.', '..']

        if t == 'root':
            entries.extend(self.accounts.keys())

        elif t == 'account':
            acct = self.accounts[p['account']]
            tree = acct.get_folder_tree()
            entries.extend(tree.keys())
            entries.extend(['new', 'search'])

        elif t == 'folder_group':
            acct = self.accounts[p['account']]
            tree = acct.get_folder_tree()
            node = tree
            for part in p['parts']:
                node = node.get(part, {})
            entries.extend(node.keys())

        elif t == 'folder':
            acct = self.accounts[p['account']]
            # No network here: the background poller keeps the cache fresh, so ls stays instant.
            for em in acct.get_folder_emails(p['folder']):
                entries.append(acct.get_display_dirname(em))
            entries.append('.index')
            if not acct.is_all_loaded(p['folder']):
                entries.append('.more')

        elif t == 'email':
            em = p['email']
            entries.extend(['info', 'body.txt'])
            self._ensure_body(p['account'], p['folder'], em)
            if em.body_html:
                entries.append('body.html')
            if em.has_attachments or em.attachment_list:
                entries.append('attachments')
            entries.extend(['.reply', '.forward'])

        elif t == 'email_attachments':
            em = p['email']
            acct = self.accounts[p['account']]
            if not em.attachment_list and not em._attach_fetched:
                acct.fetch_attachment_data(p['folder'], em.uid)
            for att in em.attachment_list:
                entries.append(att['name'])

        elif t == 'compose':
            entries.extend(['to', 'cc', 'bcc', 'subject', 'body.txt', 'attachments'])
            cs = self._get_compose(p['account'])
            if p['account'] + '_error' in self.compose:
                entries.append('.error')

        elif t == 'compose_attachments':
            cs = self._get_compose(p['account'])
            entries.extend(cs.attachments.keys())

        elif t == 'reply':
            entries.extend(['to', 'cc', 'body.txt'])
            if str(p['key']) + '_error' in self.reply_state:
                entries.append('.error')

        elif t == 'forward':
            entries.extend(['to', 'body.txt'])
            if str(p['key']) + '_error' in self.forward_state:
                entries.append('.error')

        elif t == 'search':
            entries.extend(['query', 'results'])

        elif t == 'search_results':
            results = self.search_results.get(p['account'], [])
            for r in results:
                entries.append(r['name'])

        return entries

    def read(self, path, size, offset, fh):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)

        t = p.get('type')
        data = None

        if t == 'email_info':
            data = p['email'].info_text().encode()

        elif t == 'email_body_txt':
            em = p['email']
            self._ensure_body(p['account'], p['folder'], em)
            self.accounts[p['account']].mark_read(p['folder'], em.uid)
            data = (em.body_text or '').encode()

        elif t == 'email_body_html':
            em = p['email']
            self._ensure_body(p['account'], p['folder'], em)
            self.accounts[p['account']].mark_read(p['folder'], em.uid)
            data = (em.body_html or '').encode()

        elif t == 'email_attachment_file':
            em = p['email']
            acct = self.accounts[p['account']]
            attachments = acct.fetch_attachment_data(p['folder'], em.uid)
            for att in attachments:
                if att['name'] == p['filename']:
                    data = att.get('data', b'')
                    break
            if data is None:
                raise FuseOSError(errno.ENOENT)

        elif t == 'index':
            acct = self.accounts[p['account']]
            data = acct.generate_index(p['folder']).encode()

        elif t == 'more':
            acct = self.accounts[p['account']]
            loaded = acct.get_loaded_count(p['folder'])
            total = acct.get_total_count(p['folder'])
            data = f'{loaded} of {total}\n'.encode()

        elif t == 'compose_to':
            data = self._get_compose(p['account']).to.encode()
        elif t == 'compose_cc':
            data = self._get_compose(p['account']).cc.encode()
        elif t == 'compose_bcc':
            data = self._get_compose(p['account']).bcc.encode()
        elif t == 'compose_subject':
            data = self._get_compose(p['account']).subject.encode()
        elif t == 'compose_body':
            data = self._get_compose(p['account']).body_text.encode()
        elif t == 'compose_error':
            data = self.compose.get(p['account'] + '_error', '').encode()
        elif t == 'compose_attachment_file':
            cs = self._get_compose(p['account'])
            data = cs.attachments.get(p['filename'], b'')

        elif t == 'reply_to':
            data = self._get_reply(p['key'], p['email']).to.encode()
        elif t == 'reply_cc':
            data = self._get_reply(p['key'], p['email']).cc.encode()
        elif t == 'reply_body':
            data = self._get_reply(p['key'], p['email']).body_text.encode()
        elif t == 'reply_error':
            data = self.reply_state.get(str(p['key']) + '_error', '').encode()

        elif t == 'forward_to':
            data = self._get_forward(p['key']).to.encode()
        elif t == 'forward_body':
            data = self._get_forward(p['key']).body_text.encode()
        elif t == 'forward_error':
            data = self.forward_state.get(str(p['key']) + '_error', '').encode()

        elif t == 'search_query':
            data = self.search_queries.get(p['account'], '').encode()

        elif t == 'search_result_link':
            raise FuseOSError(errno.EINVAL)

        elif t in SEND_TYPES:
            data = b''

        if data is None:
            raise FuseOSError(errno.ENOENT)

        return data[offset:offset + size]

    def readlink(self, path):
        p = self._parse_path(path)
        if p is None or p.get('type') != 'search_result_link':
            raise FuseOSError(errno.EINVAL)
        results = self.search_results.get(p['account'], [])
        for r in results:
            if r['name'] == p['name']:
                return r['target']
        raise FuseOSError(errno.ENOENT)

    def open(self, path, flags):
        fd = self._next_fd()
        writing = (flags & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR)
        if writing:
            p = self._parse_path(path)
            t = p.get('type') if p else None
            if t in SEND_TYPES:
                self._send_fds[fd] = path
            elif t == 'search_query':
                self._search_fds[fd] = p['account']
        return fd

    def write(self, path, data, offset, fh):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)

        t = p.get('type')
        text = data.decode('utf-8', errors='replace')

        if t == 'compose_to':
            cs = self._get_compose(p['account'])
            cs.to = self._apply_write(cs.to, text, offset)
        elif t == 'compose_cc':
            cs = self._get_compose(p['account'])
            cs.cc = self._apply_write(cs.cc, text, offset)
        elif t == 'compose_bcc':
            cs = self._get_compose(p['account'])
            cs.bcc = self._apply_write(cs.bcc, text, offset)
        elif t == 'compose_subject':
            cs = self._get_compose(p['account'])
            cs.subject = self._apply_write(cs.subject, text, offset)
        elif t == 'compose_body':
            cs = self._get_compose(p['account'])
            cs.body_text = self._apply_write(cs.body_text, text, offset)
        elif t == 'compose_attachment_file':
            cs = self._get_compose(p['account'])
            existing = cs.attachments.get(p['filename'], b'')
            cs.attachments[p['filename']] = existing[:offset] + data + existing[offset + len(data):]

        elif t == 'reply_to':
            rs = self._get_reply(p['key'], p['email'])
            rs.to = self._apply_write(rs.to, text, offset)
        elif t == 'reply_cc':
            rs = self._get_reply(p['key'], p['email'])
            rs.cc = self._apply_write(rs.cc, text, offset)
        elif t == 'reply_body':
            rs = self._get_reply(p['key'], p['email'])
            rs.body_text = self._apply_write(rs.body_text, text, offset)

        elif t == 'forward_to':
            fs = self._get_forward(p['key'])
            fs.to = self._apply_write(fs.to, text, offset)
        elif t == 'forward_body':
            fs = self._get_forward(p['key'])
            fs.body_text = self._apply_write(fs.body_text, text, offset)

        elif t == 'search_query':
            current = self.search_queries.get(p['account'], '')
            self.search_queries[p['account']] = self._apply_write(current, text, offset)

        elif t == 'more':
            acct = self.accounts[p['account']]
            try:
                acct.fetch_more(p['folder'])
            except Exception:
                log.exception('fetch_more failed for %s/%s', p['account'], p['folder'])
        elif t in SEND_TYPES:
            pass
        else:
            raise FuseOSError(errno.EACCES)

        return len(data)

    def _apply_write(self, current, new_text, offset):
        current = current or ''
        return current[:offset] + new_text + current[offset + len(new_text):]

    def truncate(self, path, length, fh=None):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)

        t = p.get('type')

        if t == 'compose_to':
            cs = self._get_compose(p['account']); cs.to = cs.to[:length]
        elif t == 'compose_cc':
            cs = self._get_compose(p['account']); cs.cc = cs.cc[:length]
        elif t == 'compose_bcc':
            cs = self._get_compose(p['account']); cs.bcc = cs.bcc[:length]
        elif t == 'compose_subject':
            cs = self._get_compose(p['account']); cs.subject = cs.subject[:length]
        elif t == 'compose_body':
            cs = self._get_compose(p['account']); cs.body_text = cs.body_text[:length]
        elif t == 'reply_to':
            rs = self._get_reply(p['key'], p['email']); rs.to = rs.to[:length]
        elif t == 'reply_cc':
            rs = self._get_reply(p['key'], p['email']); rs.cc = rs.cc[:length]
        elif t == 'reply_body':
            rs = self._get_reply(p['key'], p['email']); rs.body_text = rs.body_text[:length]
        elif t == 'forward_to':
            fs = self._get_forward(p['key']); fs.to = fs.to[:length]
        elif t == 'forward_body':
            fs = self._get_forward(p['key']); fs.body_text = fs.body_text[:length]
        elif t == 'search_query':
            q = self.search_queries.get(p['account'], ''); self.search_queries[p['account']] = q[:length]
        elif t == 'more':
            pass
        elif t in SEND_TYPES:
            pass
        else:
            raise FuseOSError(errno.EACCES)

        return 0

    def create(self, path, mode, fi=None):
        p = self._parse_path(path)
        fd = self._next_fd()

        if p is not None:
            t = p.get('type')
            if t in SEND_TYPES:
                self._send_fds[fd] = path
                return fd
            if t == 'compose_attachment_file':
                cs = self._get_compose(p['account'])
                cs.attachments[p['filename']] = b''
                return fd
            return fd

        raise FuseOSError(errno.EACCES)

    def _do_compose_send(self, account):
        acct = self.accounts[account]
        cs = self._get_compose(account)
        try:
            to = [a.strip() for a in cs.to.strip().splitlines() if a.strip()]
            cc = [a.strip() for a in cs.cc.strip().splitlines() if a.strip()] if cs.cc.strip() else None
            bcc = [a.strip() for a in cs.bcc.strip().splitlines() if a.strip()] if cs.bcc.strip() else None
            if not to:
                raise ValueError('No recipients specified')
            if not cs.subject.strip():
                raise ValueError('No subject specified')

            attachments = []
            for name, data in cs.attachments.items():
                attachments.append({'name': name, 'data': data})

            acct.send_email(
                to_addrs=to, subject=cs.subject.strip(),
                body_text=cs.body_text, cc=cc, bcc=bcc,
                attachments=attachments if attachments else None,
            )
            log.info('compose send succeeded on %s', account)
            self.compose[account] = ComposeState()
            self.compose.pop(account + '_error', None)
        except Exception as e:
            log.exception('compose send failed on %s', account)
            self.compose[account + '_error'] = str(e) + '\n'

    def _do_reply_send(self, p):
        acct = self.accounts[p['account']]
        em = p['email']
        rs = self._get_reply(p['key'], em)
        try:
            to = [a.strip() for a in rs.to.splitlines() if a.strip()]
            if not to:
                raise ValueError('No recipients specified')
            cc = [a.strip() for a in rs.cc.splitlines() if a.strip()] or None
            subject = em.subject
            if not subject.lower().startswith('re:'):
                subject = f'Re: {subject}'

            self._ensure_body(p['account'], p['folder'], em)
            from datetime import datetime
            dt = datetime.fromtimestamp(em.timestamp).strftime('%Y-%m-%d %H:%M')
            sender = f'{em.from_name} <{em.from_addr}>' if em.from_name else em.from_addr
            quoted = ''
            if em.body_text:
                quoted_lines = '\n'.join(f'> {line}' for line in em.body_text.splitlines())
                quoted = f'\n\nOn {dt}, {sender} wrote:\n{quoted_lines}'

            body = rs.body_text + quoted

            acct.send_email(
                to_addrs=to, subject=subject, body_text=body,
                cc=cc, in_reply_to=em.message_id,
                references=em.message_id,
            )
            log.info('reply send succeeded on %s uid %s', p['account'], em.uid)
            self.reply_state.pop(p['key'], None)
            self.reply_state.pop(str(p['key']) + '_error', None)
        except Exception as e:
            log.exception('reply send failed on %s uid %s', p['account'], em.uid)
            self.reply_state[str(p['key']) + '_error'] = str(e) + '\n'

    def _do_forward_send(self, p):
        acct = self.accounts[p['account']]
        em = p['email']
        fs = self._get_forward(p['key'])
        try:
            to = [a.strip() for a in fs.to.strip().splitlines() if a.strip()]
            if not to:
                raise ValueError('No recipients specified')
            subject = em.subject
            if not subject.lower().startswith('fwd:'):
                subject = f'Fwd: {subject}'

            self._ensure_body(p['account'], p['folder'], em)
            from datetime import datetime
            dt = datetime.fromtimestamp(em.timestamp).strftime('%Y-%m-%d %H:%M')
            sender = f'{em.from_name} <{em.from_addr}>' if em.from_name else em.from_addr
            fwd_header = f'\n\n---------- Forwarded message ----------\nFrom: {sender}\nDate: {dt}\nSubject: {em.subject}\nTo: {em.to}\n\n'
            body = fs.body_text + fwd_header + (em.body_text or '')

            attachments = None
            att_data = acct.fetch_attachment_data(p['folder'], em.uid)
            if att_data:
                attachments = [{'name': a['name'], 'data': a.get('data', b'')} for a in att_data]

            acct.send_email(
                to_addrs=to, subject=subject, body_text=body,
                attachments=attachments,
            )
            log.info('forward send succeeded on %s uid %s', p['account'], em.uid)
            self.forward_state.pop(p['key'], None)
            self.forward_state.pop(str(p['key']) + '_error', None)
        except Exception as e:
            log.exception('forward send failed on %s uid %s', p['account'], em.uid)
            self.forward_state[str(p['key']) + '_error'] = str(e) + '\n'

    def unlink(self, path):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)
        t = p.get('type')
        if t == 'compose_attachment_file':
            cs = self._get_compose(p['account'])
            cs.attachments.pop(p['filename'], None)
            return 0
        raise FuseOSError(errno.EACCES)

    def rmdir(self, path):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)
        t = p.get('type')
        if t == 'email':
            acct = self.accounts[p['account']]
            try:
                acct.delete_email(p['folder'], p['email'].uid)
                return 0
            except Exception as e:
                raise FuseOSError(errno.EIO)
        raise FuseOSError(errno.EACCES)

    def rename(self, old, new):
        old_p = self._parse_path(old)
        new_p = self._parse_path(new)

        if old_p is None:
            raise FuseOSError(errno.ENOENT)
        if old_p.get('type') != 'email':
            raise FuseOSError(errno.EACCES)

        new_parts = [x for x in new.split('/') if x]
        if len(new_parts) < 2:
            raise FuseOSError(errno.EINVAL)

        new_account = new_parts[0]
        if new_account != old_p['account']:
            raise FuseOSError(errno.EXDEV)

        acct = self.accounts[new_account]
        new_folder, remaining = self._resolve_folder(acct, new_parts[1:])
        if new_folder is None:
            raise FuseOSError(errno.ENOENT)

        if new_folder == old_p['folder']:
            return 0

        try:
            acct.move_email(old_p['folder'], old_p['email'].uid, new_folder)
            return 0
        except Exception:
            raise FuseOSError(errno.EIO)

    def statfs(self, path):
        parts = [x for x in path.split('/') if x]
        if parts and parts[0] in self.accounts:
            acct = self.accounts[parts[0]]
            quota = acct.get_quota()
            if quota:
                block_size = 4096
                total_blocks = quota['total'] // block_size
                used_blocks = quota['used'] // block_size
                free_blocks = max(0, total_blocks - used_blocks)
                return {
                    'f_bsize': block_size, 'f_frsize': block_size,
                    'f_blocks': total_blocks, 'f_bfree': free_blocks,
                    'f_bavail': free_blocks,
                }
        return {'f_bsize': 4096, 'f_frsize': 4096, 'f_blocks': 0, 'f_bfree': 0, 'f_bavail': 0}

    def chmod(self, path, mode):
        return 0

    def chown(self, path, uid, gid):
        return 0

    def utimens(self, path, times=None):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)
        t = p.get('type')
        if t == 'more':
            acct = self.accounts[p['account']]
            try:
                acct.fetch_more(p['folder'])
            except Exception:
                log.exception('fetch_more (utimens) failed for %s/%s', p['account'], p['folder'])
            return 0
        if t in SEND_TYPES:
            # `touch send` reaches us here, not via release, so trigger the send.
            self._dispatch_send(p)
            return 0
        return 0

    def _dispatch_send(self, p):
        # `touch` may both open the file (release) and futimens it (utimens). A send blocks for the whole SMTP round-trip, so the trailing trigger can arrive seconds later; an in-flight guard plus a completion timestamp collapse them to one send.
        t = p.get('type')
        key = ('compose', p['account']) if t == 'compose_send' else (t, p.get('key'))
        with self.fd_lock:
            if key in self._sending:
                return
            if time.time() - self._last_send.get(key, 0) < 3.0:
                return
            self._sending.add(key)
        try:
            if t == 'compose_send':
                self._do_compose_send(p['account'])
            elif t == 'reply_send':
                self._do_reply_send(p)
            elif t == 'forward_send':
                self._do_forward_send(p)
        finally:
            with self.fd_lock:
                self._sending.discard(key)
                self._last_send[key] = time.time()

    def release(self, path, fh):
        if fh in self._send_fds:
            send_path = self._send_fds.pop(fh)
            p = self._parse_path(send_path)
            if p:
                self._dispatch_send(p)
            return 0

        if fh in self._search_fds:
            account = self._search_fds.pop(fh)
            query = self.search_queries.get(account, '').strip()
            if query:
                self._execute_search(account, query)
        return 0

    def _execute_search(self, account_name, query):
        acct = self.accounts[account_name]
        results = []
        for folder in acct.folder_list:
            try:
                uids = acct.search(folder, query)
                if not uids:
                    continue
                acct.load_uids(folder, uids)
                for uid in uids:
                    em = acct.get_email(folder, uid)
                    if em:
                        display = acct.get_display_dirname(em)
                        # The folder nests in the mount by its delimiter, so translate it to a '/'-separated path for the link target.
                        mount_folder = folder.replace(acct.folder_delimiter, '/')
                        target = f'../../{mount_folder}/{display}'
                        name = f'{mount_folder}_{display}'.replace('/', '_')
                        results.append({'name': name, 'target': target})
            except Exception:
                log.exception('search failed in folder %s for %s', folder, account_name)
                continue
        log.info('search %r on %s: %d results', query, account_name, len(results))
        self.search_results[account_name] = results

    def mkdir(self, path, mode):
        raise FuseOSError(errno.EACCES)

    def symlink(self, target, source):
        raise FuseOSError(errno.EACCES)

    def link(self, target, source):
        raise FuseOSError(errno.EACCES)

    def mknod(self, path, mode, dev):
        raise FuseOSError(errno.EACCES)

    def access(self, path, amode):
        p = self._parse_path(path)
        if p is None:
            raise FuseOSError(errno.ENOENT)
        return 0

    def flush(self, path, fh):
        return 0

    def fsync(self, path, datasync, fh):
        return 0

    def destroy(self, path):
        for acct in self.accounts.values():
            acct.disconnect()
