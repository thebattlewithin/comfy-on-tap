# comfy-on-tap controller: CloudRift API, worker setup over SSH, SSH tunnel, guards, control panel.
FROM python:3.12-slim-trixie
ARG UID=1000
ARG GID=1000
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -o -g "$GID" ctl && useradd -o -m -u "$UID" -g "$GID" ctl
USER ctl
EXPOSE 8190
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8190/api/health', timeout=4)" || exit 1
# The code is bind-mounted at /app (see docker-compose.yml), so a code change needs only a restart.
CMD ["python", "-u", "/app/controller.py"]
