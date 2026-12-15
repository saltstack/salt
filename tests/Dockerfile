FROM debian:13.8
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv ca-certificates \
    && python3 -m venv /opt/env
ENV PATH="/opt/env/bin:$PATH" HOME=/tmp
WORKDIR /src
COPY pyproject.toml README.rst LICENSE NOTICE AUTHORS ./
COPY requirements requirements
COPY salt salt
RUN python -m pip install . && python -m pip check
COPY tests/integration.py /integration.py
WORKDIR /tmp
USER nobody
CMD ["python", "-u", "/integration.py"]
