"""Owned Linux acceptance controller, stdlib only; invoked by explicit fixture.

Imports the shipped exec primitive by file path because the immutable SSH test
image contains no application dependencies. This certifies lifetime primitives,
not Linux driver/deployment inventory or whole-adapter acceptance.
"""
import ctypes
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import time


def load_launcher():
    spec=importlib.util.spec_from_file_location('owned_ssh_exec','/adapter/ssh_exec.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def host():
    phase=sys.argv[2]
    data=json.loads(Path('/resource.json').read_text())
    path=Path('/tmp/agentogami-sql-ssh-'+str(os.getpid()))
    guard=subprocess.Popen([sys.executable,'-I','-B','/adapter/ssh_files.py',str(path)],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,close_fds=True)
    assert select.select([guard.stdout],[],[],3)[0] and guard.stdout.read(1)==b'R'
    if phase=='empty':
        print(json.dumps({'directory':str(path),'pid':None,'port':None}),flush=True)
        signal.pause()
    (path/'identity').write_bytes(Path('/client').read_bytes())
    (path/'identity').chmod(0o600)
    (path/'config').write_text('User '+data['user']+'\n')
    (path/'known_hosts').write_text('[127.0.0.1]:2222 '+data['host_key']+'\n')
    if phase=='files':
        print(json.dumps({'directory':str(path),'pid':None,'port':None}),flush=True)
        signal.pause()
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1',0)); port=reserve.getsockname()[1]
    argv=['/usr/bin/ssh','-F',str(path/'config'),'-N','-T','-L',f'127.0.0.1:{port}:127.0.0.1:2222',
        '-p','2222','-i',str(path/'identity'),'-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
        '-o','IdentityAgent=none','-o','IdentitiesOnly=yes','-o','ExitOnForwardFailure=yes',
        '-o','ControlMaster=no','-o','ControlPath=none','-o','UserKnownHostsFile='+str(path/'known_hosts'),
        '-o','GlobalKnownHostsFile=/dev/null','--','127.0.0.1']
    pool=ThreadPoolExecutor(max_workers=1)
    child=pool.submit(load_launcher().spawn,argv,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,close_fds=True,env={}).result()
    if phase=='spawn':
        print(json.dumps({'directory':str(path),'pid':child.pid,'port':port}),flush=True)
        signal.pause()
    deadline=time.monotonic()+3
    while True:
        assert child.poll() is None and time.monotonic()<deadline
        # Confirm actual exec and the listener's inode belongs to this PID.
        if load_launcher().listener_owned(port,child.pid):
            assert Path(f'/proc/{child.pid}/exe').resolve()==Path('/usr/bin/ssh').resolve()
            break
        time.sleep(.005)
    print(json.dumps({'directory':str(path),'pid':child.pid,'port':port}),flush=True)
    signal.pause()


def main():
    assert sys.platform=='linux'
    print('LINUX_INVENTORY',json.dumps({str(path):hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (Path(sys.executable).resolve(),Path('/usr/bin/ssh'),
            Path('/adapter/ssh_exec.py'),Path('/adapter/ssh_files.py'))}),flush=True)
    # Test-only controller adopts/reaps killed helper descendants (no zombies
    # masquerading as surviving authenticated processes).
    assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0  # PR_SET_CHILD_SUBREAPER
    launcher=load_launcher()
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0)); listener.listen(1)
        port=listener.getsockname()[1]
        transient=os.open(os.devnull,os.O_RDONLY)
        readlink=launcher.os.readlink
        vanished=[]
        def churn(path):
            if str(path)==f'/proc/{os.getpid()}/fd/{transient}' and not vanished:
                os.close(transient)
                vanished.append(True)
            return readlink(path)
        launcher.os.readlink=churn
        try:
            assert launcher.listener_owned(port,os.getpid()), 'vanished unrelated FD erased real listener ownership'
            assert vanished
        finally:
            launcher.os.readlink=readlink
            if not vanished: os.close(transient)
        assert not launcher.listener_owned(port,os.getpid()+1000000), 'nonexistent PID cannot own listener'
        def denied(path): raise PermissionError('synthetic procfs denial')
        launcher.os.readlink=denied
        try:
            try: launcher.listener_owned(port,os.getpid())
            except PermissionError: pass
            else: raise AssertionError('access denial silently accepted ownership')
        finally:
            launcher.os.readlink=readlink
    assert not launcher.listener_owned(port,os.getpid()), 'closed listener cannot gain readiness from empty evidence'
    print('LINUX_VANISHED_FD PASS',flush=True)
    # One observed ready-window failure had no child diagnostic in the original
    # run. Eight fresh ready launches specifically probe that nondeterminism;
    # this is bounded local fixture work, not repeated unrelated SQL checks.
    for phase in ('empty','files','spawn',*('ready',)*8):
        parent=subprocess.Popen([sys.executable,'-I','-B',__file__,'--host',phase],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        assert select.select([parent.stdout],[],[],5)[0], 'Linux helper startup deadline'
        line=parent.stdout.readline()
        if not line:
            _,diagnostic=parent.communicate(timeout=1)
            raise AssertionError('Linux helper failed at '+phase+': '+diagnostic[:4096])
        receipt=json.loads(line)
        parent.kill(); parent.wait(timeout=3)
        deadline=time.monotonic()+5
        alive=True
        while time.monotonic()<deadline:
            alive=False
            if receipt['pid'] is not None:
                try:
                    alive=os.waitpid(receipt['pid'],os.WNOHANG)[0]==0
                except ChildProcessError:
                    alive=Path('/proc/'+str(receipt['pid'])).exists()
            if not alive and not Path(receipt['directory']).exists(): break
            time.sleep(.005)
        assert not alive, 'Linux exact SSH child survived parent death'
        assert not Path(receipt['directory']).exists(), 'Linux private directory survived parent death'
        if receipt['port'] is not None:
            with socket.socket() as check:
                assert check.connect_ex(('127.0.0.1',receipt['port']))!=0
        print('LINUX_HOSTKILL',phase,'PASS',flush=True)
    # Original parent already gone before the launcher arms PDEATHSIG: never
    # exec even a harmless marker-writing target. This tests the parent recheck.
    marker=Path('/tmp/late-auth-marker')
    refused=subprocess.run([sys.executable,'-I','-B','/adapter/ssh_exec.py',str(os.getpid()+1000000),
        sys.executable,'-c',"open('/tmp/late-auth-marker','w').write('forbidden')"],timeout=3)
    assert refused.returncode!=0 and not marker.exists()
    print('LINUX_PARENT_RECHECK PASS',flush=True)


if __name__=='__main__':
    host() if len(sys.argv)>1 and sys.argv[1]=='--host' else main()
