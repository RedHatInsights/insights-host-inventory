# Match app Python; provides HOME/PATH/user 1001 and a writable venv like the old s2i base.
FROM registry.access.redhat.com/ubi10/python-314-minimal:latest

ENV APP_ROOT=/opt/app-root/src
WORKDIR $APP_ROOT

USER 0
# PostgreSQL 16 is the default stream on RHEL/UBI 10 (no modules).
# gcc/libpq-devel/python3.14-devel are required for psycopg2 to build from source.
RUN microdnf install -y postgresql gcc libpq-devel python3.14-devel && \
    microdnf clean all

COPY api/ api/
COPY app/ app/
COPY lib/ lib/
COPY migrations/ migrations/
COPY swagger/ swagger/
COPY tests/ tests/
COPY utils/ utils/
COPY jobs/ jobs/
COPY Makefile Makefile
COPY gunicorn.conf.py gunicorn.conf.py
COPY wait_for_migrations.py wait_for_migrations.py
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
RUN chown -R 1001:0 ./
USER 1001

ENV PATH="$APP_ROOT/.venv/bin:$PATH"
# Workaround GCC failure building grpcio on UBI10 (Kessel SDK dependency).
# See https://github.com/grpc/grpc/issues/43754
ENV GRPC_PYTHON_CFLAGS=-march=x86-64-v2

RUN pip install --require-hashes -r requirements-bootstrap.txt && \
    uv sync --frozen

CMD bash -c 'make upgrade_db && make run_inv_mq_service'
