FROM registry.access.redhat.com/ubi10/s2i-base:10.3-1797411529 AS kafka_build

USER 0
ADD librdkafka .
RUN ./configure --prefix=/usr && \
    make && \
    make install

FROM registry.access.redhat.com/ubi10/ubi-minimal:latest@sha256:370f1ad9dd0476c032fd13e8d62804ae1d076721300eaa28146ca4c9a9fe0686

USER root

ENV APP_ROOT=/opt/app-root/src
WORKDIR $APP_ROOT

# PostgreSQL 16 is the default stream on RHEL/UBI 10 (no modules).
RUN microdnf install --setopt=tsflags=nodocs -y postgresql python3.14 python3.14-pip rsync tar procps-ng make git && \
    microdnf update -y gnupg2 glib2 libcap && \
    rpm -qa | sort > packages-before-devel-install.txt && \
    microdnf install --setopt=tsflags=nodocs -y libpq-devel python3.14-devel gcc libatomic cargo rust glibc-devel krb5-libs krb5-devel libffi-devel gcc-c++ make zlib zlib-devel openssl-libs openssl-devel libzstd libzstd-devel unzip which diffutils && \
    rpm -qa | sort > packages-after-devel-install.txt && \
    ln -s /usr/bin/python3.14 /usr/bin/python && \
    ln -s /usr/bin/python3.14 /usr/bin/python3

# Install librdkafka
COPY --from=kafka_build /usr/lib/librdkafka*.so* /usr/lib/
COPY --from=kafka_build /usr/lib/pkgconfig/rdkafka*.pc /usr/lib/pkgconfig/
COPY --from=kafka_build /usr/include/librdkafka /usr/include/librdkafka
RUN ldconfig

COPY api/ api/
COPY app/ app/
COPY lib/ lib/
COPY migrations/ migrations/
COPY swagger/ swagger/
COPY tests/ tests/
COPY utils/ utils/
COPY mk/ mk/
COPY Makefile Makefile
COPY gunicorn.conf.py gunicorn.conf.py
COPY inv_mq_service.py inv_mq_service.py
COPY inv_export_service.py inv_export_service.py
COPY logconfig.yaml logconfig.yaml
COPY manage.py manage.py
COPY pyproject.toml pyproject.toml
COPY uv.lock uv.lock
COPY requirements-bootstrap.txt requirements-bootstrap.txt
COPY pytest.ini pytest.ini
COPY run_gunicorn.py run_gunicorn.py
COPY run_command.sh run_command.sh
COPY run.py run.py
COPY wait_for_migrations.py wait_for_migrations.py
COPY jobs/ jobs/

ENV PIP_NO_CACHE_DIR=1
ENV UV_COMPILE_BYTECODE=1
# Workaround GCC failure building grpcio on UBI10 (Kessel SDK dependency).
# See https://github.com/grpc/grpc/issues/43754
ENV GRPC_PYTHON_CFLAGS=-march=x86-64-v2

# uv is a build-time tool only: remove it (and its caches) from the final image so
# its vendored TLS stack does not ship (e.g. GHSA-hq85-5cpj-mr62). It is removed in
# this same layer so it never persists in any committed layer. dumb-init, installed
# from the same bootstrap file, stays (it is the ENTRYPOINT).
RUN python3 -m pip install --require-hashes -r requirements-bootstrap.txt && \
    uv sync --frozen --no-dev && \
    python3 -m pip uninstall -y uv && \
    rm -f /usr/local/bin/uvx && \
    rm -rf /root/.cache/uv && \
    chown -R 1001:0 "$APP_ROOT/.venv"

ENV PATH="$APP_ROOT/.venv/bin:$PATH"

# remove devel packages that were only necessary for psycopg2 to compile
RUN microdnf remove  -y  libpq-devel python3.14-devel gcc cargo rust rust-std-static gcc-c++ && \
    microdnf clean all

ENV LD_LIBRARY_PATH=/usr/lib64:/usr/lib

RUN mkdir -p /licenses
COPY LICENSE /licenses

USER 1001

ENTRYPOINT [ "dumb-init", "--single-child", "./run_command.sh" ]

# Define labels for the iop-core-host-inventory
LABEL url="https://www.redhat.com"
LABEL name="iop-core-host-inventory" \
      description="This adds the satellite/iop-core-host-inventory-rhel10 image to the Red Hat container registry. To pull this container image, run the following command: podman pull registry.stage.redhat.io/satellite/iop-core-host-inventory-rhel10" \
      summary="A new satellite/iop-core-host-inventory-rhel10 container image is now available as a Technology Preview in the Red Hat container registry."
LABEL com.redhat.component="iop-core-host-inventory" \
      io.k8s.display-name="IoP Host Inventory" \
      io.k8s.description="This adds the satellite/iop-core-host-inventory image to the Red Hat container registry. To pull this container image, run the following command: podman pull registry.stage.redhat.io/satellite/iop-core-host-inventory-rhel10" \
      io.openshift.tags="insights satellite iop inventory"
