"""Native Codex bridge CLI. No model-selected command executes in this process."""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from session import CodingSession
from transport import ResponsesClient, Failure, redact


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def run_paths(run_id):
    if not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', run_id):
        raise Failure('Use the actual stable Codex thread UUID as run-id')
    from setup import codex_home
    base = codex_home() / 'ultrafast-runs'
    base.mkdir(parents=True, exist_ok=True)
    return base / f'coding-{run_id}.json'


def serve(session, *, task=None, input_stream=None, output_stream=None, sleeper=time.sleep, clock=time.time):
    """Run a parent-controlled JSONL session without executing model tools.

    A single client instance belongs to this loop.  A reconnect only reads status;
    it never starts a task or funds a continuation on its own.
    """
    input_stream = input_stream or sys.stdin
    output_stream = output_stream or sys.stdout

    def emit(value):
        output_stream.write(json.dumps(value, ensure_ascii=True) + "\n")
        output_stream.flush()

    def failure(value):
        result = {'error': str(value), 'fallback': False}
        if isinstance(value, Failure) and value.receipt:
            result['receipt'] = value.receipt
        return result

    def run_with_safe_retries(operation):
        """Retry one incoming start/next/resume control at most twice.

        A later parent-issued resume remains available after repair, but only
        for the same durably confirmed no-generation request.
        """
        try:
            return operation()
        except Failure as exc:
            if not session._retryable_rejection(exc.receipt):
                raise
            state = session.status()
            if state.get('status') != 'request_rejected':
                raise
        for _ in range(2):
            delay = state.get('retry_not_before', 0) - clock()
            if delay > 30:
                return state
            if delay > 0:
                sleeper(delay)
            try:
                return session.resume()
            except Failure:
                state = session.status()
                if state.get('status') != 'request_rejected':
                    raise
        # This control's automatic retry burst is exhausted.  Leave the
        # durable classified request intact for a later parent repair/resume.
        return session.status()

    try:
        if task is not None:
            try:
                emit(run_with_safe_retries(lambda: session.start(
                    task['root'], task['task'], task.get('instructions', ''), explicit=task.get('explicit') is True,
                    reasoning_effort=task.get('reasoning_effort') or 'high', budget_usd=task.get('budget_usd'),
                    unlimited=task.get('unlimited', False), serve=True)))
            except Failure as exc:
                emit(failure(exc)); return None
        else:
            emit(session.status())
        for line in input_stream:
            if not line.strip():
                continue
            try:
                control = json.loads(line)
                if not isinstance(control, dict) or not isinstance(control.get('type'), str):
                    raise Failure('Invalid serve control message')
                kind = control['type']
                if kind == 'status': result = session.status()
                elif kind == 'tool-start': result = session.ack_tool_start(control.get('call_id'))
                elif kind == 'next': result = run_with_safe_retries(lambda: session.advance(control.get('results'), control.get('steering', '')))
                elif kind == 'resume': result = run_with_safe_retries(lambda: session.resume(control.get('steering', '')))
                elif kind == 'budget': result = session.set_budget(control.get('budget_usd'), control.get('unlimited', False))
                elif kind == 'effort': result = session.set_effort(control.get('reasoning_effort'))
                elif kind == 'stop':
                    # The loop processes controls only while idle. A currently
                    # blocking generation is bounded by transport timeout and is
                    # intentionally not cancelled/replayed by this helper.
                    result = session.status()
                    close = getattr(session.client, 'close', None)
                    if result['status'] != 'in_flight' and callable(close): close()
                    emit(result); return None
                else: raise Failure('Unsupported serve control message')
                emit(result)
            except (Failure, ValueError, KeyError) as exc:
                emit(failure(exc))
    finally:
        close = getattr(session.client, 'close', None)
        if callable(close): close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='mode', required=True)
    p = sub.add_parser('coding-start'); p.add_argument('--task-file', required=True)
    p.add_argument('--explicit', action='store_true'); p.add_argument('--run-id', required=True)
    p = sub.add_parser('coding-next'); p.add_argument('--results-file', required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--steering-file')
    p = sub.add_parser('coding-status'); p.add_argument('--run-id', required=True)
    p = sub.add_parser('coding-budget'); p.add_argument('--run-id', required=True)
    choice = p.add_mutually_exclusive_group(required=True)
    choice.add_argument('--budget-usd'); choice.add_argument('--unlimited', action='store_true')
    p = sub.add_parser('coding-effort'); p.add_argument('--run-id', required=True)
    p.add_argument('--reasoning-effort', required=True, choices=('low', 'medium', 'high', 'xhigh', 'max'))
    p = sub.add_parser('coding-resume'); p.add_argument('--run-id', required=True)
    p.add_argument('--steering-file')
    p = sub.add_parser('coding-recover-rejection'); p.add_argument('--run-id', required=True)
    p.add_argument('--task-file', required=True); p.add_argument('--explicit', action='store_true')
    p = sub.add_parser('coding-serve'); p.add_argument('--run-id', required=True)
    p.add_argument('--task-file'); p.add_argument('--explicit', action='store_true')
    p.add_argument('--transport', choices=('websocket', 'http'), default='websocket')
    sub.add_parser('setup-check', help='Offline check; never prints your key or calls the API')
    p = sub.add_parser('setup-acknowledge', help='Record your explicit own-key/billing consent; offline')
    p.add_argument('--own-key-and-billing', action='store_true', required=True)
    args = parser.parse_args()
    from setup import check, acknowledge, require_setup
    if args.mode == 'setup-check': return check()
    if args.mode == 'setup-acknowledge': return acknowledge()
    if args.mode in ('coding-start', 'coding-next', 'coding-resume', 'coding-serve'):
        require_setup()
    coding_path = run_paths(args.run_id)
    if args.mode.startswith('coding-'):
        if args.mode == 'coding-serve':
            if args.transport == 'websocket':
                try:
                    from websocket_transport import ResponsesWebSocketClient
                except ImportError:
                    raise Failure('WebSocket transport is unavailable') from None
                client = ResponsesWebSocketClient()
            else:
                client = ResponsesClient()
            session = CodingSession(coding_path, client)
            task = load(args.task_file) if args.task_file else None
            if task is not None:
                task['explicit'] = args.explicit
            return serve(session, task=task)
        session = CodingSession(coding_path)
        if args.mode == 'coding-start':
            task = load(args.task_file)
            return session.start(task['root'], task['task'], task.get('instructions', ''),
                                 explicit=args.explicit,
                                 reasoning_effort=task.get('reasoning_effort') or 'high',
                                 budget_usd=task.get('budget_usd'), unlimited=task.get('unlimited', False))
        if args.mode == 'coding-budget':
            return session.set_budget(args.budget_usd, args.unlimited)
        if args.mode == 'coding-effort':
            return session.set_effort(args.reasoning_effort)
        if args.mode == 'coding-resume':
            steering = Path(args.steering_file).read_text(encoding='utf-8-sig') if args.steering_file else ''
            return session.resume(steering=steering)
        if args.mode == 'coding-recover-rejection':
            return session.recover_rejected_start(load(args.task_file), explicit=args.explicit)
        if args.mode == 'coding-next':
            steering = Path(args.steering_file).read_text(encoding='utf-8-sig') if args.steering_file else ''
            return session.advance(load(args.results_file), steering=steering)
        return session.status()


if __name__ == '__main__':
    try:
        result = main()
        # `coding-serve` writes one JSON object per control event itself. Other
        # commands return one value for the traditional CLI output contract.
        if result is not None:
            print(json.dumps(result, ensure_ascii=True))
    except (Failure, ValueError, OSError, KeyError, RuntimeError) as exc:
        result = {'error': redact(str(exc)), 'fallback': False}
        if isinstance(exc, Failure) and exc.receipt:
            result['receipt'] = exc.receipt
        print(json.dumps(result, ensure_ascii=True))
        raise SystemExit(1)
