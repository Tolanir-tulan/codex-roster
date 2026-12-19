"""Worker lifetime and MCP tests using isolated task state and fake providers."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from ai_bridge import task_manager
from ai_bridge.task_manager import worker_lock


REPO = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


class RosterWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ("roster-worker-" + uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "agents.toml").touch()
        self.enterContext(patch.dict(os.environ, AI_BRIDGE_WORKER_TASK=""))
        self.enterContext(patch.object(task_manager, "config_root", return_value=self.root))
        self.enterContext(patch.object(task_manager, "ensure_worker", side_effect=AssertionError))
        self.store = task_manager.Manager().store

    async def test_plain_worker_still_exits_after_90_seconds(self):
        with patch.object(task_manager, "time") as clock, patch.object(asyncio, "sleep") as sleep:
            clock.monotonic.side_effect = [0, 90, 91]
            await task_manager.worker()
            sleep.assert_awaited_once()

    async def test_roster_waits_for_old_lock_then_drains_active_task_on_close(self):
        started, finish = asyncio.Event(), asyncio.Event()
        reader, writer = os.pipe()
        stdin = self.enterContext(os.fdopen(reader, "rb"))
        parent = self.enterContext(os.fdopen(writer, "wb"))
        self.enterContext(patch.object(sys, "stdin", stdin))
        self.enterContext(patch.object(task_manager, "load_agents", return_value={}))

        async def fake(store, root, ident, request):
            started.set()
            await finish.wait()
            store.finish(ident, "completed", {})

        self.enterContext(patch.object(task_manager, "execute", fake))
        request = dict(agent_id="fake", working_directory=str(self.root))
        with worker_lock(self.root) as elected:
            self.assertTrue(elected)
            old = self.store.add(request)
            self.assertTrue(self.store.claim(old))
            waiter = asyncio.create_task(task_manager.worker(idle_seconds=0, roster_parent=os.getppid()))
            await asyncio.sleep(.1)
            self.assertFalse(waiter.done())
            self.assertEqual(self.store.row(old)["status"], "running")
            self.store.finish(old, "completed", {})

        async with asyncio.timeout(5):
            while True:
                with worker_lock(self.root) as free:
                    if not free:
                        break
                await asyncio.sleep(.1)
        ident = self.store.add(request)
        await asyncio.wait_for(started.wait(), 3)
        parent.close()
        await asyncio.sleep(.3)
        self.assertFalse(waiter.done())
        finish.set()
        await asyncio.wait_for(waiter, 2)
        self.assertEqual(self.store.row(ident)["status"], "completed")
        with worker_lock(self.root) as free:
            self.assertTrue(free)

    async def test_roster_closing_during_contention_never_recovers_tasks(self):
        closed = asyncio.Event()
        with worker_lock(self.root), patch.object(task_manager, "_watch_roster", return_value=closed), \
                patch.object(asyncio, "sleep", side_effect=lambda delay: closed.set()) as sleep, \
                patch.object(task_manager.Store, "interrupt") as interrupt:
            await task_manager.worker(roster_parent=123)
            sleep.assert_awaited_once()
            self.assertGreaterEqual(sleep.call_args.args[0], 1)
            interrupt.assert_not_called()

    def test_parent_must_match_launcher_and_have_a_pipe(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        stdin = self.enterContext(os.fdopen(reader, "rb"))
        with patch.object(sys, "stdin", stdin), self.assertRaises(ValueError):
            task_manager._watch_roster(os.getpid())
        with (self.root / "agents.toml").open("rb") as file, patch.object(sys, "stdin", file):
            with self.assertRaises(ValueError):
                task_manager._watch_roster(os.getppid())


@unittest.skipUnless(NODE, "Node.js is needed for the disposable fake Gemini CLI")
class WorkerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root, self.project, self.home = base / "state", base / "project", base / "home"
        for path in (self.root, self.project, self.home):
            path.mkdir()
        self.started = base / "executions.jsonl"
        self.marker = base / "descendant-survived"
        fake = base / "fake-gemini.js"
        fake.write_text(r'''
const fs = require('fs');
const cp = require('child_process');
const args = process.argv.slice(2);
if (args.includes('--version')) { console.log('0.32.0'); process.exit(0); }
if (args.includes('--help')) { console.log('--output-format --approval-mode --allowed-mcp-server-names --extensions --resume'); process.exit(0); }
let prompt = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', x => prompt += x);
process.stdin.on('end', () => {
  fs.appendFileSync(STARTED, JSON.stringify({pid:process.pid,prompt})+'\n');
  if (prompt.includes('CRASH_TEST')) {
    const script = 'setTimeout(()=>require("fs").writeFileSync('+JSON.stringify(MARKER)+',"alive"),2500)';
    cp.spawn(process.execPath, ['-e', script], {stdio:'ignore'});
    setTimeout(()=>{},30000);
  } else {
    setTimeout(()=>{
      console.log(JSON.stringify({type:'init',session_id:'12345678-1234-1234-1234-123456789012'}));
      console.log(JSON.stringify({type:'message',role:'assistant',content:'fake result'}));
      console.log(JSON.stringify({type:'result',status:'success'}));
    }, 2500);
  }
});
'''.replace('STARTED', json.dumps(str(self.started))).replace('MARKER', json.dumps(str(self.marker))), encoding="utf-8")
        (self.root / "agents.toml").write_text('[[agents]]\nid="fake"\nprovider="gemini"\nexecutable=' + json.dumps(str(fake)) + '\nmax_concurrent=1\ntimeout=30\nmodes=["read_only"]\n', encoding="utf-8")
        self.env = os.environ.copy()
        self.env.update({"AI_BRIDGE_HOME": str(self.root), "USERPROFILE": str(self.home), "HOME": str(self.home), "ProgramData": str(base / "programdata")})
        for key in ("AI_BRIDGE_WORKER_TASK", "GEMINI_CLI_SYSTEM_SETTINGS_PATH", "GEMINI_CLI_SYSTEM_DEFAULTS_PATH"):
            self.env.pop(key, None)
        self.workers = []
        self.addCleanup(self.cleanup_workers)
        self.start_worker()

    def cleanup_workers(self):
        for worker in self.workers:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=10)
            worker.stderr.close()

    def start_worker(self):
        proc = subprocess.Popen([sys._base_executable, "-I", str(REPO / "bridge_cli.py"), "worker"], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.workers.append(proc)
        for _ in range(100):
            if proc.poll() is not None:
                self.fail("Test worker exited: " + proc.stderr.read().decode("utf-8", "replace"))
            with worker_lock(self.root) as free:
                if not free:
                    return proc
            time.sleep(.05)
        self.fail("Test worker did not acquire its private lock")

    def mcp(self, name, arguments):
        request = {"jsonrpc":"2.0", "id":1, "method":"tools/call", "params":{"name":name, "arguments":arguments}}
        proc = subprocess.run([sys.executable, str(REPO / "bridge_cli.py"), "serve"], cwd=self.root, env=self.env, input=json.dumps(request)+"\n", text=True, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        response = json.loads(proc.stdout)
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def submit(self, prompt):
        return self.mcp("submit_task", {"agent_id":"fake", "prompt":prompt, "working_directory":str(self.project), "task_name":"test", "execution_mode":"read_only"})["task_id"]

    def wait_started(self, count):
        for _ in range(200):
            if self.started.exists() and len(self.started.read_text().splitlines()) >= count:
                return
            time.sleep(.05)
        self.fail("Fake provider did not start")

    def test_disconnect_reconnect_and_real_worker_restart(self):
        first = self.submit("normal")
        self.wait_started(1)
        status = self.mcp("wait_for_task", {"task_id": first, "timeout": 10})
        self.assertEqual(status["status"], "completed", status)
        result = self.mcp("get_task_result", {"task_id": first})
        self.assertEqual(result["final_response"], "fake result")
        if os.name != "nt":
            # The crash-cleanup mechanism under test is the Windows Job Object.
            return
        second = self.submit("CRASH_TEST")
        self.wait_started(2)
        self.workers[-1].kill()
        self.workers[-1].wait(timeout=10)
        self.start_worker()
        status = self.mcp("wait_for_task", {"task_id": second, "timeout": 10})
        self.assertEqual(status["status"], "interrupted", status)
        time.sleep(3)
        self.assertFalse(self.marker.exists(), "Test-owned provider descendant survived worker death")
        self.assertEqual(len(self.started.read_text().splitlines()), 2, "Interrupted task was replayed")
