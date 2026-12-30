# The major is also named by the CI service, the image tags and the PGDATA paths
# (tests/unit/test_postgres_image_pins.py).
FROM postgres:19-bookworm

# procps: the restore drill runs pgrep in the sidecar. ca-certificates: pgBackRest's calls
# to S3 need them. pgbackrest is unpinned, since PGDG drops old builds; the check catches a
# major release, which renames options. Above the ARG and the COPY, so that a changed
# setting does not repeat the download.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl pgbackrest procps \
    && rm -rf /var/lib/apt/lists/* \
    && pgbackrest version | grep -q '^pgBackRest 2\.'

# Runs infra/backup/crontab in the sidecar. The SHA1 is the one the release publishes.
ARG TARGETARCH
ARG SUPERCRONIC_VERSION=v0.2.49
ARG SUPERCRONIC_SHA1_AMD64=e63c11a9726b775a6a11801e81af4f3fb926aa68
ARG SUPERCRONIC_SHA1_ARM64=0b6c5bb743e0b0dafed1132198c81807927ac413
RUN case "$TARGETARCH" in \
        amd64) sha1="$SUPERCRONIC_SHA1_AMD64" ;; \
        arm64) sha1="$SUPERCRONIC_SHA1_ARM64" ;; \
        *) echo "unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /usr/local/bin/supercronic \
        "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${TARGETARCH}" \
    && echo "${sha1}  /usr/local/bin/supercronic" | sha1sum -c - \
    && chmod 0755 /usr/local/bin/supercronic

# Read at every start (the CMD below), so a changed setting reaches an existing database.
# Not bind-mounted: a single-file mount keeps the old file after a `git checkout`.
COPY --chmod=0644 infra/postgres/postgresql.conf /etc/postgresql/postgresql.conf
# The resource profile's sizing, which postgresql.conf includes from this directory; without
# a profile it stays empty. Only that profile's postgres/ is mounted, so an edit to another
# profile keeps the cached image. The fallback, infra/postgres, holds nothing to copy.
ARG RESOURCE_PROFILE=
RUN --mount=type=bind,source=infra/${RESOURCE_PROFILE:+resources/$RESOURCE_PROFILE/}postgres,target=/tmp/profile \
    mkdir -p /etc/postgresql/conf.d \
    && if [ -n "$RESOURCE_PROFILE" ]; then \
        install -m 0644 /tmp/profile/*.conf /etc/postgresql/conf.d/; \
    fi

COPY --chmod=0644 infra/backup/pgbackrest.conf /etc/pgbackrest/pgbackrest.conf
COPY --chmod=0755 infra/backup/bin/ /usr/local/bin/
COPY --chmod=0644 infra/backup/crontab /etc/pgbackrest/crontab
# COPY --chmod gives the directory it creates 0644 too, which only root can enter.
RUN chmod 0755 /etc/pgbackrest

CMD ["postgres", "-c", "config_file=/etc/postgresql/postgresql.conf"]
