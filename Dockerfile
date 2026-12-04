FROM python:3.12-slim

ARG DEBIAN_FRONTEND=noninteractive
ARG GIT_COMMIT=
ARG GIT_REF=
ARG BUILD_TIME=
ARG GIT_DIRTY=
ENV POETRY_VIRTUALENVS_CREATE=false \
    POETRY_NO_INTERACTION=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    EVSE_BUILD_COMMIT=${GIT_COMMIT} \
    EVSE_BUILD_REF=${GIT_REF} \
    EVSE_BUILD_TIME=${BUILD_TIME} \
    EVSE_BUILD_DIRTY=${GIT_DIRTY}

# gcc is only needed to build the netifaces extension for evse-discovery.
# Install the dependencies and remove the compiler in the same layer so the
# final image stays small.
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && pip install --no-cache-dir "poetry>=1.8,<2" \
    && poetry config virtualenvs.create false \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY poetry.lock pyproject.toml /app/

RUN poetry install --no-root --only main \
    && apt-get purge -y --auto-remove gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/* /root/.cache/pip

COPY . /app/
RUN poetry install --only main

EXPOSE 5000
EXPOSE 5001

RUN ln -fs /usr/share/zoneinfo/Europe/London /etc/localtime

# Liveness probe for the web process and control loop.  Compose uses the same
# endpoint; keeping it here means a plain `docker run` is also monitored.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-m", "evse_controller.healthcheck"]

ENTRYPOINT ["/usr/local/bin/python"]
CMD ["-m", "evse_controller.app"]
