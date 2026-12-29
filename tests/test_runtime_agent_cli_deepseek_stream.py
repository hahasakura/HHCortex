"""Cases:

- Node.js execution of the embedded DSH reasoning plugin (live frames +
  uncommitted-attempt marker), matching ``TestDSHLiveReasoningFrames`` and
  ``TestDSHReasoningMarksOnlyUncommittedAttempts``. The module URL is the
  exact data: URL handed to the launcher.
- ``TestDSHLoopEmitsLiveReasoning`` drives ``ProtocolObserver`` with the raw
  DSH JSON frames.
- ``TestAgentCLITranslatorDeepSeekFlushesHeldTruncatedText`` overlaps
  ``tests/test_runtime_agentcli_stream.py::test_deep_seek_flushes_held_truncated_text``
  and is kept in that file.

Platform adaptations:
- Node.js is optional on win32; each Node case skips when ``node`` is not
  on PATH. The test writes a temporary .mjs file and runs it without
  ``--input-type=module`` so Windows command lines keep quoting simple.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import ExecutorDefinition, TelemetryEvent
from hhcortex.runtime.agent_cli import DSH_REASONING_MODULE_URL
from hhcortex.runtime.protocol import ProtocolObserver

NODE = shutil.which("node")


def _run_node_script(tmp_path: Path, source: str) -> None:
    script = tmp_path / "probe.mjs"
    script.write_text(source, encoding="utf-8")
    proc = subprocess.run(
        [NODE or "node", str(script), DSH_REASONING_MODULE_URL],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(NODE is None, reason="Node.js is required to load the headless plugin")
def test_dsh_live_reasoning_frames(tmp_path: Path) -> None:
    source = """
import assert from 'node:assert/strict';
const { apply } = await import(process.argv[2]);
let receive, now = 1000;
const events = [];
Date.now = () => now;
process.stdout.write = line => events.push(JSON.parse(line));
apply({ on(name, fn) { assert.equal(name, 'agent/assistant-stream'); receive = fn; } });
function chunk(text, origin) {
  receive({ agent: { id: 'root', session: { header: { origin } } }, frame: {
    type: 'chunk', attemptId: 'attempt-1', chunk: { type: 'reasoning-delta', index: 0, text }
  } });
}
chunk('child', 'subagent');
chunk('first');
assert.deepEqual(events.map(e => e.text), ['first']);
chunk(' + ');
now += 100;
chunk('next');
assert.deepEqual(events.map(e => e.text), ['first', ' + next']);
chunk(' tail');
await new Promise(r => setTimeout(r, 150));
assert.deepEqual(events.map(e => e.text), ['first', ' + next', ' tail']);
receive({ agent: { id: 'root', session: { header: {} } }, frame: {
  type: 'chunk', chunk: { type: 'block-end' }
} });
assert.deepEqual(events.map(e => e.text), ['first', ' + next', ' tail']);
assert.ok(events.every(e => e.type === 'thinking_delta' && e.sessionId === 'root' && e.block === 'attempt-1/0'));
"""
    _run_node_script(tmp_path, source)


@pytest.mark.skipif(NODE is None, reason="Node.js is required to load the headless plugin")
def test_dsh_reasoning_marks_only_uncommitted_attempts(tmp_path: Path) -> None:
    source = """
import assert from 'node:assert/strict';
const realWrite = process.stdout.write.bind(process.stdout);
const { apply } = await import(process.argv[2]);
const root = { id: 'root', session: { header: {} } };
const child = { id: 'child', session: { header: { origin: 'subagent' } } };
const events = [];
let receive;
process.stdout.write = line => { events.push(JSON.parse(line)); return true; };
apply({ on(_name, fn) { receive = fn; } });
const chunk = (attemptId, text) => receive({ agent: root, frame: { type: 'chunk', attemptId, chunk: { type: 'reasoning-delta', index: 0, text } } });
const end = (agent, attemptId, outcome) => receive({ agent, frame: { type: 'end', attemptId, outcome } });
const incomplete = { kind: 'committed', eventType: 'assistant/attempt' };
const complete = { kind: 'committed', eventType: 'assistant/message' };
end(root, 'empty', incomplete);
chunk('first', 'first part');
chunk('first', ' pending');
end(child, 'first', incomplete);
end(root, 'first', incomplete);
end(root, 'first', incomplete);
chunk('second', 'successful');
end(root, 'second', complete);
chunk('third', 'abandoned');
end(root, 'third', { kind: 'abandoned' });
const text = key => events.filter(e => e.block === key + '/0').map(e => e.text).join('');
assert.match(text('first'), /^first part pending[\\s\\S]*此尝试未完成/);
assert.equal(text('second'), 'successful');
assert.match(text('third'), /^abandoned[\\s\\S]*此尝试未完成/);
assert.equal(events.filter(e => e.text.includes('此尝试未完成')).length, 2);
assert.ok(events.every(e => e.type === 'thinking_delta' && e.sessionId === 'root'));
process.stdout.write = realWrite;
"""
    _run_node_script(tmp_path, source)


def test_dsh_loop_emits_live_reasoning() -> None:
    reasoning: list[str] = []

    def sink(event: Any) -> None:
        if event.name == "agent.reasoning":
            reasoning.append(event.message)

    observer = ProtocolObserver(
        ExecutorDefinition(kind="dsh", protocol="stream-json"), sink
    )

    def send(raw: str) -> None:
        observer.handle(TelemetryEvent(name="process.stdout", message=raw))

    send('{"type":"session","sessionId":"root"}')
    send('{"type":"thinking_delta","sessionId":"child","block":"c/0","text":"unrelated"}')
    send('{"type":"thinking_delta","sessionId":"root","block":"a/0","text":"first"}')
    assert reasoning == ["first"], reasoning
    send('{"type":"thinking_delta","sessionId":"root","block":"a/0","text":" tail"}')
    send('{"type":"thinking","text":"first tail"}')
    send('{"type":"final","text":"done","reason":{"kind":"completed"}}')
    assert reasoning == ["first", " tail"], reasoning
    assert observer.visible_output() == "done"
