FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_NO_CACHE=1 \
    PATH="/srv/bis/.venv/bin:$PATH" BIS_DATA=/var/lib/bis
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --home-dir /var/lib/bis --create-home bis
RUN --mount=type=secret,id=build_ca \
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \
    pip install --no-cache-dir uv==0.13.9
WORKDIR /srv/bis
COPY pyproject.toml uv.lock ./
RUN --mount=type=secret,id=build_ca \
    if [ -f /run/secrets/build_ca ]; then export SSL_CERT_FILE=/run/secrets/build_ca; fi; \
    uv sync --frozen --no-dev --no-install-project --python /usr/local/bin/python
COPY bis ./bis
COPY migrations ./migrations
RUN chmod -R a+rX bis migrations
USER 10001
EXPOSE 8100
ENTRYPOINT ["python","-m","bis"]
CMD ["serve","--host","0.0.0.0"]
