"""Install the explicitly enabled maintenance desktop components as root."""

import argparse
import grp
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import tempfile

from platforms import DOMAINS
from lifecycle import provision
from profiles import MAX_VIEWERS, REGISTRY, inventory, platform_for, read_inventory

HERE = Path(__file__).resolve().parent
APP = Path('/opt/telegram-maintenance')
STATE = Path('/var/lib/telegram-maintenance')
ETC = Path('/etc/telegram-maintenance')
UNITS = Path('/etc/systemd/system')
PLATFORMS = tuple(DOMAINS)
INSTAGRAM_VIEWER_PROXY = 'instagram-viewer'
INSTAGRAM_VIEWER_UNIT = f'tsm-egress@{INSTAGRAM_VIEWER_PROXY}.service'


def run(*args):
    subprocess.run(args, check=True)


def publish(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(data.encode() if isinstance(data, str) else data)
            output.flush()
            os.fchmod(output.fileno(), 0o644)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def account(name, home='/nonexistent'):
    try:
        row = pwd.getpwnam(name)
    except KeyError:
        run('useradd', '--system', '--user-group', '--no-create-home', '--home-dir', home,
            '--shell', '/usr/sbin/nologin', name)
        row = pwd.getpwnam(name)
    if row.pw_uid == 0 or row.pw_gid != grp.getgrnam(name).gr_gid or row.pw_shell != '/usr/sbin/nologin':
        raise ValueError(f'Account {name} is already in use')
    return row


def config(platform, instagram_viewer_public_https=False):
    allowlist = ['https://' + h for h in DOMAINS[platform]]
    if platform == 'instagram' and instagram_viewer_public_https:
        allowlist = ['https://*']
    return {'URLBlocklist': ['*'], 'URLAllowlist': allowlist,
            'DeveloperToolsAvailability': 2, 'DownloadRestrictions': 3, 'AllowFileSelectionDialogs': False,
            'BrowserSignin': 0,
            'SyncDisabled': True, 'PasswordManagerEnabled': False, 'BrowserGuestModeEnabled': False,
            'IncognitoModeAvailability': 1, 'PrintingEnabled': False, 'ExtensionInstallBlocklist': ['*'],
            'AllowDeletingBrowserHistory': False, 'DefaultPopupsSetting': 2,
            'DefaultNotificationsSetting': 2, 'DefaultGeolocationSetting': 2,
            'AudioCaptureAllowed': False, 'VideoCaptureAllowed': False,
            'BrowserAddPersonEnabled': False, 'ExternalProtocolDialogShowAlwaysOpenCheckbox': False}


def path_field(value):
    path = Path(value)
    if not path.is_absolute() or not re.fullmatch(r'/[A-Za-z0-9_./-]+', str(path)) or '..' in path.parts:
        raise ValueError('Expected an absolute path without spaces or systemd specifiers')
    return path


def trusted_path(path):
    # Ubuntu release venvs can be root:root 0775. Only root may be a member
    # of gid 0 when accepting group-writable release paths.
    root_private = (not grp.getgrgid(0).gr_mem and
                    all(p.pw_uid == 0 for p in pwd.getpwall() if p.pw_gid == 0))
    for part in (path, *path.parents, path.resolve(strict=True), *path.resolve().parents):
        info = part.stat()
        if (info.st_uid != 0 or info.st_mode & 0o002 or
                (info.st_mode & 0o020 and (info.st_gid != 0 or not root_private))):
            raise ValueError('Expected a root-owned trusted runtime under protected ancestors')


def operation_settings(args):
    if not args.app_python and not args.worker_group and not args.deno:
        return None
    if not args.app_python or not args.worker_group or not re.fullmatch('[a-z_][a-z0-9_-]*', args.worker_group):
        raise ValueError('Profile-local operations require both --app-python and --worker-group')
    worker_gid = grp.getgrnam(args.worker_group).gr_gid
    if worker_gid == 0:
        raise ValueError('Use a dedicated, unprivileged worker group')
    # PrivatePIDs prevents other processes with the same uid from being visible.
    version = subprocess.check_output(['systemctl', '--version'], text=True).split()[1]
    if int(version) < 257:
        raise ValueError('Profile-local operations require systemd 257 or newer')
    executable = path_field(args.app_python)
    venv = executable.parent.parent
    if executable.parent.name != 'bin' or not re.fullmatch(r'/usr/bin/python3\.\d+', str(executable.resolve(strict=True))):
        raise ValueError('Use an installed venv with a host /usr/bin/python3.x interpreter')
    deno = path_field(args.deno) if args.deno else venv.parent / 'tools/deno'
    if deno.is_relative_to(STATE) or venv.is_relative_to(STATE):
        raise ValueError('Expected an application release outside private profile storage')
    for path in (venv / 'pyvenv.cfg', executable, deno, Path('/usr/bin/ffmpeg'), Path('/usr/bin/ffprobe')):
        trusted_path(path)
        if not path.is_file() or (path.name != 'pyvenv.cfg' and not os.access(path, os.X_OK)):
            raise ValueError(f'Missing required operation runtime {path}')
    return {'APP_PYTHON': str(executable), 'BASE_PYTHON': str(executable.resolve()),
            'VENV': str(venv), 'DENO': str(deno), 'WORKER_GROUP': args.worker_group,
            'WORKER_GID': str(worker_gid)}


def operation_root():
    jail = STATE / 'ops-root'
    jail.mkdir(mode=0o755, exist_ok=True)
    trusted_path(jail)
    for directory in ('usr/bin', 'usr/local/bin', 'usr/lib', 'etc/ssl/certs', 'dev', 'proc', 'sys',
                      'tmp', 'profile', 'egress', 'run', 'opt'):
        (jail / directory).mkdir(mode=0o755, parents=True, exist_ok=True)
    for name in ('lib', 'lib64'):
        link = jail / name
        if not link.is_symlink():
            link.symlink_to('usr/' + name)
        if os.readlink(link) != 'usr/' + name:
            raise ValueError('Unexpected library path in the operation sandbox')


def identity_key(directory, slot, gid):
    platform_for(slot)
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Expected a private, root-owned identity-key directory')
    path = directory / slot
    if not path.exists():
        # A complete key becomes visible in one link operation. Competing
        # installers retain the winner, even if the first exits unexpectedly.
        with tempfile.NamedTemporaryFile(dir=directory) as tmp:
            tmp.write(os.urandom(32))
            tmp.flush()
            os.fchown(tmp.fileno(), 0, gid)
            os.fchmod(tmp.fileno(), 0o440)
            os.fsync(tmp.fileno())
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != gid or
            stat.S_IMODE(info.st_mode) != 0o440 or info.st_size != 32):
        raise ValueError(f'Unexpected identity-key metadata for {slot}')


def render_unit(template, values):
    for name, value in values.items():
        template = template.replace('@' + name + '@', value)
    return template


def viewer_egress(platform, public_https):
    return INSTAGRAM_VIEWER_PROXY if platform == 'instagram' and public_https else platform


def preflight(args):
    from gateway import validate
    validate(vars(args))
    root = path_field(args.rootfs).resolve(strict=True)
    if root == Path('/') or any(p.stat().st_uid != 0 or p.stat().st_mode & 0o022 for p in (root, *root.parents)):
        raise ValueError('Expected a dedicated image under root-owned, non-writable ancestors')
    for name in ('usr/bin/chromium', 'usr/bin/Xtigervnc', 'usr/bin/python3', 'opt/novnc/core/rfb.js',
                 'etc/chromium/policies/managed/maintenance.json'):
        if not (root / name).exists():
            raise ValueError(f'Incomplete browser image: {name}')
    path = path_field(args.web_socket)
    if not stat.S_ISSOCK(path.stat().st_mode):
        raise ValueError('Expected a running web Unix socket')
    grp.getgrnam(args.proxy_group)
    grp.getgrnam(args.web_group)
    for group in (args.proxy_group, args.web_group):
        if not re.fullmatch('[a-z_][a-z0-9_-]*', group):
            raise ValueError('Unsupported service group')
    return root


def system_group(name):
    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        run('groupadd', '--system', name)
        return grp.getgrnam(name).gr_gid


def browser_apparmor(root):
    restriction = Path('/proc/sys/kernel/apparmor_restrict_unprivileged_userns')
    if not restriction.exists() or restriction.read_text().strip() != '1':
        return ''
    # Named profile selected by this service. The attachment matches only the
    # browser binary in this root-owned image, never a writable user path.
    policy = Path('/etc/apparmor.d/tsm-maintenance-browser')
    policy.write_text('abi <abi/4.0>,\ninclude <tunables/global>\n'
                      f'profile tsm-maintenance-browser {root}/usr/lib/chromium/chromium flags=(unconfined) {{\n'
                      '  userns,\n}\n')
    run('apparmor_parser', '-r', str(policy))
    return 'AppArmorProfile=tsm-maintenance-browser'


def nginx_location(base, origin):
    from gateway import validate, viewer_headers
    validate({'base': base, 'origin': origin})
    # nginx 1.28 inherits the virtual host's entire add_header set when the
    # location has none. Emit the viewer policy once, including on proxy errors.
    headers = '\n'.join(f'    proxy_hide_header {name};\n    add_header {name} "{value}" always;'
                        for name, value in viewer_headers(origin).items())
    return f'''# Include inside the existing TLS virtual host.
location ^~ {base}maintenance/desktop/ {{
    proxy_pass http://unix:/run/tsm-gateway/web.sock;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Authorization "";
    proxy_buffering off;
    proxy_read_timeout 1h;
    access_log off;
{headers}
}}
'''


def install(args):
    root = preflight(args)
    ops = operation_settings(args)
    registry = inventory(args.profiles_per_platform)
    slots = {row['id']: row['platform'] for row in registry['profiles']}
    previous = read_inventory(REGISTRY) if REGISTRY.exists() else {}
    if not previous.keys() <= slots.keys():
        raise ValueError('Refusing to remove previously provisioned accounts')
    proxy_unit = UNITS / INSTAGRAM_VIEWER_UNIT
    installed_public_https = proxy_unit.is_file()
    public_https = args.instagram_viewer_public_https
    if public_https is None:
        public_https = installed_public_https
    if args.expand_only and public_https != installed_public_https:
        raise ValueError('Changing Instagram viewer egress requires a full maintenance installation')
    cfg = {'origin': args.origin, 'base': args.base, 'web_socket': args.web_socket,
           'gateway_socket': '/run/tsm-gateway/web.sock', 'assets': str(root / 'opt/novnc'),
           'run_dir': '/run', 'profiles_file': str(REGISTRY), 'account_lifecycle': bool(ops)}
    sources = ('gateway.py', 'platforms.py', 'profiles.py', 'lifecycle.py', 'browser.py', 'egress.py', 'viewer.js', 'viewer.html')
    if args.expand_only:
        if (not previous or json.loads((ETC / 'gateway.json').read_text()) != cfg or
                any((APP / name).read_bytes() != (HERE / name).read_bytes() for name in sources)):
            raise ValueError('Expansion requires the matching installed multi-profile release and settings')
        if (UNITS / 'tsm-profile-op@.socket').exists() != bool(ops):
            raise ValueError('Use the installed profile-operation options when expanding')
        if json.loads((ETC / 'instagram.json').read_text()) != config('instagram', public_https):
            raise ValueError('Expansion requires the installed Instagram viewer policy to match')
    elif not ops and (UNITS / 'tsm-profile-op@.socket').exists():
        raise ValueError('An existing operation installation requires its explicit runtime settings')
    if args.check:
        return
    if os.geteuid() != 0:
        raise ValueError('Installation requires root')
    # An explicit stop keeps a live browser out of an image/config upgrade.
    units = [f'tsm-browser@{p}.service' for p in PLATFORMS]
    if not args.expand_only:
        if any(subprocess.run(['systemctl', 'is-active', '--quiet', u]).returncode == 0
               for u in ('tsm-gateway.service', *(f'tsm-browser@{s}.service' for s in slots),
                         *(f'tsm-browser@{s}.socket' for s in slots if s not in PLATFORMS),
                         *(f'{svc}@{s}.{ext}' for svc in ('tsm-profile-op', 'tsm-profile-lifecycle')
                           for s in slots for ext in ('service', 'socket') if ops))):
            raise ValueError('Close the viewers, then stop the maintenance gateway, browser sockets and services before updating')
        if installed_public_https:
            run('systemctl', 'stop', INSTAGRAM_VIEWER_UNIT)
            if not public_https:
                proxy_unit.unlink()
    for directory in (APP, STATE, ETC, STATE / 'control'):
        directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    if not args.expand_only:
        for file in sources:
            publish(APP / file, (HERE / file).read_bytes())
    slot_group = system_group('tsm-browser-slot')
    control = STATE / 'control'
    os.chown(control, 0, slot_group)
    control.chmod(0o750)
    locks = ['browser.lock', *(f'browser-{i}.lock' for i in range(2, MAX_VIEWERS + 1))]
    if ops:
        locks.append('operation.lock')
    for name in locks:
        lock = control / name
        lock.touch(mode=0o440, exist_ok=True)
        os.chown(lock, 0, slot_group)
        lock.chmod(0o440)
    account('tsm-gateway')
    account('tsm-egress')
    for platform in PLATFORMS:
        system_group('tsm-egress-' + platform)
        if not args.expand_only:
            publish(ETC / (platform + '.json'), json.dumps(config(platform, public_https)) + '\n')
    if public_https:
        system_group('tsm-egress-' + INSTAGRAM_VIEWER_PROXY)
    if args.expand_only:
        legacy_unit = (UNITS / 'tsm-browser@.service').read_text()
        apparmor = 'AppArmorProfile=tsm-maintenance-browser' if 'AppArmorProfile=tsm-maintenance-browser' in legacy_unit else ''
    else:
        apparmor = browser_apparmor(root)
        publish(ETC / 'gateway.json', json.dumps(cfg, indent=2) + '\n')
        publish(ETC / 'nginx-location.conf', nginx_location(args.base, args.origin))
    substitutions = {'ROOTFS': str(root), 'PROXY_GROUP': args.proxy_group, 'WEB_GROUP': args.web_group,
                     'APPARMOR': apparmor, 'PLATFORM': '%i', 'VIEWER_EGRESS': '%i',
                     'EGRESS_SCOPE': 'First-party', 'EGRESS_PLATFORM': '%i', 'EGRESS_ARGS': '',
                     'LIFECYCLE_BIND': ('Environment=TSM_MANAGED=1\nBindReadOnlyPaths=/var/lib/telegram-maintenance/lifecycle/%i:/slot-lifecycle' if ops else '')}
    templates = ['tsm-gateway.service', 'tsm-egress@.service', 'tsm-browser@.service',
                 'tsm-browser@.socket', 'tsm-browsers.slice']
    if ops:
        operation_root()
        substitutions.update(ops)
        templates.extend(('tsm-profile-op@.socket', 'tsm-profile-op@.service',
                          'tsm-profile-lifecycle@.socket', 'tsm-profile-lifecycle@.service'))
    files = {name: render_unit((HERE / name).read_text(), substitutions) for name in templates}
    if public_https:
        files[INSTAGRAM_VIEWER_UNIT] = render_unit((HERE / 'tsm-egress@.service').read_text(), substitutions | {
            'EGRESS_SCOPE': 'Public', 'EGRESS_PLATFORM': 'instagram', 'EGRESS_ARGS': ' --public-https'})
    for name, text in files.items():
        if args.expand_only:
            if (UNITS / name).read_text() != text:
                raise ValueError('Expansion requires matching installed unit settings')
        else:
            publish(UNITS / name, text)
    activated = []
    existing = {row['id']: row for row in json.loads(REGISTRY.read_text())['profiles']} if previous else {}
    for row in registry['profiles']:
        slot, platform = row['id'], row['platform']
        if args.expand_only and slot in previous:
            if ops:
                row.update({k: existing[slot][k] for k in ('account_allocatable','account_generation')})
            continue
        identity = account('tsm-' + slot)
        state = STATE / slot
        fresh = False
        try:
            state.mkdir(mode=0o700)
        except FileExistsError:
            info = state.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != identity.pw_uid or
                    info.st_gid != identity.pw_gid or stat.S_IMODE(info.st_mode) != 0o700):
                raise ValueError(f'Unexpected owner or permissions for {state}')
        else:
            os.chown(state, identity.pw_uid, identity.pw_gid)
            fresh = True
        # The base Instagram slot normally inherits the generic browser template.
        # Give it an instance unit too so switching modes updates every viewer.
        if slot != platform or platform == 'instagram':
            unit = render_unit((HERE / 'tsm-browser@.service').read_text(), substitutions | {
                'PLATFORM': platform, 'VIEWER_EGRESS': viewer_egress(platform, public_https)})
            publish(UNITS / f'tsm-browser@{slot}.service', unit)
        if slot != platform:
            if ops:
                unit = render_unit((HERE / 'tsm-profile-op@.service').read_text(), substitutions | {'PLATFORM': platform})
                publish(UNITS / f'tsm-profile-op@{slot}.service', unit)
            activated.append(f'tsm-browser@{slot}.socket')
        if ops:
            identity_key(ETC / 'identity-keys', slot, identity.pw_gid)
            row.update(provision(STATE / 'lifecycle' / slot, fresh, identity.pw_gid))
            activated.extend((f'tsm-profile-op@{slot}.socket', f'tsm-profile-lifecycle@{slot}.socket'))
    run('systemctl', 'daemon-reload')
    if activated:
        run('systemctl', 'enable', '--now', *activated)
    publish(REGISTRY, json.dumps(registry, indent=2) + '\n')
    if not args.expand_only:
        run('systemctl', 'enable', '--now', *units, 'tsm-gateway.service')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--base', default='/media-bot/')
    parser.add_argument('--rootfs', required=True)
    parser.add_argument('--web-socket', required=True)
    parser.add_argument('--proxy-group', default='www-data')
    parser.add_argument('--web-group', default='www-data')
    parser.add_argument('--profiles-per-platform', type=int, default=4)
    parser.add_argument('--expand-only', action='store_true', help='Add slots without restarting existing viewers')
    parser.add_argument('--instagram-viewer-public-https', action=argparse.BooleanOptionalAction,
                        help='Allow all public HTTPS domains in Instagram viewers (default: retain installed mode)')
    parser.add_argument('--app-python', help='Installed root-owned application venv interpreter for local profile operations')
    parser.add_argument('--worker-group', help='Dedicated worker group allowed to invoke private profile operations')
    parser.add_argument('--deno', help='Trusted Deno executable; defaults to the application release tools/deno')
    parser.add_argument('--check', action='store_true', help='Check host prerequisites without changing them')
    install(parser.parse_args())
