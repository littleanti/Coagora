# A Coagora room that needs only the address of a model server, or nothing with --demo. How to use it: docker/README.md
FROM python:3.12-slim

# The git identity is the last resort: a repository's or a user's own setting and GIT_AUTHOR_* win over --system.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl procps tini \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*' \
    && git config --system user.name 'Coagora room' \
    && git config --system user.email 'room@coagora.invalid' \
    && useradd --create-home --uid 1000 coagora \
    && mkdir /workspace && chown coagora:coagora /workspace

COPY pyproject.toml README.md LICENSE NOTICE /opt/coagora/src/
COPY agent_cli /opt/coagora/src/agent_cli
RUN pip install --no-cache-dir "/opt/coagora/src[web]" "pytest>=8,<10" && rm -rf /opt/coagora/src
COPY LICENSE NOTICE docker/start.py docker/demo_model.py /opt/coagora/
COPY docker/sample /opt/coagora/sample

# HOME stays writable when the container runs as another user (--user), who has no home folder here.
RUN mkdir -p /home/coagora/.agent-cli && chmod -R a+rwX /home/coagora
ENV HOME=/home/coagora PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER coagora
WORKDIR /workspace
EXPOSE 8080
ENTRYPOINT ["tini", "--", "python", "/opt/coagora/start.py"]
