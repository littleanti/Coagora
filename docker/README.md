# Coagora in Docker

One command opens a room for several people.

## See it without a model

```bash
docker run --rm -p 127.0.0.1:8080:8080 ghcr.io/littleanti/coagora --demo
```

A script answers in this room, not an AI. The room, its tools, and the sample project are real. Open the printed
address (`UI: http://localhost:8080/?token=...`) in two browser windows, one of them private, so that you are two
people. Then send these messages:

1. First window: `Fix the failing tests`. This turn takes about a minute.
2. Second window, while the first turn runs: press **Join** on that turn and send `Which modules use average_price?`. The
   answer appears inside the first turn after 10 to 25 seconds, and that turn goes on. Without *Join* the question gets a
   turn of its own, which runs beside the first one.
3. Second window, after the answer: `Add type hints to every function in shop/cart.py`. The first turn changes the same
   file. The script times its write so that the two meet: the tool refuses the write, because the file has changed since
   this turn read it, and the turn makes its change again on the new version. If the first turn has already made its last
   change, the write passes at once.

The script knows only these messages. You can also stop a turn and send its message again. Each start has a new copy of
the sample. Ctrl+C ends the room.

This opens the port only to your own computer. For two people on two computers write `-p 8080:8080` and send the printed
link; read **Security** below first. It holds for the demo too: only the model is scripted, the shell is real.

## Use it with your model

All it needs is the address of an OpenAI-compatible model server (oMLX, vLLM, LM Studio, Ollama, llama.cpp, ...).

```bash
docker run --rm -p 127.0.0.1:8080:8080 --add-host host.docker.internal:host-gateway \
  -e AGENT_CLI_BASE_URL=http://localhost:8000/v1 \
  ghcr.io/littleanti/coagora
```

With a key, put the settings into a file, one `NAME=value` in a line and without quotes, and write `--env-file coagora.env`
instead of `-e ...`: the key then stays out of your shell's history. [The main README](../README.md#2-use-your-own-model)
has the addresses of common services.

You can also type the address, the key, and the model into a running room, the demo too: press the model chip 🤖 at the top
and fill in **Add an OpenAI-compatible model**. This lasts as long as the room; nothing is written to a file.

Open the printed address in two browser windows, one of them private, and pick two nicknames. The room starts with a
small sample project; its `TRY.md` says what to ask.

**On Linux**, a model server on the same computer must listen on an address that the container can reach: `0.0.0.0`
(every network of the computer) or the address of Docker's bridge (usually `172.17.0.1`). The container cannot reach a
server that listens only on `127.0.0.1`. Docker Desktop (Windows, macOS) can.

| setting | meaning |
| --- | --- |
| `-e AGENT_CLI_BASE_URL=...` | the server's address, usually ending in `/v1`. `localhost` means the computer that runs Docker |
| `-e AGENT_CLI_API_KEY=...` | the server's key, if it needs one |
| `-e AGENT_CLI_MODEL=...` | the model's name. Not needed if the server has one model; with several, the start lists them |
| `-e AGENT_CLI_REQUEST_FIELDS=...` | a JSON object with fields to add to every request to this model (OpenAI-compatible servers only). See below |
| `-v "${PWD}:/workspace"` | work on your own folder instead of the sample. On Linux, also `--user $(id -u):$(id -g)`; in Git Bash on Windows, put `MSYS_NO_PATHCONV=1` before `docker` |
| `-e GIT_AUTHOR_NAME=... -e GIT_AUTHOR_EMAIL=... -e GIT_COMMITTER_NAME=... -e GIT_COMMITTER_EMAIL=...` | who makes the commits in the room. Without them, and without `user.name` and `user.email` in the repository's own configuration, it is `Coagora room` |
| `-p 8080:8080` | let others on a trusted network join: send them the link with this computer's IP address |

Anything after the image's name goes to `agent-cli web`. `--base-url`, `--model`, and `--api-key` there work like the
settings above, and win over them:

```bash
... ghcr.io/littleanti/coagora --concurrency-contract serial   # one turn at a time (the image starts with parallel)
... ghcr.io/littleanti/coagora --dialect xml_fc                # how the model writes tool calls
... ghcr.io/littleanti/coagora --help
```

The start guesses the *dialect*, the form in which a model writes tool calls, from the model's name: `glm_argkey` for
GLM, `xml_fc` for Qwen3-Coder, otherwise `json_fc`. If the room shows format errors, try another one;
`native_fc` uses the server's own function calling.

`AGENT_CLI_REQUEST_FIELDS` is for what only your server knows. For example, this line in `coagora.env` keeps OpenRouter on
one provider and turns the model's reasoning off:

```
AGENT_CLI_REQUEST_FIELDS={"provider": {"only": ["baidu"], "allow_fallbacks": false}, "reasoning": {"enabled": false}}
```

The fields also go with the questions that the start asks about the model. They do not go to a model that somebody adds in
the room, nor to a profile or a skill whose `model:` names another model. A field that the room sets itself, such as
`model` or `max_tokens`, stops the start with a message.

OpenAI and Anthropic work too. Give a key, a model name, and these settings:

- OpenAI: `-e AGENT_CLI_BASE_URL=https://api.openai.com/v1`
- Anthropic: `-e AGENT_CLI_PROVIDER=anthropic -e AGENT_CLI_BASE_URL=https://api.anthropic.com/v1`

**Security**, with a model server and with `--demo`. Everybody who has the link can run shell commands in the container and
read its environment, including the key. The link and the room's traffic are not encrypted (plain HTTP).
Open the port only to people you trust. A command can reach the container itself, the mounted folder, and the network.
The network includes the services on the computer that runs Docker, such as the model server or a database, and the other
computers in its network.

## Building it

```bash
docker build -t coagora .
```

`python docker/smoke.py coagora` starts it with scripted models and checks that two people's turns run at the same time.
`.github/workflows/docker.yml` does the same, builds the image for amd64 and arm64, and publishes it as
`ghcr.io/littleanti/coagora`, tagged `latest` and with the version (`+` becomes `-`: `10.189.0-pt.34`).
