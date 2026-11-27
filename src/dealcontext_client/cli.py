#!/usr/bin/env python3
"""Command-line client for a DealContext CRM server. Packaged Python CLI.

URL and email come from CLI options, environment variables, or saved login defaults:
  DEALCONTEXT_URL             server address, for example https://crm.example.com
  DEALCONTEXT_AGENT_EMAIL     email of an account in the `users` collection
  DEALCONTEXT_AGENT_PASSWORD  optional password; Google sessions use login --google

Exit codes: 0 success; 1 HTTP or transport error; 2 usage or configuration error;
3 `check` found schema differences; 4 HTTP 409 (read the record again, then retry).
"""
import argparse
import base64
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
from importlib.resources import files
from observecontext_client.instrumentation import instrument_cli
import secrets
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

ENV = ['DEALCONTEXT_URL', 'DEALCONTEXT_AGENT_EMAIL', 'DEALCONTEXT_AGENT_PASSWORD']
SCHEMA_FILE = files('dealcontext_client').joinpath('schema.json')
STAMPS = ('created_by', 'updated_by')
ID_ALPHABET = 'abcdefghijklmnopqrstuvwxyz0123456789'
TIMEOUT = 30
USER_AGENT = 'DealContext/1.0'
# Bump with the server recommendation when installed skill behavior or guidance changes.
SKILL_REVISION = 7
SKILL_CHECK_TTL = 300
SKILL_VERSION_PATH = '/api/dealcontext/skill-version'
hidden = []  # The password and tokens. say() masks them in everything it prints.


class Fail(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def hide(value):
    if value:
        hidden.append(value)
    return value


def say(text, stream=sys.stderr):
    for value in hidden:
        text = text.replace(value, '***')
    print(text, file=stream)


def dump(data, pretty=False):
    if pretty:
        return json.dumps(data, indent=2, ensure_ascii=False)
    return json.dumps(data, separators=(',', ':'), ensure_ascii=False)


def config(names=ENV[:2], args=None):
    explicit = {key: getattr(args, key, None) for key in ('url', 'email')}
    saved = read_default() if any(not explicit[key] and not os.environ.get(ENV[i]) for i, key in enumerate(('url', 'email'))) else {}
    values = {key: explicit[key] or os.environ.get(ENV[i]) or saved.get(key) for i, key in enumerate(('url', 'email'))}
    missing = [ENV[i] for i, key in enumerate(('url', 'email')) if not values[key]]
    if missing:
        raise Fail(2, 'Missing configuration: ' + ', '.join(missing) + '. Run login --url URL --email EMAIL --google (or --password).')
    url = values['url'].rstrip('/')
    if any(c.isspace() or ord(c) < 32 for c in url):
        raise Fail(2, '--url must not contain whitespace or control characters')
    try:
        parsed = urllib.parse.urlsplit(url)
        parsed.port
    except ValueError:
        raise Fail(2, '--url must have a valid host and port') from None
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise Fail(2, 'DEALCONTEXT_URL must be an HTTP(S) URL without credentials, query, or fragment')
    if parsed.scheme == 'http' and parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise Fail(2, 'Use HTTPS for a remote DealContext server')
    email = values['email'].strip()
    if not email or any(c.isspace() for c in email) or '@' not in email:
        raise Fail(2, '--email must be an account email address')
    return {'url': url, 'email': email, 'password': hide(os.environ.get(ENV[2]))}


# Session file: one per server URL and email, readable only by the current user. It lives in
# the XDG state folder, not the cache, so clearing ~/.cache does not sign the user out (ENG-55).

def session_name(cfg):
    return hashlib.sha256((cfg['url'] + '\n' + cfg['email']).encode()).hexdigest()[:32] + '.json'


def session_dir():
    folder = os.environ.get('DEALCONTEXT_SESSION_DIR')
    if not folder:
        state = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
        folder = str(Path(state) / 'dealcontext')
    return Path(folder)


def session_file(cfg):
    return session_dir() / session_name(cfg)


def default_file():
    return session_dir() / 'default.json'


def read_default():
    path = default_file()
    try:
        info = path.lstat()
        parent = path.parent.lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid() or not stat.S_ISDIR(parent.st_mode)
                or stat.S_IMODE(parent.st_mode) != 0o700 or parent.st_uid != os.getuid()):
            raise ValueError('unsafe permissions')
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor) as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid() or stat.S_IMODE(opened.st_mode) != 0o600:
                raise ValueError('unsafe permissions')
            value = json.loads(handle.read(65537))
        if not isinstance(value, dict) or set(value) != {'url', 'email'} or not all(isinstance(v, str) and v for v in value.values()):
            raise ValueError('invalid settings')
        return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError):
        raise Fail(2, 'Cannot read private default.json; fix or remove the file, or supply --url and --email.') from None


def save_default(cfg):
    path = default_file()
    temporary = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError('unsafe state directory')
        if path.is_symlink():
            raise OSError('unsafe default file')
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.default-', delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            json.dump({key: cfg[key] for key in ('url', 'email')}, handle)
        os.replace(temporary, path)
    except OSError:
        raise Fail(1, 'Login succeeded, but default settings could not be saved securely.') from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def forget_default(cfg):
    if read_default() == {key: cfg[key] for key in ('url', 'email')}:
        default_file().unlink(missing_ok=True)


def read_session(cfg, path):
    try:
        session = json.loads(path.read_text())
        if not isinstance(session, dict) or session.get('url') != cfg['url'] or session.get('email') != cfg['email']:
            return None
        return session if isinstance(session.get('token'), str) and hide(session['token']) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_session(cfg):
    return read_session(cfg, session_file(cfg))


def save_session(cfg, session):
    path = session_file(cfg)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError('unsafe session directory')
        if path.is_symlink():
            raise OSError('unsafe session file')
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.session-', delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            json.dump(session, handle)
        os.replace(temporary, path)
        return True
    except OSError as error:
        say(f'note: session not saved ({error.strerror}); sign-in will be required again')
        return False


# HTTP

class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A followed redirect would turn a POST into a GET and could send the token to another host."""
    def redirect_request(self, *args):
        return None


opener = urllib.request.build_opener(NoRedirect)


def send(cfg, method, path, body=None, token=None, timeout=TIMEOUT):
    """Send one request. Returns (status, parsed JSON body, or the text when it is not JSON)."""
    headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}
    if token:
        headers['Authorization'] = token
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(cfg['url'] + path, data=data, headers=headers, method=method)
    try:
        with opener.open(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
        if 300 <= status < 400:
            raise Fail(1, f'HTTP {status}: the server redirects to {error.headers.get("Location")}. Set DEALCONTEXT_URL to the final address.')
    except (OSError, ValueError, http.client.HTTPException) as error:
        reason = getattr(error, 'reason', error)
        raise Fail(1, f'cannot reach {cfg["url"]}: {reason}')
    text = raw.decode('utf-8', 'replace')
    try:
        return status, json.loads(text) if text else None
    except ValueError:
        return status, text[:2000]


def login(cfg):
    if not cfg.get('password'):
        raise Fail(2, 'Set DEALCONTEXT_AGENT_PASSWORD for password login, or run dealcontext login --google for browser sign-in.')
    status, data = send(cfg, 'POST', '/api/collections/users/auth-with-password', {'identity': cfg['email'], 'password': cfg['password']})
    if status != 200 or not isinstance(data, dict) or 'token' not in data:
        raise Fail(1, f'login as {cfg["email"]} failed: HTTP {status}\n{dump(data)}\nCheck the three DEALCONTEXT_ variables with the user. User credentials only.')
    return auth_session(cfg, data, 'password')


def auth_session(cfg, data, method):
    """Accept only the expected users identity; never retain provider metadata."""
    token = data.get('token') if isinstance(data, dict) else None
    if isinstance(token, str):
        hide(token)
    record = data.get('record') if isinstance(data, dict) else None
    if (not isinstance(token, str) or not token or not isinstance(record, dict) or record.get('collectionName') != 'users'
            or not record.get('id') or not isinstance(record.get('email'), str)
            or record['email'].casefold() != cfg['email'].casefold()):
        raise Fail(1, 'Authentication returned an unexpected identity; no session saved. Check DEALCONTEXT_AGENT_EMAIL.')
    session = {'url': cfg['url'], 'email': cfg['email'], 'token': token, 'method': method, 'refreshed_at': time.time()}
    save_session(cfg, session)
    return session


def identity_login(cfg, *, interactive=False, no_browser=False, timeout=180):
    """Exchange a central assertion; never downgrade to direct authentication."""
    from pocketcontext_identity import IdentityError, assertion, login as central_login
    try:
        if interactive:
            central_login(cfg['email'], no_browser=no_browser, timeout=timeout)
        signed = assertion(cfg['email'], cfg['url'])
    except IdentityError:
        raise Fail(1, 'Identity sign-in or renewal failed; check account access and run dealcontext login. No fallback was attempted.') from None
    hide(signed)
    status, data = oauth_send(cfg, 'POST', '/api/context/auth-with-assertion', {'assertion': signed})
    if status != 200:
        raise Fail(1, f'Identity assertion exchange failed (HTTP {status}); check application access. No fallback was attempted.')
    return auth_session(cfg, data, 'identity')


def oauth_send(cfg, method, path, body=None, token=None):
    try:
        return send(cfg, method, path, body, token)
    except Fail:
        # Redirect locations and transport errors may contain authorization credentials.
        raise Fail(1, 'OAuth authentication request failed; check the server URL and connection, then retry.') from None


def oauth_refresh_needed(session):
    """Unverified JWT claims only schedule renewal; the server always authenticates the token."""
    try:
        payload = session['token'].split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        now = time.time()
        refreshed_at = session['refreshed_at']
        return (not 0 <= now - refreshed_at < 300 or claims['exp'] <= now + 60)
    except (ValueError, TypeError, KeyError, IndexError):
        return True


def identity_renewal_needed(session):
    """Renew an assertion-bound token only near its unverified expiry; the server still authenticates it."""
    try:
        payload = session['token'].split('.')[1]
        expires = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))['exp']
        if isinstance(expires, bool) or not isinstance(expires, (int, float)):
            return True
        return expires <= time.time() + 120
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return True


def google_login(cfg, port=8765, timeout=180, open_browser=True):
    if not 1 <= port <= 65535 or not 1 <= timeout <= 600:
        raise Fail(2, 'OAuth port must be 1–65535 and timeout must be 1–600 seconds')
    status, data = oauth_send(cfg, 'GET', '/api/collections/users/auth-methods')
    oauth = data.get('oauth2', {}) if isinstance(data, dict) else {}
    providers = oauth.get('providers', [])
    provider = next((p for p in providers if isinstance(p, dict) and p.get('name') == 'google'), None)
    if status != 200 or not oauth.get('enabled') or not provider:
        raise Fail(1, 'Google OAuth is not enabled on this DealContext server.')
    auth_url = urllib.parse.urlsplit(provider.get('authURL', ''))
    if auth_url.scheme != 'https' or auth_url.hostname != 'accounts.google.com' or auth_url.username or auth_url.password or auth_url.fragment:
        raise Fail(1, 'Server returned an unexpected Google authorization URL.')
    state = secrets.token_urlsafe(32)
    verifier = hide(secrets.token_urlsafe(48))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    redirect = f'http://127.0.0.1:{port}/callback'
    metadata = urllib.parse.parse_qs(auth_url.query)
    client_ids = metadata.get('client_id', [])
    if len(client_ids) != 1 or not client_ids[0]:
        raise Fail(1, 'Server returned an invalid Google client ID.')
    params = {'client_id': client_ids[0]}
    params.update(state=state, code_challenge=challenge, code_challenge_method='S256', redirect_uri=redirect,
                  login_hint=cfg['email'], response_type='code', scope='openid email profile', access_type='online')
    url = urllib.parse.urlunsplit(auth_url._replace(query=urllib.parse.urlencode(params)))
    outcome = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Callback URLs contain credentials.

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            code = values.get('code', [])
            valid_state = values.get('state', [])
            valid = (self.headers.get('Host') == f'127.0.0.1:{port}' and parsed.path == '/callback' and len(valid_state) == 1
                     and secrets.compare_digest(valid_state[0], state))
            if not valid:
                status, message = 400, 'Invalid sign-in callback. Return to your terminal.'
            elif 'error' in values:
                outcome['error'] = 'Google sign-in was denied or cancelled; run dealcontext login --google to retry.'
                status, message = 400, 'Sign-in was cancelled. Return to your terminal.'
            elif len(code) != 1 or not code[0]:
                outcome['error'] = 'Google returned an invalid sign-in callback.'
                status, message = 400, 'Invalid sign-in callback. Return to your terminal.'
            else:
                outcome['code'] = hide(code[0])
                status, message = 200, 'Authorization received. Return to your terminal to check sign-in.'
            self.send_response(status)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(message.encode())

    class Listener(http.server.HTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(1)
            return connection, address

        def handle_error(self, request, client_address):
            pass  # Never print request data or exception tracebacks.

    try:
        server = Listener(('127.0.0.1', port), Callback)
    except OSError:
        raise Fail(1, f'Cannot listen on 127.0.0.1:{port}; check for another login process or choose --port.')
    with server:
        server.timeout = 0.25
        say(f'For SSH, forward this port: ssh -L {port}:127.0.0.1:{port} user@ssh-host')
        say('Open this URL in your browser (keep it private):\n' + url)
        if not open_browser:
            reason = '--no-browser'
        elif os.environ.get('SSH_CONNECTION') or os.environ.get('SSH_TTY'):
            reason = 'SSH session'
        elif sys.platform not in ('darwin', 'win32') and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
            reason = 'no graphical display'  # Avoid console browsers taking over the terminal.
        else:
            try:
                reason = None if webbrowser.open(url) else 'no browser available'
            except Exception:
                reason = 'no browser available'
        say('Opened the URL in your default browser.' if reason is None
            else f'Browser not opened ({reason}); open the URL above in your browser.')
        say(f'Waiting up to {timeout} seconds for sign-in to complete.')
        deadline = time.monotonic() + timeout
        while not outcome and time.monotonic() < deadline:
            server.handle_request()
    if not outcome:
        raise Fail(1, 'Google sign-in timed out; run dealcontext login --google to retry.')
    if 'error' in outcome:
        raise Fail(1, outcome['error'])
    status, data = oauth_send(cfg, 'POST', '/api/collections/users/auth-with-oauth2', {
        'provider': 'google', 'code': outcome['code'], 'codeVerifier': verifier, 'redirectURL': redirect,
    })
    if status != 200:
        raise Fail(1, f'Google sign-in failed: HTTP {status}. Check Workspace eligibility, account access, and the redirect URI with your operator.')
    return auth_session(cfg, data, 'google')


def token_rejected(cfg, token):
    return send(cfg, 'POST', '/api/context/query', {'sql': 'SELECT 1'}, token)[0] == 401


def call(cfg, method, path, body=None, *, timeout=None):
    """Authenticated request. Returns (status, data).

    Only the SQL endpoints answer an expired or revoked token with 401. The records API treats it as no
    token and answers 400, 403, or 404. So after such an error with a cached token, check the token,
    and if the server rejects it, log in once and send the request once more. The first attempt wrote nothing.
    """
    session = load_session(cfg)
    cached = session is not None
    if not cached:
        session = login(cfg) if cfg.get('password') else identity_login(cfg)
    if session.get('method') == 'identity' and identity_renewal_needed(session):
        # App tokens cannot be refreshed past their assertion bound, so reuse them until two minutes remain.
        session = identity_login(cfg)
    if session.get('method') == 'google' and (oauth_refresh_needed(session) or path == '/api/collections/users/auth-refresh'):
        # Renew at most every five minutes, or near expiry, to respect auth rate limits.
        status, data = oauth_send(cfg, 'POST', '/api/collections/users/auth-refresh', token=session['token'])
        if status != 200:
            raise Fail(1, f'Google session could not be refreshed (HTTP {status}); run dealcontext login --google again.')
        session = auth_session(cfg, data, 'google')
        if path == '/api/collections/users/auth-refresh':
            return status, data
    options = {'timeout': timeout} if timeout is not None else {}
    status, data = send(cfg, method, path, body, session['token'], **options)
    if cached and 400 <= status < 500 and status not in (409, 429) and (status == 401 or token_rejected(cfg, session['token'])):
        if session.get('method') == 'identity':
            raise Fail(1, 'Identity session was rejected; check application access and run dealcontext login. No fallback was attempted.')
        if session.get('method') == 'google':
            raise Fail(1, 'Google session was rejected; run dealcontext login --google again.')
        session = login(cfg)
        status, data = send(cfg, method, path, body, session['token'], **options)
    return status, data


def batch_failures(data):
    """The failed requests of a rejected batch as (index, status, message). The server reports them under data.requests."""
    try:
        failures = []
        for index, entry in data['data']['requests'].items():
            response = entry['response']
            fields = [f'{name}: {detail.get("message")}' for name, detail in (response.get('data') or {}).items() if isinstance(detail, dict)]
            failures.append((index, response.get('status'), ' '.join([response.get('message') or ''] + fields)))
        return failures
    except (AttributeError, KeyError, TypeError):
        return []


def must(cfg, method, path, body=None):
    """Like call(), but an HTTP error ends the command with the server's status and body on stderr."""
    status, data = call(cfg, method, path, body)
    if status < 400:
        return data
    lines = [f'HTTP {status} from {method} {path}', dump(data, pretty=True)]
    conflict = status == 409
    if path == '/api/batch':
        lines.append('Nothing in this batch was saved.')
        for index, inner_status, message in batch_failures(data):
            lines.append(f'Failed request index {index}: HTTP {inner_status}: {message}')
            conflict = conflict or inner_status == 409
    if conflict:
        lines.append('HTTP 409: another request changed the record first. Read it again, confirm the change still applies, then retry.')
    raise Fail(4 if conflict else 1, '\n'.join(lines))


# Commands

def skill_cache_file(cfg):
    """Version metadata is a genuine cache and stays in the XDG cache folder."""
    base = os.environ.get('XDG_CACHE_HOME') or str(Path.home() / '.cache')
    return (Path(base) / 'dealcontext' / session_name(cfg)).with_suffix('.skill-version.json')


def valid_revision(value):
    return type(value) is int and 0 < value <= 2147483647


def skill_advisory(cfg, force=False):
    """Check a small authenticated recommendation; never gate commands on a revision."""
    path = skill_cache_file(cfg)
    cached = None
    if not force:
        try:
            candidate = json.loads(path.read_text())
            if (isinstance(candidate, dict)
                    and candidate.get('installedRevision') == SKILL_REVISION
                    and type(candidate.get('checkedAt')) in (int, float)
                    and 0 <= time.time() - candidate['checkedAt'] < SKILL_CHECK_TTL
                    and 'recommendedRevision' in candidate
                    and (candidate['recommendedRevision'] is None or valid_revision(candidate['recommendedRevision']))):
                cached = candidate
        except (OSError, ValueError, TypeError):
            pass
    if cached is None:
        # Authentication errors remain normal command errors. Never retry a bad
        # password merely because the advisory request failed.
        session = load_session(cfg) or login(cfg)
        for attempt in range(2):
            try:
                status, data = send(cfg, 'GET', SKILL_VERSION_PATH, token=session['token'], timeout=3)
            except Fail:
                status, data = 0, None
            if status == 401 and attempt == 0:
                if session.get('method') == 'google':
                    raise Fail(1, 'Google session was rejected; run dealcontext login --google again.')
                session = login(cfg)
                continue
            break
        if status == 404:
            recommended = None  # Older servers have no revision endpoint.
        elif status == 200 and isinstance(data, dict) and valid_revision(data.get('recommendedRevision')):
            recommended = data['recommendedRevision']
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            say('WARNING: could not verify the recommended DealContext skill revision. '
                'Continuing; run `dealcontext check` to retry.')
            return
        cached = {'installedRevision': SKILL_REVISION, 'recommendedRevision': recommended, 'checkedAt': time.time()}
        # A separate atomic cache keeps advisory data out of the token cache and
        # avoids partial JSON when commands run concurrently. Cache failures are optional.
        temporary = None
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.skill-version-', delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(cached, handle)
            os.replace(temporary, path)
        except OSError:
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
    recommended = cached['recommendedRevision']
    if recommended is not None and recommended > SKILL_REVISION:
        say(f'WARNING: DealContext recommends skill revision {recommended}; installed revision is {SKILL_REVISION}. '
            'Update with `npx skills update dealcontext -g` if installed with the skills CLI, '
            'or replace your installed skill with the latest skills/dealcontext directory from the DealContext repository. '
            'This is advisory; the command will continue.')


def read_json(text, kind, what):
    if text == '-':
        text = sys.stdin.read()
    try:
        value = json.loads(text)
    except ValueError as error:
        raise Fail(2, f'{what} is not valid JSON: {error}')
    if not isinstance(value, kind):
        raise Fail(2, f'{what} must be a JSON {"array" if kind is list else "object"}')
    return value


def record_body(text):
    body = read_json(text, dict, 'the record body')
    for field in STAMPS:
        if field in body:
            del body[field]
            say(f'note: removed {field} from the body; the server sets it from your login')
    if not body:
        raise Fail(2, 'the record body has no fields to send')
    return body


def records(collection, record=None):
    path = f'/api/collections/{urllib.parse.quote(collection, safe="")}/records'
    return path if record is None else f'{path}/{urllib.parse.quote(record, safe="")}'


def columns(tables):
    return {table['name']: {column['name']: column.get('type') for column in table['columns']} for table in tables}


def check(cfg):
    """Compare the live SQL schema with references/schema.json. Returns the exit code."""
    try:
        reference = columns(json.loads(SCHEMA_FILE.read_text())['tables'])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Fail(2, f'cannot read {SCHEMA_FILE}: {error}')
    live = columns(must(cfg, 'GET', '/api/context/schema')['tables'])
    differences = []
    for table in sorted(set(live) | set(reference)):
        if table not in reference:
            differences.append(f'table {table}: on the server, not in the reference files')
        elif table not in live:
            differences.append(f'table {table}: in the reference files, not on the server')
        else:
            for column in sorted(set(live[table]) | set(reference[table])):
                if column not in reference[table]:
                    differences.append(f'column {table}.{column}: on the server, not in the reference files')
                elif column not in live[table]:
                    differences.append(f'column {table}.{column}: in the reference files, not on the server')
                elif live[table][column] != reference[table][column]:
                    differences.append(f'column {table}.{column}: type {live[table][column]} on the server, {reference[table][column]} in the reference files')
    if not differences:
        say(f'OK: the live schema matches references/schema.json ({len(live)} tables)', sys.stdout)
        return 0
    for line in differences:
        say(line, sys.stdout)
    say('The server is authoritative: run `dealcontext schema` and follow the server\'s error messages where the reference files disagree. '
        'Ask the user to update this skill.', sys.stdout)
    return 3


def outreach_share_url(destination, token):
    parsed = urllib.parse.urlsplit(destination)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, '/r/' + token + '/', '', ''))


def write_outreach_manifest(path, rows):
    """Replace an explicitly selected local build manifest without exposing CRM data."""
    if not path.is_absolute() or path.is_symlink() or (path.exists() and not path.is_file()):
        raise Fail(2, 'output must be an absolute regular-file path, not a symlink')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.outreach-', delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            json.dump(rows, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        # Recheck before replace; replace itself never follows the final symlink.
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise Fail(2, 'output must be an absolute regular-file path, not a symlink')
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(args):
    if args.command == 'demo-contacts':
        from . import demo_contacts
        return demo_contacts.run(args)
    if args.command == 'newid':
        print(''.join(secrets.choice(ID_ALPHABET) for _ in range(15)))
        return 0
    if args.command == 'logout':
        cfg = config(args=args)
        path = session_file(cfg)
        path.unlink(missing_ok=True)
        if args.forget:
            forget_default(cfg)
        skill_cache_file(cfg).unlink(missing_ok=True)
        say(f'removed {path}', sys.stdout)
        return 0
    cfg = config(args=args)
    if args.command == 'login':
        session = (google_login(cfg, args.port, args.timeout, not args.no_browser)
                   if args.google else login(cfg) if args.password else identity_login(cfg, interactive=True, no_browser=args.no_browser, timeout=args.timeout))
        if load_session(cfg) != session:
            raise Fail(1, 'Login succeeded, but the session was not saved; defaults unchanged.')
        save_default(cfg)
        say(f'Signed in as {cfg["email"]} at {cfg["url"]}', sys.stdout)
        return 0
    # Reject malformed writes before authentication or any network request.
    body = None
    if args.command in ('create', 'update'):
        body = record_body(args.json)
    elif args.command == 'batch':
        requests = read_json(args.json, list, 'the batch')
        if not all(isinstance(entry, dict) for entry in requests):
            raise Fail(2, 'each batch entry must be an object with method, url, and body')
        body = {'requests': requests}
    if args.command in ('outreach-create', 'outreach-export'):
        destination = args.destination
        try:
            parsed = urllib.parse.urlsplit(destination)
        except ValueError:
            raise Fail(2, 'destination must be a valid HTTPS URL')
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or '?' in destination or '#' in destination
                or len(destination) > 2048 or any(c.isspace() for c in destination) or '\\' in destination):
            raise Fail(2, 'destination must be HTTPS without credentials, query, fragment or whitespace (maximum 2048 characters)')
    if args.command == 'outreach-export':
        output = Path(args.output)
        if not output.is_absolute() or output.is_symlink() or (output.exists() and not output.is_file()):
            raise Fail(2, 'output must be an absolute regular-file path, not a symlink')
        if not args.content_version or len(args.content_version) > 128:
            raise Fail(2, 'content-version must contain 1 to 128 characters')
    skill_advisory(cfg, force=args.command == 'check')
    if args.command == 'check':
        return check(cfg)
    if args.command == 'whoami':
        # auth-refresh returns the account behind the token. The new token it also returns is not used.
        refreshed = must(cfg, 'POST', '/api/collections/users/auth-refresh')
        hide(refreshed.get('token'))
        record = refreshed['record']
        data = {'id': record['id'], 'name': record.get('name', ''), 'email': cfg['email'], 'url': cfg['url']}
    elif args.command == 'schema':
        data = must(cfg, 'GET', '/api/context/schema')
    elif args.command == 'sql':
        query = sys.stdin.read() if args.query == '-' else args.query
        data = must(cfg, 'POST', '/api/context/query', {'sql': query})
        if isinstance(data, dict) and data.get('truncated'):
            say(f'WARNING: result truncated to {len(data.get("rows", []))} rows by the server\'s row or byte limit. Select fewer columns, narrow the query, or page with ORDER BY and LIMIT/OFFSET.')
    elif args.command == 'outreach-create':
        destination = args.destination
        data = must(cfg, 'POST', records('outreach_links'), {
            'person': args.person, 'owner': args.owner, 'token': secrets.token_hex(16),
            'destination': destination, 'campaign': args.campaign, 'content_version': args.content_version,
        })
        data['share_url'] = outreach_share_url(data['destination'], data['token'])
        data['publication_status'] = 'requires_website_build'
        data['publication_note'] = 'Export routes, rebuild and deploy the website, then verify the route before sharing.'
    elif args.command == 'outreach-list':
        person = args.person.replace("'", "''")
        rows, offset = [], 0
        while True:
            page = must(cfg, 'POST', '/api/context/query', {'sql':
                "SELECT id, person, owner, token, destination, campaign, content_version, created, updated "
                f"FROM outreach_links WHERE person = '{person}' ORDER BY created, id LIMIT 100 OFFSET {offset}"})
            batch = [dict(zip(page['columns'], row)) for row in page['rows']]
            for row in batch:
                row['share_url'] = outreach_share_url(row['destination'], row['token'])
            rows.extend(batch)
            if not batch and page.get('truncated'):
                raise Fail(1, 'outreach listing truncated without progress; narrow the query')
            if not batch or (len(batch) < 100 and not page.get('truncated')):
                break
            offset += len(batch)
        data = {'items': rows}
    elif args.command == 'outreach-export':
        destination = args.destination.replace("'", "''")
        version = args.content_version.replace("'", "''")
        rows, last_token = [], ''
        while True:
            page = must(cfg, 'POST', '/api/context/query', {'sql':
                "SELECT token, destination, content_version FROM outreach_links "
                f"WHERE destination = '{destination}' AND content_version = '{version}' "
                f"AND token > '{last_token}' ORDER BY token LIMIT 100"})
            batch = [dict(zip(page['columns'], row)) for row in page['rows']]
            if not batch and page.get('truncated'):
                raise Fail(1, 'outreach export truncated without progress')
            rows.extend(batch)
            if not batch or (len(batch) < 100 and not page.get('truncated')):
                break
            last_token = batch[-1]['token']
        write_outreach_manifest(output, rows)
        data = {'output': str(output), 'count': len(rows), 'published': False}
    elif args.command == 'get':
        data = must(cfg, 'GET', records(args.collection, args.id))
    elif args.command == 'create':
        data = must(cfg, 'POST', records(args.collection), body)
    elif args.command == 'update':
        data = must(cfg, 'PATCH', records(args.collection, args.id), body)
    elif args.command == 'batch':
        data = must(cfg, 'POST', '/api/batch', body)
    say(dump(data, args.pretty), sys.stdout)
    return 0


def parse(argv):
    pretty = argparse.ArgumentParser(add_help=False)
    pretty.add_argument('--pretty', action='store_true', default=argparse.SUPPRESS, help='indent the JSON output')
    parser = argparse.ArgumentParser(prog='dealcontext', parents=[pretty], description='DealContext CRM client. Reads with SQL, writes through the records API. No general delete command; demo synchronization can reconcile imported source rows.',
                                     epilog='Environment: ' + ', '.join(ENV) + '. JSON arguments may be "-" to read standard input. Exit codes: 0 ok, 1 HTTP or transport error, 2 usage or configuration, 3 check found differences, 4 HTTP 409.')
    commands = parser.add_subparsers(dest='command', required=True, metavar='command')
    from . import demo_contacts
    demo_contacts.add_parser(commands, pretty)
    def add(name, text, *arguments):
        command = commands.add_parser(name, parents=[pretty], help=text, description=text)
        for argument, argument_help in arguments:
            command.add_argument(argument, help=argument_help)
    oauth_login = commands.add_parser('login', help='sign in through hosted identity; --google uses the direct loopback fallback')
    mode = oauth_login.add_mutually_exclusive_group()
    mode.add_argument('--google', action='store_true')
    mode.add_argument('--password', action='store_true', help='use the account password environment variable')
    oauth_login.add_argument('--port', type=int, default=8765, help='loopback callback port; register the matching redirect URI')
    oauth_login.add_argument('--timeout', type=int, default=180, help='seconds to wait for the browser (1–600)')
    oauth_login.add_argument('--no-browser', action='store_true', help='print the sign-in URL without opening a browser (use over SSH)')
    add('whoami', 'print the agent id, name, and server URL; the id is the value for `owner`')
    add('check', 'compare the live schema with references/schema.json; exit 3 when they differ')
    add('schema', 'print the live SQL tables and columns')
    add('sql', 'run one read-only SELECT', ('query', 'SQL text, or - for standard input'))
    add('get', 'read one record', ('collection', 'collection name'), ('id', 'record id'))
    add('create', 'create one record', ('collection', 'collection name'), ('json', 'JSON object, or -'))
    add('update', 'change fields of one record', ('collection', 'collection name'), ('id', 'record id'), ('json', 'JSON object with the fields to change, or -'))
    add('batch', 'send up to 20 writes as one transaction', ('json', 'JSON array of {"method","url","body"}, or -'))
    outreach_create = commands.add_parser('outreach-create', parents=[pretty], help='create an attributed outreach link; does not send it')
    for field in ('person', 'owner', 'destination', 'campaign', 'content-version'):
        outreach_create.add_argument('--' + field, required=True)
    outreach_list = commands.add_parser('outreach-list', parents=[pretty], help='list all outreach links for an exact person record id')
    outreach_list.add_argument('--person', required=True)
    outreach_export = commands.add_parser('outreach-export', parents=[pretty], help='export a private website route manifest; rebuild and deploy before sharing')
    for field in ('destination', 'content-version', 'output'):
        outreach_export.add_argument('--' + field, required=True)
    add('newid', 'print a new 15-character record id for use inside a batch')
    add('logout', 'remove the cached token')
    for command in (parser, *commands.choices.values()):
        command.add_argument('--url', default=argparse.SUPPRESS, help='server URL; overrides environment and saved default')
        command.add_argument('--email', default=argparse.SUPPRESS, help='account email; overrides environment and saved default')
    commands.choices['logout'].add_argument('--forget', action='store_true', help='also forget matching default URL and email')
    args = parser.parse_args(argv)
    args.pretty = getattr(args, 'pretty', False)
    return args


def main():
    try:
        with instrument_cli(service='dealcontext.client', opener=opener):
            return run(parse(sys.argv[1:]))
    except Fail as error:
        say(f'dealcontext: {error}')
        return error.code
    except KeyboardInterrupt:
        return 130
    except Exception as error:  # No traceback: keep the output short and free of request data.
        say(f'dealcontext: unexpected {type(error).__name__}: {error}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
