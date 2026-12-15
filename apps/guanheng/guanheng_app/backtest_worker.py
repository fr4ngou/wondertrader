"""Own one native engine and leave evidence that survives a web restart."""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from time import monotonic, sleep

if __package__:
    from . import process_evidence as processes
    from .job_publication import atomic, now, owned_output, completed, read
else:
    import process_evidence as processes
    from job_publication import atomic, now, owned_output, completed, read


def engine_exec(directory, argv):
    identity = processes.identity(os.getpid())
    if not identity or os.getpgrp() != os.getpid() or os.getsid(0) != os.getpid():
        raise RuntimeError('Backtest engine needs its own session')
    # Keep the session leader alive so cancellation can still verify the tree
    # after the native engine exits and leaves descendants running.
    signal.signal(signal.SIGTERM, lambda *_: None)
    atomic(directory/'engine.json', dict(identity, started_at=now()))
    if (directory/'cancel.json').exists():
        return 0
    code = subprocess.call(argv)
    while processes.session_has_children(os.getpid()):
        sleep(.1)
    if code < 0:
        reason = -code
        if reason != signal.SIGKILL and reason != signal.SIGSTOP:
            signal.signal(reason, signal.SIG_DFL)
        os.kill(os.getpid(), reason)
    return code


def run(directory, argv):
    current = processes.identity(os.getpid())
    if current is None:
        raise RuntimeError('Cannot verify backtest worker identity')
    atomic(directory/'worker.json', dict(current, started_at=now()))
    if (directory/'cancel.json').exists():
        atomic(directory/'engine_exit.json', dict(launched=False, tree_exited=True, finished_at=now()))
        return
    atomic(directory/'engine_launch.json', dict(started_at=now()))
    if os.name == 'nt':
        name = 'Local\\GuanhengBacktest-' + directory.name
        proc = processes.WindowsEngine(argv, name, lambda item: atomic(directory/'engine.json',
                                                                               dict(item, started_at=now())))
    else:
        proc = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), '--engine', *argv],
                                stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        witnesses = {}
        cancelling_since = None
        while True:
            code = proc.poll()
            from_context = read(directory/'engine.json')
            if code is not None and from_context is None:
                # The Unix shim always records its own identity before entering the engine.
                atomic(directory/'engine_exit.json', dict(launched=False, tree_exited=True, exit_code=code,
                                                           finished_at=now()))
                return
            if code is not None and not processes.members(from_context):
                break
            if from_context is not None and (directory/'cancel.json').exists():
                if cancelling_since is None:
                    cancelling_since = monotonic()
                    processes.signal_engine(from_context, force=False, witnesses=witnesses)
                if monotonic() - cancelling_since >= 3:
                    processes.signal_engine(from_context, force=True, witnesses=witnesses)
            sleep(.1)
        atomic(directory/'engine_exit.json', dict(launched=True, tree_exited=True, exit_code=code,
                                                   finished_at=now()))
        root = directory.parents[1]
        output = owned_output(root, directory)
        published = completed(root, directory, output) if output is not None else None
        if published is not None:
            atomic(directory/'finished.json', published)
        elif code:
            print(f'wtpy 退出码 {code}，请核对回测输出', file=sys.stderr)
        shutil.rmtree(directory/'work', ignore_errors=True)
    finally:
        if os.name == 'nt':
            proc.close()


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--engine':
        sys.exit(engine_exec(Path.cwd(), sys.argv[2:]))
    else:
        run(Path.cwd(), sys.argv[1:])
