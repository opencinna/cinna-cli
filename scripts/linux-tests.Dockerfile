# The test suite on Linux, as a normal user: root may read and write every file, so as
# root the tests for unreadable files fail. Only committed files are copied.
#
#   git archive HEAD | docker build -t cinna-cli-tests -f scripts/linux-tests.Dockerfile -
#   docker run --rm --init cinna-cli-tests [--parts N] [TEST_FILE ...]
FROM python:3.13-slim-bookworm
ARG MUTAGEN_VERSION=0.18.1
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends ca-certificates curl git procps >/dev/null \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir /opt/mutagen \
    && curl -fsSL "https://github.com/mutagen-io/mutagen/releases/download/v${MUTAGEN_VERSION}/mutagen_linux_$(dpkg --print-architecture)_v${MUTAGEN_VERSION}.tar.gz" \
       | tar xz -C /opt/mutagen \
    && ln -s /opt/mutagen/mutagen /usr/local/bin/mutagen
RUN pip install -q uv && useradd --create-home tester
USER tester
WORKDIR /home/tester/cinna-cli
COPY --chown=tester . .
RUN uv sync -q --extra dev
ENTRYPOINT [".venv/bin/python", "scripts/run_tests.py"]
