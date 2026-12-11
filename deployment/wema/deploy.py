"""CI release for the existing wema-main overlay; preserve its current voice stack."""
from __future__ import annotations
import argparse
import copy
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deployment.wema.overlay import patch_main, patch_waiting_main, patch_inactivity, patch_caller_context

NAME = 'wema-main'


def run(*args, **kwargs):
    return subprocess.check_output(list(args), text=True, **kwargs).strip()


class Docker(http.client.HTTPConnection):
    def __init__(self):
        super().__init__('localhost')
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect('/var/run/docker.sock')


def create(body):
    connection = Docker()
    connection.request('POST', '/v1.41/containers/create?name=' + NAME,
                       json.dumps(body).encode(), {'Content-Type': 'application/json'})
    response = connection.getresponse()
    payload = json.loads(response.read())
    if response.status != 201:
        raise RuntimeError('Docker container creation failed')
    return payload['Id']


IDLE_CHECK = '''import asyncio,os
from livekit import api
async def main():
 client=api.LiveKitAPI(os.environ['LIVEKIT_URL'],os.environ['LIVEKIT_API_KEY'],os.environ['LIVEKIT_API_SECRET'])
 try:
  rooms=await client.room.list_rooms(api.ListRoomsRequest())
  for room in rooms.rooms:
   dispatches=await client.agent_dispatch.list_dispatch(room.name)
   if any(d.agent_name==os.environ['AGENT_NAME'] for d in dispatches):
    participants=await client.room.list_participants(api.ListParticipantsRequest(room=room.name))
    if participants.participants: raise SystemExit(3)
 finally: await client.aclose()
asyncio.run(main())
'''


def main():
    args = argparse.ArgumentParser()
    args.add_argument('--release', type=Path, required=True)
    args.add_argument('--revision', required=True)
    args.add_argument('--verify-only', action='store_true')
    args.add_argument('--airtime-demo', '--transaction-demo', dest='airtime_demo', choices=['on', 'off'])
    options = args.parse_args()
    if run('hostname') != 'attentive-lagos-server':
        raise RuntimeError('Wrong server')
    old = json.loads(run('docker', 'inspect', NAME))[0]
    worker_env = dict(item.split('=', 1) for item in old['Config']['Env'] if '=' in item)
    demo = options.airtime_demo == 'on' if options.airtime_demo is not None else (worker_env.get('WEMA_DEV_AIRTIME_DEMO') == '1' or worker_env.get('WEMA_DEV_TRANSACTION_DEMO') == '1')
    if demo:
        bank = json.loads(run('docker', 'inspect', 'odion-recovery-lagos-banking-1'))[0]
        bank_env = dict(item.split('=', 1) for item in bank['Config']['Env'] if '=' in item)
        if (bank_env.get('WEMA_SANDBOX_AIRTIME_AUTO_APPROVE') != '1'
                or bank_env.get('WEMA_SANDBOX_BUSINESS_ID', '').replace('-', '').lower() != 'a0c8cda23b464ee0898c48f9a4d3a444'):
            raise RuntimeError('Demo narration requires the approved Wema sandbox connector')
    worker_env['WEMA_DEV_AIRTIME_DEMO'] = '1' if demo else '0'
    worker_env['WEMA_DEV_TRANSACTION_DEMO'] = '1' if demo else '0'
    binds = old['HostConfig'].get('Binds') or []
    source = next(Path(b.split(':')[0]) for b in binds if b.split(':')[1] == '/app/main.py')
    features = next(Path(b.split(':')[0]) for b in binds if b.split(':')[1] == '/app/agent/pre_rvc_features.py')
    patched = patch_caller_context(patch_waiting_main(patch_main(source.read_text())))
    patched_features = patch_inactivity(features.read_text())
    if options.verify_only:
        print('Verified Wema overlay and SSH target')
        return
    release = options.release.resolve()
    if not str(release).startswith('/opt/attentive/releases/wema-ci/'):
        raise RuntimeError('Release must be in the immutable Wema CI directory')
    dest = release / 'wema-main.py'
    dest.write_text(patched)
    os.chmod(dest, 0o600)
    features_dest = release / 'wema-pre-rvc-features.py'
    features_dest.write_text(patched_features)
    os.chmod(features_dest, 0o600)
    tag = 'attentive/wema-voice:' + options.revision[:12]
    base_tag = 'attentive/wema-base:' + old['Image'].split(':')[-1][:16]
    run('docker', 'tag', old['Image'], base_tag)
    subprocess.run(['docker', 'build', '-f', str(release/'deployment/wema/Dockerfile'),
        '--build-arg', 'BASE_IMAGE='+base_tag, '--build-arg', 'REVISION='+options.revision,
        '-t', tag, str(release)], check=True)
    run('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python', tag,
        '-c', 'import agent.wema_passkey_bridge; import py_compile; py_compile.compile("/app/agent/dynamic_tools.py",doraise=True)')
    # The probe uses the worker's own credentials, prints no caller or key data.
    for attempt in range(25):
        probe = subprocess.run(['docker', 'exec', '-i', NAME, 'python', '-'], input=IDLE_CHECK,
                               text=True, stdout=subprocess.DEVNULL)
        if probe.returncode == 0:
            break
        if probe.returncode != 3 or attempt == 24:
            raise RuntimeError('Cannot release while Wema has an active call or idle state is unknown')
        print('Waiting for the current Wema call to finish', flush=True)
        time.sleep(5)
    snapshot = release/'previous-container.json'
    fd = os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(old, f)
    config = copy.deepcopy(old['Config'])
    config['Env'] = [key+'='+value for key, value in worker_env.items()]
    config['Image'] = tag
    config['Labels'] = {**(config.get('Labels') or {}),
                        'org.opencontainers.image.revision': options.revision}
    host = copy.deepcopy(old['HostConfig'])
    replacements = {'/app/main.py': dest, '/app/agent/pre_rvc_features.py': features_dest}
    host['Binds'] = [str(replacements[b.split(':')[1]])+':'+b.split(':')[1]+':ro'
                     if b.split(':')[1] in replacements else b for b in binds]
    config['HostConfig'] = host
    backup = NAME + '-rollback-' + str(int(time.time()))
    run('docker', 'stop', '--time', '45', NAME)
    run('docker', 'rename', NAME, backup)
    created = None
    try:
        created = create(config)
        run('docker', 'start', NAME)
        for _ in range(45):
            state = json.loads(run('docker', 'inspect', NAME))[0]['State']
            if not state['Running']:
                raise RuntimeError('Wema worker exited')
            try:
                with urllib.request.urlopen('http://127.0.0.1:8400/', timeout=2) as response:
                    if response.status == 200:
                        break
            except Exception:
                pass
            time.sleep(2)
        else:
            raise RuntimeError('Wema worker did not become healthy')
    except Exception:
        if created:
            subprocess.run(['docker','stop','--time','10', NAME], stdout=subprocess.DEVNULL)
            run('docker','rename', NAME, NAME+'-failed-'+str(int(time.time())))
        run('docker','rename', backup, NAME)
        run('docker','start', NAME)
        raise
    print('Deployed Wema revision', options.revision, 'rollback container', backup)


if __name__ == '__main__':
    main()
