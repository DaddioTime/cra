#!/usr/bin/env python3
"""Real-app checks for what agents do on a developer's own local page: scripts that run before the page's (page_init_script,
#3221) and elements found by role and name (locator, #3223), with DevTools closed and open. Uses a temporary profile and a
local HTTP fixture only, and keeps Cra behind other apps.

    python3 Tests/mcp_local.py --app build/Cra.app
"""
import argparse
import http.server
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import tempfile
import threading
import time

parser = argparse.ArgumentParser()
parser.add_argument("--app", default="build/Cra.app")
options = parser.parse_args()
app = Path(options.app).resolve()
with (app / "Contents/Info.plist").open("rb") as file:
    executable = app / "Contents/MacOS" / plistlib.load(file)["CFBundleExecutable"]
# Short: a Unix socket path holds at most 104 bytes.
folder = Path(tempfile.mkdtemp(prefix="cra-mcp-lo-", dir="/tmp"))
profile = folder / "data"
profile.mkdir()
(profile / "settings.json").write_text(json.dumps({"hasSeenImportPrompt": True, "toolbarDefaultMigrated": True}))
downloads = folder / "downloads"
downloads.mkdir()
commands = folder / "commands"
commands.touch()
socket_path = profile / "mcp.sock"
checks = []

START = """<!doctype html><title>Start</title><script>window.first = String(window.marker); window.leaked = typeof hidden</script>
<h1>Start ready</h1><iframe src="/inner"></iframe>"""
INNER = "<!doctype html><title>Inner</title><script>window.first = String(window.marker)</script>"
HEAD = """<!doctype html><title>Form</title><style>button{position:relative}</style><script>
window.presses = 0; window.submits = 0;
addEventListener('mousedown', () => presses++, true);
const button = (text, off) => { const b = document.createElement('button'); b.textContent = text; b.disabled = !!off; return b; };
</script><h1>Form ready</h1><form id=f onsubmit="event.preventDefault(); submits++"></form>"""
FORMS = {
    # The disabled button is swapped for a new, enabled one: a ref to the old one is stale.
    "/swap": "<script>const old = button('Save', true); f.append(old); window.swap = () => old.replaceWith(button('Save'))</script>",
    "/two": "<script>f.append(button('Save'), button('Save'))</script>",
    "/covered": "<div id=over style='position:fixed;inset:0;z-index:9'></div><script>f.append(button('Save')); setTimeout(() => over.remove(), 1500)</script>",
    "/moving": "<script>const b = button('Save'); f.append(b); const t0 = performance.now(); (function go() { const t = performance.now() - t0;"
               " b.style.left = t < 2500 ? 200 + 150 * Math.sin(t / 60) + 'px' : '20px'; if (t < 2500) requestAnimationFrame(go) })()</script>",
    # The press itself replaces the button: one press, whatever the page does next.
    "/pressed": "<script>const b = button('Save'); f.append(b); b.addEventListener('mousedown', () => b.replaceWith(button('Save')))</script>",
    "/late": "<script>setTimeout(() => { const i = document.createElement('input'); i.setAttribute('aria-label', 'Full name'); f.append(i) }, 1200)</script>",
    "/framed": "<iframe src='/swap' width=500 height=200></iframe>",
}


class Fixture(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/gone":
            self.close_connection = True
            return
        body = (START if path == "/start" else INNER if path == "/inner" else HEAD + FORMS.get(path, "")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = "http://127.0.0.1:" + str(server.server_port)
elsewhere = "http://localhost:" + str(server.server_port)


def check(name, condition, detail=None):
    assert condition, f"{name}: {detail}"
    checks.append(name)
    print("PASS " + name, flush=True)


def eventually(predicate, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        found = predicate()
        if found:
            return found
        time.sleep(0.1)
    raise AssertionError("condition not met in time")


def listening():
    try:
        with socket.socket(socket.AF_UNIX) as probe:
            probe.connect(str(socket_path))
        return True
    except OSError:
        return False


class Client:
    def __init__(self, name):
        self.proc = subprocess.Popen([str(executable), "--mcp", str(socket_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.next_id = 0
        self.call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": name, "version": "1"}})
        self.proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.proc.stdin.flush()

    def call(self, method, params):
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}).encode() + b"\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def tool(self, tool_name, /, **arguments):
        return self.call("tools/call", {"name": tool_name, "arguments": arguments})["result"]

    def value(self, tool_name, /, **arguments):
        result = self.tool(tool_name, **arguments)
        assert not result["isError"], result
        return json.loads(result["content"][0]["text"])

    def failure(self, tool_name, /, **arguments):
        result = self.tool(tool_name, **arguments)
        assert result["isError"], result
        return result

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


environment = dict(os.environ, CRA_DATA_DIR=str(profile), CRA_COMMAND_FILE=str(commands), CRA_TEST_BACKGROUND="1",
                   CRA_AGENT_CONFIG_HOME=str(folder / "home"), CRA_TEST_DOWNLOADS_DIR=str(downloads))
environment.pop("CRA_SESSION", None)
log = (folder / "browser.log").open("ab")
process = subprocess.Popen([str(executable), "-mcpEnabled", "YES", "-mcpApprovesAgents", "YES", "-mcpAllowsScripts", "YES"],
                           env=environment, stdout=log, stderr=log)
try:
    eventually(listening, timeout=60)
    agent = Client("local-agent")
    eventually(lambda: not agent.tool("tabs_list")["isError"])

    def command(text):
        with commands.open("a") as file:
            file.write(text + "\n")

    def js(tab, expression):
        return agent.value("page_evaluate", tabId=tab, expression=expression)["result"].get("value")

    def go(tab, address, text):
        agent.value("page_navigate", tabId=tab, url=address)
        agent.value("page_wait", tabId=tab, url=address, text=text)

    def reload(tab):
        agent.value("page_history", tabId=tab, action="reload")
        agent.value("page_wait", tabId=tab, text="Start ready")
        return js(tab, "first")

    def said(result):
        return result["content"][0]["text"]

    def start_scripts(name):
        tab = agent.value("tab_open", url=url + "/start")["tabId"]
        agent.value("page_wait", tabId=tab, text="Start ready")
        return start_scripts_in(tab, name)

    def start_scripts_in(tab, name):
        added = agent.value("page_init_script", tabId=tab, action="add", script="const hidden = 1; window.marker = 'early' // set")
        check(name + ": a script is registered for the next load", added["origin"] == url and js(tab, "first") == "undefined", added)
        check(name + ": the page's first inline script sees it", reload(tab) == "early", js(tab, "first"))
        check(name + ": and so does a frame of the same address", js(tab, "frames[0].first") == "early")
        check(name + ": its variables stay its own", js(tab, "leaked") == "undefined")
        check(name + ": it runs again on every load", reload(tab) == "early")
        agent.value("page_init_script", tabId=tab, action="remove", id=added["id"])
        check(name + ": after removal and a reload it is gone", reload(tab) == "undefined")
        return tab

    def by_name(name, **open_with):
        """Every locator check, in a tab of its own."""
        tab = agent.value("tab_open", url=url + "/swap", **open_with)["tabId"]
        agent.value("page_wait", tabId=tab, text="Form ready")
        return by_name_in(tab, name)

    def by_name_in(tab, name):
        save = {"role": "button", "name": "Save"}
        go(tab, url + "/swap?" + name.replace(" ", ""), "Form ready")
        rows = agent.value("page_snapshot", tabId=tab, query="Save")["elements"]
        ref = next(row["ref"] for row in rows if row["role"] == "button")
        js(tab, "setTimeout(swap, 1200); 1")
        started = time.monotonic()
        agent.value("page_click", tabId=tab, locator=save, timeoutMs=15000)
        check(name + ": a click waits for the button that replaces a disabled one, and submits once",
              js(tab, "[presses, submits]") == [1, 1] and time.monotonic() - started > 0.8, js(tab, "[presses, submits]"))
        stale = agent.failure("page_click", tabId=tab, ref=ref)
        check(name + ": the old button's ref never moves to the new one", js(tab, "submits") == 1 and "tale" in said(stale), stale)

        go(tab, url + "/two?" + name.replace(" ", ""), "Form ready")
        two = agent.failure("page_click", tabId=tab, locator=save, timeoutMs=700)
        check(name + ": two matches are an error and nothing is pressed",
              "2 elements match" in said(two) and js(tab, "[presses, submits]") == [0, 0]
              and two["structuredContent"]["input"]["dispatchAttempted"] is False, two)
        return tab

    # A document-start script, with DevTools closed.
    start_tab = start_scripts("start script")
    broken = agent.failure("page_init_script", tabId=start_tab, action="add", script="window.a = ")
    escaped = agent.failure("page_init_script", tabId=start_tab, action="add", script="}); window.b = 1; (function () {")
    check("a script that doesn't compile is refused, with the reason", "SyntaxError" in said(broken) and "SyntaxError" in said(escaped), (broken, escaped))
    check("and leaves nothing behind", agent.value("page_init_script", tabId=start_tab, action="list")["scripts"] == [])

    marker = "window.marker = (window.marker || '') + '%s'"
    agent.value("page_init_script", tabId=start_tab, action="add", script=marker % "a")
    other = Client("second-agent")
    theirs = other.value("page_init_script", tabId=start_tab, action="add", script=marker % "b")
    check("two agents' scripts both run, in order", reload(start_tab) == "ab", js(start_tab, "first"))
    refused = agent.failure("page_init_script", tabId=start_tab, action="remove", id=theirs["id"])
    check("an agent can't remove another's", "of yours" in said(refused) and reload(start_tab) == "ab")
    other.close()
    check("an agent's scripts go with its connection", eventually(
        lambda: len(agent.value("page_init_script", tabId=start_tab, action="list")["scripts"]) == 1) and reload(start_tab) == "a")

    # The dev server fails for a moment: Chromium's error page isn't another address.
    agent.failure("page_navigate", tabId=start_tab, url=url + "/gone")
    time.sleep(1)
    go(start_tab, url + "/start?back", "Start ready")
    check("a failed load of the same address keeps the script", js(start_tab, "first") == "a", js(start_tab, "first"))

    go(start_tab, elsewhere + "/start", "Start ready")
    check("another address never sees it, not even its first load", js(start_tab, "first") == "undefined", js(start_tab, "first"))
    go(start_tab, url + "/start?again", "Start ready")
    check("and it stays gone when the tab comes back", js(start_tab, "first") == "undefined"
          and agent.value("page_init_script", tabId=start_tab, action="list")["scripts"] == [])

    agent.value("page_init_script", tabId=start_tab, action="add", script=marker % "off")
    command("cra://debug?mcpScripts=off")
    eventually(lambda: "page_init_script is off" in said(agent.tool("page_init_script", tabId=start_tab, action="list")))
    command("cra://debug?mcpScripts=on")
    eventually(lambda: not agent.tool("page_init_script", tabId=start_tab, action="list")["isError"])
    check("turning the JavaScript switch off removes it", reload(start_tab) == "undefined")

    # Elements by role and name.
    form_tab = by_name("locator")
    save = {"role": "button", "name": "Save"}
    go(form_tab, url + "/covered", "Form ready")
    agent.value("page_click", tabId=form_tab, locator=save, timeoutMs=15000)
    check("a button under an overlay is clicked once the overlay is gone", js(form_tab, "[presses, submits]") == [1, 1], js(form_tab, "[presses, submits]"))
    go(form_tab, url + "/covered?short", "Form ready")
    covered = agent.failure("page_click", tabId=form_tab, locator=save, timeoutMs=300)
    check("too short a wait says what was wrong and presses nothing", covered["structuredContent"]["input"].get("reason") == "covered"
          and js(form_tab, "presses") == 0, covered)
    go(form_tab, url + "/moving", "Form ready")
    agent.value("page_click", tabId=form_tab, locator=save, timeoutMs=20000)
    check("a moving button is pressed once, when it stands still", js(form_tab, "[presses, submits]") == [1, 1], js(form_tab, "[presses, submits]"))
    go(form_tab, url + "/pressed", "Form ready")
    agent.tool("page_click", tabId=form_tab, locator=save, timeoutMs=4000)
    check("a button that goes away under the press is never pressed again", js(form_tab, "presses") == 1, js(form_tab, "presses"))
    go(form_tab, url + "/late", "Form ready")
    agent.value("page_fill", tabId=form_tab, locator={"role": "textbox", "name": "full name"}, text="Ana Li", timeoutMs=15000)
    check("page_fill waits for a field by its label", js(form_tab, "document.querySelector('input').value") == "Ana Li")
    go(form_tab, url + "/framed", "Form ready")
    js(form_tab, "setTimeout(() => frames[0].swap(), 1000); 1")
    agent.value("page_click", tabId=form_tab, locator=save, timeoutMs=15000)
    check("a button in a same-site frame is found too", js(form_tab, "[frames[0].presses, frames[0].submits]") == [1, 1])
    none = agent.failure("page_click", tabId=form_tab, locator={"role": "button", "name": "Delete"}, timeoutMs=300)
    check("no match says so", "No button \"Delete\"" in said(none), none)
    by_name("locator, windowless", windowless=True)

    # The same with DevTools open on the tab, as a developer has it.
    agent.value("tab_show", tabId=form_tab)
    command("cra://action/devTools")

    def devtools_open():
        command("cra://debug?devToolsShown=local")
        time.sleep(1)
        return "devtools local: windows=0 open=1" in (folder / "browser.log").read_text(errors="replace") + "".join(
            path.read_text(errors="replace") for path in profile.glob("*.log"))

    eventually(devtools_open, timeout=40)
    go(form_tab, url + "/start?devtools", "Start ready")
    start_scripts_in(form_tab, "start script, DevTools open")
    by_name_in(form_tab, "locator, DevTools open")
    agent.close()
    print("ALL " + str(len(checks)) + " CHECKS PASSED", flush=True)
finally:
    with commands.open("a") as file:
        file.write("cra://debug?quit=1\n")
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()
    server.shutdown()
    print("ARTIFACT " + str(folder), flush=True)
