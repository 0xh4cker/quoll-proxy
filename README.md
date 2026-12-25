<img src="quoll/web/icon.svg" width="76" alt="">

# Quoll

An intercepting HTTP(S) proxy with its own desktop window, its own browser, and an AI that can drive both.
Works with DeepSeek or any other service that has an OpenAI-style chat API and tool calls, including local models.

**Use it only on apps you own or have permission to test.** Check that a bug bounty program allows automated
tools before you start an auto-browse on it.

![The AI working toward a goal in a demo app, with its plan on the right](docs/auto-browse.png)

## Install

You need [Python 3.11 or newer](https://www.python.org/downloads/) and about 1.5 GB of free space.

    git clone https://github.com/xitmakes/quoll-proxy.git
    cd quoll-proxy

Without git, choose **Code > Download ZIP** on GitHub and unpack it. Then start Quoll:

- **Linux and macOS:** `./start.sh`
- **Windows:** double-click `start.bat`

The first start downloads everything into this folder, which can take a while. After that the same command just opens
Quoll. On Debian and Ubuntu, install these first: `sudo apt install python3-venv libxcb-cursor0`

If your system's Python is older than 3.11 (Ubuntu 22.04, for example), install [uv](https://docs.astral.sh/uv/) and
`start.sh` gets a newer one by itself.

It is developed and tested on Linux. Windows and macOS should work but haven't been tested yet, so please open an
issue if something breaks.

- The proxy uses port 8081 and the interface port 8001. If they are taken: `./start.sh --proxy-port 8082 --ui-port 8002`
- **App menu (Linux):** `./start.sh --add-launcher` adds Quoll to your apps, so you can open it without a terminal.
- `--no-window` prints an address to open in a normal browser instead.
- **Update:** `git pull`, then start it again. If it then complains about a missing package, delete the `.venv` folder.
- **What is saved:** `session.db` in `~/.quoll-proxy` holds traffic and runs, including cookies and passwords from the
  sites you test. It isn't encrypted. *Clear all* in Traffic empties the traffic in it, and **Setup > When you close Quoll** turns saving off
  and deletes it. The oldest traffic is dropped past 1.5 GB, except requests with a note or tag.
- **Uninstall:** delete this folder and `~/.quoll-proxy`, and remove Quoll's certificate wherever you trusted it.

## First run

1. **Setup > AI model:** pick a provider, paste your key, choose *Save and test*. *Load models* lists what your key can use.
2. **Setup > Scope:** add the hosts you may test, such as `app.example.com` or `*.example.com`.
3. **Auto-browse:** enter a start address, say what the goal is, and choose *Start browsing*. Without a goal it
   explores the whole app.

For an app with a login, choose *Open browser*, log in on the live page yourself, then start.
The AI can also pause and ask you to log in. It never types passwords. The browser stays signed in between
sessions; delete the `browser` folder inside `~/.quoll-proxy` to clear it.

## Working together with the AI

- **Goal.** The AI shows its plan and works until the goal is reached. It can't just stop or settle for part of it.
  When it says it is done, a separate check goes through every requirement and looks at the proof; if something is
  missing, the AI has to go on. It may ask for your help, but only after the same work has hit a wall three times.
  The check is done by your AI model too, so it can be wrong: look at the evidence it links to.
- **Goals that may be impossible.** "Find a way to read another user's order" runs until it finds one or you stop
  it. To let it end either way, write "check whether" instead of "find".
- **No step limit.** A run lasts until the AI is done or you stop it, for days if need be. When the conversation gets
  too long the AI sums up its work and carries on, and it waits when your provider or connection is down. Every step
  is a paid request with most providers. The run shows about what it has cost, and **Setup** has the total and an
  optional limit that pauses the AI each time a run has cost that much. Prices for DeepSeek are built in and
  MartLLM reports its own; for other providers, enter yours. It's an estimate: set a spending limit at your provider too. *Think less* in
  Setup makes each step cheaper, but the AI may miss more. DeepSeek also charges half outside its peak hours. A run that
  repeats one action 25 times with the same result is stopped.
- **Change course.** Type a new instruction under the activity log whenever you like. It interrupts what the AI is
  doing, drops any question that was waiting, and the AI replans. After a run has ended it carries on from there.
- **Close it any time.** Traffic and AI runs are saved every second. When you open Quoll again, or after a crash, your
  last run is there: choose *Keep going* to carry on. It never starts again by itself. Starting a new run replaces the
  saved one. A run only works while Quoll is open and the computer is awake.
- **Take over.** Click the live page and the AI pauses. Click, type, scroll and drag as in any browser, then choose
  *Hand back to the AI*, or just send an instruction. While you have the page you can open any address, also outside
  the scope. The AI can't see those pages unless you tell it they are in scope.
- **See what it does.** The page is live video, with a marker where the AI clicks and types. Requests it sends without
  the page, which a browser never shows, appear in a panel over the page with their response.

![Taking over: the AI is paused while you use the page](docs/take-over.png)

![A request the AI sent without the page, shown with its response](docs/direct-request.png)

## What's in the window

| | |
|---|---|
| Auto-browse | The AI works toward your goal in a live page you can use too, and every request is recorded |
| Traffic | All requests, with filters. The spots along the top are the same list: click one to open it |
| Held | Stop requests or responses, edit them, then forward or drop |
| Replay | Change a request and send it again |
| Ask AI | Give it tasks on the captured traffic: read, compare, replay, hold, browse. Works while Auto-browse runs, which then has the browser to itself |
| Setup | Model, scope, permissions, match and replace, certificate |

![The traffic list with one request open](docs/traffic.png)

![Setup: scope, AI permissions, model and certificate](docs/setup.png)

## Limits on the AI

These are enforced in code (`quoll/guard.py`, `quoll/ai/tools.py`), not just asked for in the prompt.

- When it wants to go to a host outside your scope, Quoll asks you whether it is in scope. Nothing is sent there
  before you say yes, which adds the host to your scope. Links, redirects and direct requests are all caught. If you
  say no, or don't answer within five minutes, it goes on without that host. It can't see traffic from hosts outside
  your scope, only the names of those your in-scope pages use.
  Pages it opens still load their own third-party files, as in any browser.
- It can't change the scope by itself. An empty scope means it can't do anything.
- Sending forms and non-GET requests asks you first. You can turn that off.
- Anything that looks like deleting, paying or signing out asks as well, even with that turned off. This goes by
  words in the button or address, in English, so an oddly named button can get past it. Use a test account.
- **Don't ask me**, at the top of the window, is for when you're away: the AI then does all of the above without
  asking. You choose whether that includes hosts outside your scope. Those are allowed only while the switch is on,
  never hosts in your own network, and never a host you said no to in this run. The activity log shows everything it
  allowed itself. The switch goes off when Quoll closes. A web page can try to trick an AI, and with this on nobody
  checks, so use a test account.
- Cookies, tokens and passwords are masked before traffic goes to the model. This catches common formats, not every
  possible one. The rest of the in-scope traffic does go to your AI provider. Use a local model if it must not.
  MartLLM passes requests on to independent sellers, who may be able to read them.

## Using another browser or a phone

Set its HTTP and HTTPS proxy to `127.0.0.1:8081` and trust the certificate from *Setup*. For a phone, start with
`--host 0.0.0.0` on a network you trust, because anyone on it can then use the proxy. Never share
`~/.quoll-proxy/certs/quoll-ca.key`, and remove the certificate from your devices when you're done.

## Not supported yet

- HTTP/2 (apps fall back to HTTP/1.1) and live event streams (SSE)
- Recording WebSocket messages. They pass through, so apps keep working
- Keeping everything on very long runs: the oldest requests are dropped once their contents pass 1.5 GB, except
  those with a note
- AI control inside iframes and shadow DOM
- Uploading files and right-click menus in the live page. Use the browser's own window for those
- Quoll doesn't check the certificates of the sites it connects to

## Tests

    python tests/test_proxy.py
    python tests/test_ai.py
    python tests/test_control.py
    python tests/test_together.py
    python tests/test_copy.py
    python tests/test_long.py
    python tests/test_session.py

## License

MIT, see `LICENSE`.

Fonts: Bricolage Grotesque and JetBrains Mono, SIL Open Font License (`quoll/web/FONT-LICENSES.txt`).
