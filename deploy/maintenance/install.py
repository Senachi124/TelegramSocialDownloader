"""Install the explicitly enabled maintenance desktop components as root."""

import argparse
import grp
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess

from platforms import DOMAINS

HERE = Path(__file__).resolve().parent
APP = Path('/opt/telegram-maintenance')
STATE = Path('/var/lib/telegram-maintenance')
ETC = Path('/etc/telegram-maintenance')
UNITS = Path('/etc/systemd/system')
PLATFORMS = tuple(DOMAINS)


def run(*args):
    subprocess.run(args, check=True)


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


def config(platform):
    return {'URLBlocklist': ['*'], 'URLAllowlist': ['https://' + h for h in DOMAINS[platform]],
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
    if args.check:
        return
    if os.geteuid() != 0:
        raise ValueError('Installation requires root')
    # An explicit stop keeps a live browser out of an image/config upgrade.
    units = [f'tsm-browser@{p}.service' for p in PLATFORMS]
    if any(subprocess.run(['systemctl', 'is-active', '--quiet', u]).returncode == 0 for u in units):
        raise ValueError('Stop the maintenance browser units before installing an update')
    for directory in (APP, STATE, ETC, STATE / 'control'):
        directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    for file in ('gateway.py', 'platforms.py', 'browser.py', 'egress.py', 'viewer.js', 'viewer.html'):
        shutil.copyfile(HERE / file, APP / file)
        (APP / file).chmod(0o644)
    slot_group = system_group('tsm-browser-slot')
    control = STATE / 'control'
    os.chown(control, 0, slot_group)
    control.chmod(0o750)
    lock = control / 'browser.lock'
    lock.touch(mode=0o440, exist_ok=True)
    os.chown(lock, 0, slot_group)
    lock.chmod(0o440)
    account('tsm-gateway')
    account('tsm-egress')
    for platform in PLATFORMS:
        system_group('tsm-egress-' + platform)
        identity = account('tsm-' + platform)
        state = STATE / platform
        state.mkdir(mode=0o700, exist_ok=True)
        os.chown(state, identity.pw_uid, identity.pw_gid)
        state.chmod(0o700)
        (ETC / (platform + '.json')).write_text(json.dumps(config(platform)) + '\n')
    cfg = {'origin': args.origin, 'base': args.base, 'web_socket': args.web_socket,
           'gateway_socket': '/run/tsm-gateway/web.sock', 'assets': str(root / 'opt/novnc'), 'run_dir': '/run'}
    (ETC / 'gateway.json').write_text(json.dumps(cfg, indent=2) + '\n')
    apparmor = browser_apparmor(root)
    for name in ('tsm-gateway.service', 'tsm-egress@.service', 'tsm-browser@.service'):
        unit = (HERE / name).read_text().replace('@ROOTFS@', str(root)).replace('@PROXY_GROUP@', args.proxy_group).replace('@WEB_GROUP@', args.web_group).replace('@APPARMOR@', apparmor)
        (UNITS / name).write_text(unit)
    (ETC / 'nginx-location.conf').write_text(nginx_location(args.base, args.origin))
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', '--now', 'tsm-gateway.service', *units)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--base', default='/media-bot/')
    parser.add_argument('--rootfs', required=True)
    parser.add_argument('--web-socket', required=True)
    parser.add_argument('--proxy-group', default='www-data')
    parser.add_argument('--web-group', default='www-data')
    parser.add_argument('--check', action='store_true', help='Check host prerequisites without changing them')
    install(parser.parse_args())
