# Coagora

![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)
![Python](https://img.shields.io/badge/python-3.10+-blue.svg)

**Several developers share one live coding-agent session.** They see the same conversation, work in the same folder, and
can each ask, watch, and stop the agent. [한국어 안내](README.ko.md)

- **Join a running turn.** Your message enters the turn that is already at work. The agent answers it as soon as it can
  and goes on with the rest.
- **Or open a turn of your own.** It runs at the same time, in the same conversation and folder. A gate puts conflicting
  file changes in order and refuses a write that is based on an outdated copy.
- **Stay in control together.** Everybody sees every step, anybody can stop any turn, and the card shows who did.

Joining is the default of `agent-cli web`. The Docker image starts with own turns, where you can press **Join** instead.

![A Coagora room: B's question joins A's turn and is answered there while the turn goes on](docs/images/coagora-room.png)

*Excerpts of a room: (1) the invitation link and the people, (2) A's turn, which B's question joined and which answers it,
(3) B's own turn at the same time, (4) stop one turn, and who stopped it, (5) a message about to join, (6) changed files.*

| you have | start here |
| --- | --- |
| Docker | [1. Try it without a model](#1-try-it-without-a-model): one command, no key |
| Docker and an API key or a model server | [2. Use your own model](#2-use-your-own-model): type them into the room, or into one file |
| Python, no Docker | [3. Install without Docker](#3-install-without-docker) |

There is no hosted demo: a room can run shell commands, so you run it on your own computer.

## 1. Try it without a model

You need [Docker](https://docs.docker.com/get-started/get-docker/). No key, no account, no model.

```bash
docker run --rm -p 127.0.0.1:8080:8080 ghcr.io/littleanti/coagora --demo
```

A script answers in this room, not an AI. The room, the tools, and the small sample project are real.

Open the printed address (`UI: http://localhost:8080/?token=...`) in **two browser windows, one of them private**. You are
now two people, A and B. Then:

1. **A** sends `Fix the failing tests`. This turn takes about a minute.
2. **B** presses **Join** on A's turn and sends `Which modules use average_price?`. The answer appears inside A's turn
   after 10 to 25 seconds, and A's turn goes on.
3. **B** sends `Add type hints to every function in shop/cart.py`, this time without *Join*. B gets a turn of B's own next
   to A's. Both turns change the same file: B's write is refused because the file has changed since B's turn read it, and
   B's turn makes the change again on the new version.

The script knows only these three messages. To ask anything else, add a model [in the room](#in-the-room). Ctrl+C ends the
room, and each start has a new copy of the sample.

## 2. Use your own model

Any server with an OpenAI-compatible API works: a hosted service with a key, or a server of your own. You need its address,
the key if it asks for one, and the name of a model.

| service | address | key | model |
| --- | --- | --- | --- |
| Google AI Studio | `https://generativelanguage.googleapis.com/v1beta/openai` | [free key](https://aistudio.google.com/apikey) | for example `gemini-3.1-flash-lite` |
| OpenAI | `https://api.openai.com/v1` | your key | for example `gpt-6.2-sol` |
| OpenRouter | `https://openrouter.ai/api/v1` | your key | a name from its [model list](https://openrouter.ai/models) |
| vLLM, oMLX, LM Studio, llama.cpp | `http://localhost:<port>/v1` | only if the server asks for one | not needed if the server has one model |
| Ollama | `http://localhost:11434/v1` | none | a name from `ollama list` |

There are two ways to enter them.

### In the room

Start the room of [section 1](#1-try-it-without-a-model), press the model chip 🤖 at the top of the page, fill in the form
**Add an OpenAI-compatible model**, and press **Add and use**. The next message goes to your model, for everybody in the
room. The key stays in the memory of this room: it is not written to a file and not shown to anybody. When the room ends, it
is gone.

If the model server runs on the same computer and this is Linux, start the room with
`--add-host host.docker.internal:host-gateway` after `docker run`.

### In a file

This is the way to go if you start rooms more than once. Make a text file `coagora.env`, with the values as they are,
without quotes:

```ini
AGENT_CLI_BASE_URL=https://api.openai.com/v1
AGENT_CLI_API_KEY=your-key
AGENT_CLI_MODEL=gpt-6.2-sol
```

Start the room in the folder that holds this file:

```bash
docker run --rm -p 127.0.0.1:8080:8080 --add-host host.docker.internal:host-gateway --env-file coagora.env ghcr.io/littleanti/coagora
```

The start first checks what the model can do, which can take a minute or two. Then open the printed address in two browser
windows, one of them private, and send the three messages of
[section 1](#1-try-it-without-a-model), or anything else. A real model takes its own time and its own way.

To work on **your own project** instead of the sample, run this in the project's folder. It expects `coagora.env` in the
folder above: the agent can read every file of the project, so keep the key out of it.

```bash
docker run --rm -p 127.0.0.1:8080:8080 --add-host host.docker.internal:host-gateway --env-file ../coagora.env -v "${PWD}:/workspace" ghcr.io/littleanti/coagora
```

The room keeps its conversation in a new folder `.agent-cli` there; do not commit it. On Linux also add
`--user $(id -u):$(id -g)`. In Git Bash on Windows, put `MSYS_NO_PATHCONV=1` before the command.

What to know about models:

- **Size.** The agent needs a model that follows a format and works in several steps. Take a hosted model or an open
  one of about 30B parameters or more. With models of 7B and 8B the room worked, but they guessed parts of their answers.
- **Context.** The room asks the server for the model's context window and refuses one under 16K tokens; 64K or more is
  better. If the server does not say it, the room sends one message that is far too long and reads the limit from the refusal.
- **Ollama** often starts a model with a window of 4K. Set `OLLAMA_CONTEXT_LENGTH=64000` before `ollama serve`, or use the
  slider in the app's settings. It also answers one request at a time, so two turns wait for each other;
  `OLLAMA_NUM_PARALLEL=2` changes that and needs more memory. On Linux with Docker it needs `OLLAMA_HOST=0.0.0.0`, too.
  Ollama's [FAQ](https://docs.ollama.com/faq) says where to set these.
- **Cost.** With a paid service, every step of every turn sends the conversation again. Set a spending limit first. The
  free tier of Google AI Studio is enough for the three messages, but Google may
  [use what you send](https://ai.google.dev/gemini-api/docs/pricing) to improve its products: keep it to the sample.
- **What we tested.** The paper's main study (280 runs) used DeepSeek V4.1 Flash through OpenRouter, pinned to one provider;
  its first two studies used oMLX. This image we also ran with Google AI Studio (`gemini-3.1-flash-lite`, all conditions of
  the table below) and with Ollama. For OpenAI we followed the documentation and did not test with a live account.

All settings, and how to let others on your network join, are in [docker/README.md](docker/README.md).

## 3. Install without Docker

You need Python 3.10 or newer and git, on Linux or macOS. On Windows use Docker or WSL.

```bash
git clone https://github.com/littleanti/Coagora.git
python3 -m venv coagora-env
source coagora-env/bin/activate
pip install "./Coagora[web]" pytest
agent-cli setup
```

The command is called `agent-cli`, after the tool that Coagora builds on. `agent-cli setup` asks for a name for the server
(yours to choose, in lowercase letters, digits, and `-`), the kind of server (`1`, OpenAI compatible), its address from the
table above, the key, and the model, and saves them in `~/.agent-cli/config.json`. If it says `Could not list models`, check
the address. Then start a room, here with a copy of the sample project, or in the folder of your own:

```bash
cp -r Coagora/docker/sample shop
cd shop
agent-cli web --concurrency-contract parallel --dialect json_fc
```

The browser opens. Copy the link with 🔗 into a second, private window. Here the agent's commands run on your computer
itself, not in a container.

## The paper's conditions

| in the paper | how to get it |
| --- | --- |
| *Join*: every message enters the running turn | `--concurrency-contract serial`; this is the default of `agent-cli web` |
| *Own*: every message opens its sender's own turn, or enters it while it runs | `--concurrency-contract parallel`; the Docker image starts with it |
| *Choice*: the sender picks for each message | the same, and press **Join** on a turn |
| *Late*: *Join* without early answers | `--concurrency-contract serial --early-answers off`; needs a real model, because the script of `--demo` always answers early |

With Docker, write these options after the image's name. The harness, the tasks, and the published data are in
[coagora-pair-bench](https://github.com/littleanti/coagora-pair-bench); the scripts for the other measurements are in
[bench/multiuser](bench/multiuser).

## If something does not work

| what you see | what to do |
| --- | --- |
| `port is already allocated`, `ports are not available` | write `-p 127.0.0.1:9090:8080` and change the port in the printed address to 9090, too |
| `Cannot reach the model server`, `Cannot reach a model server`, `Cannot connect to the server` | check the address. On Linux, a server on the same computer must listen on `0.0.0.0`, not only on `127.0.0.1` |
| `refused the key`, `refused the API key` | check the key. In `coagora.env` it has no quotes and no spaces |
| `The server has several models` | in the room, open the list ▼ in the field **Model**; in `coagora.env`, set `AGENT_CLI_MODEL` to one of the printed names |
| `404 Client Error` after each message | the address is probably wrong: compare it with the table above; most end in `/v1` |
| `context window 4,096 is below the 16,384 minimum` | with Ollama, set `OLLAMA_CONTEXT_LENGTH` as described [above](#in-a-file) and restart it |
| `No dialect for model` | add `--dialect json_fc` |
| `No progress: the last 10 responses produced nothing new` | the model does not write tool calls in the form that the room expects. Try a larger model, or start the room with your model ([in a file](#in-a-file)) and one of these at the end of the command: `--dialect native_fc` (the server's own function calling), `xml_fc` (Qwen3-Coder), or `glm_argkey` (GLM) |
| `LLM request failed (ReadTimeout)` | the server did not begin to answer within two minutes. It may be busy with another turn; the room tries again |
| the second window is the same person | it must be a private window or another browser |

## Security

**Coagora is not a sandbox.** Everybody who has the link can run shell commands where the room runs and can read its
environment, including the key. The link and the traffic are not encrypted. The commands above open the room only to your own
computer. Open it to others only on a network that you trust.

## More

- [docker/README.md](docker/README.md): all settings of the image
- [docs/parallel-turns/PORT_DESIGN.md](docs/parallel-turns/PORT_DESIGN.md): how simultaneous turns, joining, and early
  answers work (Korean)
- [docs/REFERENCE.md](docs/REFERENCE.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): every command and option, and the
  structure of the code (Korean)

Coagora is a fork of [dujeonglee/agent-cli](https://github.com/dujeonglee/agent-cli). From it come the agent, its tools,
and a shared room whose messages join the one running turn. Coagora adds early answers, simultaneous turns with the choice
to join, the gate for conflicting changes, and a card and a stop button per turn. Versions are `<agent-cli version>+pt.<N>`.

Apache License 2.0: [LICENSE](LICENSE), [NOTICE](NOTICE).
