#!/usr/bin/env python3
"""Run the single authorized idle-comparison attempt; never retry a SMART test."""
import argparse
import datetime
import fcntl
import importlib.util
import json
import mmap
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import threading
import time

sys.dont_write_bytecode = True
DISK = Path('/dev/disk/by-id/ata-TOSHIBA_HDWD130_X0F13V1AS')
PARTITION = Path('/dev/disk/by-uuid/8da3f69e-6c2d-4028-8a0e-c344f0922fbb')
STATE = Path('/var/lib/disk-diagnostics/20261207-anton/controlled-repeat-1')
MODEL, SERIAL = 'TOSHIBA HDWD130', 'X0F13V1AS'
INTERVAL, MAX_SECONDS, READ_BYTES = 60, 8 * 3600 - 30, 4096
STOP = threading.Event()
FAULTS = re.compile(r'I/O error|USB disconnect|reset .*USB device|Buffer I/O|EXT4-fs error|timed out|uas_eh', re.I)
spec = importlib.util.spec_from_file_location('anton_guard', '/usr/local/libexec/anton-storage-preflight.py')
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()

def sync_dir():
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def save(name, value, *, exclusive=False):
    path = STATE / name
    target = path if exclusive else path.with_suffix('.tmp')
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_EXCL if exclusive else os.O_TRUNC)
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, 'w') as handle:
        json.dump(value, handle, indent=2)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    if not exclusive:
        os.replace(target, path)
    sync_dir()

def identity(expected=None):
    if guard.MAINTENANCE.exists():
        raise RuntimeError('storage maintenance marker is present')
    mounted = guard.inspect_storage()
    block = os.stat(DISK)
    part = os.stat(PARTITION)
    if not stat.S_ISBLK(block.st_mode) or not stat.S_ISBLK(part.st_mode):
        raise RuntimeError('expected UUID/by-id is not a live block device')
    if expected is not None and block.st_rdev != expected:
        raise RuntimeError('physical disk device identity changed')
    disk_sys = Path('/sys/dev/block') / f'{os.major(block.st_rdev)}:{os.minor(block.st_rdev)}'
    part_sys = Path('/sys/dev/block') / f'{os.major(part.st_rdev)}:{os.minor(part.st_rdev)}'
    if part_sys.resolve(strict=True).parent != disk_sys.resolve(strict=True):
        raise RuntimeError('UUID partition is not a child of the Toshiba by-id device')
    return {'disk_rdev': block.st_rdev, 'disk_sysfs': str(disk_sys.resolve()),
            'mount_device': mounted['device'], 'mount_source': mounted['source'],
            'uuid': guard.STORAGE_UUID}

def smart(*, full=False):
    identity()
    args = ['smartctl', '-j', '-i', '-A', '-c', '-l', 'selftest']
    if full:
        args += ['-l', 'devstat', '-l', 'sataphy']
    result = subprocess.run(args + ['-d', 'sat', str(DISK)], capture_output=True, text=True, timeout=25)
    data = json.loads(result.stdout)
    if result.returncode & 7:
        raise RuntimeError('SMART command/transport error bits are set')
    if data.get('model_name') != MODEL or data.get('serial_number') != SERIAL:
        raise RuntimeError('SMART model/serial identity mismatch')
    attrs = {row['id']: row.get('raw', {}).get('value') for row in data.get('ata_smart_attributes', {}).get('table', [])}
    if any(attrs.get(key) != 0 for key in (5, 196, 197, 198, 199)):
        raise RuntimeError('reallocated/pending/uncorrectable/CRC counter became nonzero')
    status = data.get('ata_smart_data', {}).get('self_test', {}).get('status', {})
    if not isinstance(status.get('value'), int) or not 0 <= status['value'] <= 255:
        raise RuntimeError('SMART test status is unavailable')
    return {'at': now(), 'exit_status': result.returncode, 'data': data}

def running(snapshot):
    return snapshot['data']['ata_smart_data']['self_test']['status']['value'] >> 4 == 15

def direct_read(expected):
    before = identity(expected)
    fd = os.open(DISK.resolve(strict=True), os.O_RDONLY | os.O_DIRECT | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISBLK(info.st_mode) or info.st_rdev != expected:
            raise RuntimeError('opened block device does not match the guarded Toshiba')
        # An anonymous mmap is page-aligned; offset zero and 4096 bytes meet
        # this disk's 512-byte logical / 4096-byte physical alignment.
        with mmap.mmap(-1, READ_BYTES) as buffer:
            count = os.readv(fd, [buffer])
        if count != READ_BYTES:
            raise RuntimeError('direct read was short')
    finally:
        os.close(fd)
    after = identity(expected)
    if before != after:
        raise RuntimeError('mount/device identity changed around direct read')
    return {'bytes': count, 'direct': True, 'offset': 0, 'at': now()}

def kernel_faults(since):
    result = subprocess.run(['journalctl', '-k', '--since', since, '--no-pager', '-o', 'cat'],
                            capture_output=True, text=True, check=True, timeout=10)
    return [line for line in result.stdout.splitlines() if FAULTS.search(line)]

def run_once():
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)
    with (STATE / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (STATE / 'requested.json').exists() or (STATE / 'baseline.json').exists():
            raise RuntimeError('this one-shot attempt already has state; no repeat is permitted')
        expected = identity()
        baseline = smart(full=True)
        if running(baseline):
            raise RuntimeError('a SMART self-test is already running; refusing another launch')
        baseline['mount_identity'] = expected
        save('baseline.json', baseline, exclusive=True)
        start_epoch = time.time()
        start_mono = time.monotonic()
        deadline = start_mono + MAX_SECONDS
        since = datetime.datetime.fromtimestamp(start_epoch, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        save('requested.json', {'at': now(), 'operation': 'single controlled non-captive long test',
                               'disk': str(DISK), 'interval_seconds': INTERVAL, 'read_bytes': READ_BYTES,
                               'max_seconds': MAX_SECONDS, 'deadline_utc': datetime.datetime.fromtimestamp(
                                   start_epoch + MAX_SECONDS, datetime.timezone.utc).isoformat()}, exclusive=True)
        status = {'state': 'requested', 'at': now(), 'reads': 0, 'bytes_read': 0}
        exit_code = 1
        try:
            command = subprocess.run(['smartctl', '-j', '-d', 'sat', '-t', 'long', str(DISK)],
                                     capture_output=True, text=True, timeout=25)
            save('start-command.json', {'at': now(), 'exit_status': command.returncode,
                                       'stdout': command.stdout, 'stderr': command.stderr}, exclusive=True)
            if command.returncode & 7:
                raise RuntimeError('single SMART launch command returned an error; no retry')
            current = smart()
            save('after-start.json', current, exclusive=True)
            if not running(current):
                raise RuntimeError('new SMART test did not enter running state; no retry')
            next_read = time.monotonic()
            while True:
                if STOP.is_set():
                    status.update(state='keepalive-stopped-by-operator', at=now())
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status.update(state='keepalive-deadline-reached', at=now())
                    break
                if STOP.wait(min(max(0, next_read - time.monotonic()), remaining)):
                    continue
                if time.monotonic() >= deadline:
                    continue
                if identity(expected['disk_rdev']) != expected:
                    raise RuntimeError('mount/device identity changed')
                current = smart()
                save('latest-smart.json', current)
                if not running(current):
                    test_status = current['data']['ata_smart_data']['self_test']['status']
                    status.update(state='self-test-ended', at=now(), test_status=test_status)
                    exit_code = 0 if test_status['value'] == 0 else 1
                    break
                faults = kernel_faults(since)
                if faults:
                    save('kernel-faults.json', {'at': now(), 'lines': faults})
                    raise RuntimeError('kernel storage/transport fault appeared')
                read_started = time.monotonic()
                result = subprocess.run([sys.executable, __file__, '--read-once', str(expected['disk_rdev'])],
                                        capture_output=True, text=True, timeout=20)
                if result.returncode:
                    save('read-error.json', {'at': now(), 'exit_status': result.returncode,
                                             'stderr': result.stderr[-4096:]})
                    raise RuntimeError('bounded direct read failed; no further reads')
                proof = json.loads(result.stdout)
                if proof.get('bytes') != READ_BYTES or proof.get('direct') is not True:
                    raise RuntimeError('direct-read proof is incomplete')
                status.update(state='running', at=now(), reads=status['reads'] + 1,
                              bytes_read=status['bytes_read'] + READ_BYTES,
                              test_status=current['data']['ata_smart_data']['self_test']['status'],
                              last_read=proof)
                save('status.json', status)
                next_read = read_started + INTERVAL
        except Exception as exc:
            status.update(state='stopped-on-error', at=now(), error=f'{type(exc).__name__}: {exc}')
        finally:
            # Stop only this observation job. Never abort/reset the disk test.
            save('status.json', status)
            try:
                if identity(expected['disk_rdev']) == expected:
                    save('final-smart.json', smart(full=True), exclusive=True)
            except Exception as exc:
                save('final-snapshot-error.json', {'at': now(), 'error': str(exc)})
            print(json.dumps(status), flush=True)
        return exit_code

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--start-once', action='store_true')
    group.add_argument('--preflight', action='store_true')
    group.add_argument('--read-once', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError('root is required for exact device identity and direct reads')
    if args.read_once is not None:
        print(json.dumps(direct_read(args.read_once)))
        return 0
    if args.preflight:
        snapshot = smart(full=True)
        print(json.dumps({'identity': identity(), 'test_running': running(snapshot),
                          'test_status': snapshot['data']['ata_smart_data']['self_test']['status'],
                          'attempt_already_recorded': (STATE / 'requested.json').exists(),
                          'read_bytes': READ_BYTES, 'interval_seconds': INTERVAL, 'max_seconds': MAX_SECONDS}))
        return 0
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda _signal, _frame: STOP.set())
    return run_once()

if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        print(json.dumps({'state': 'refused', 'error': f'{type(error).__name__}: {error}'}), file=sys.stderr)
        raise SystemExit(1)

