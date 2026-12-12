# The always-on ComfyUI. The server needs no GPU, so this is a CPU build; workflows run on the rented
# CloudRift worker through the comfy-on-tap-bridge extension.
FROM python:3.12-slim-trixie

ARG COMFY_REF=v0.46.3
ARG UID=1000
ARG GID=1000
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 UV_LINK_MODE=copy UV_HTTP_TIMEOUT=300 \
    VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ffmpeg libgl1 libglib2.0-0 build-essential curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir uv \
 && groupadd -o -g "$GID" comfy && useradd -o -m -u "$UID" -g "$GID" comfy

RUN git clone -q https://github.com/Comfy-Org/ComfyUI.git /opt/ComfyUI \
 && git -C /opt/ComfyUI -c advice.detachedHead=false checkout -q "$COMFY_REF" \
 && uv venv -q /opt/venv --python /usr/local/bin/python3.12 \
 && uv pip install -q torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cpu \
 && uv pip freeze | grep -E '^(torch|torchvision|torchaudio)==' > /opt/constraints.txt \
 && uv pip install -q -c /opt/constraints.txt -r /opt/ComfyUI/requirements.txt \
 && if [ -f /opt/ComfyUI/manager_requirements.txt ]; then uv pip install -q -c /opt/constraints.txt -r /opt/ComfyUI/manager_requirements.txt; fi \
 && chown -R comfy:comfy /opt/ComfyUI /opt/venv

COPY --chmod=755 entrypoint.sh /entrypoint.sh
USER comfy
WORKDIR /opt/ComfyUI
EXPOSE 8188
HEALTHCHECK --interval=30s --timeout=5s --start-period=180s CMD curl -fs http://127.0.0.1:8188/system_stats >/dev/null || exit 1
ENTRYPOINT ["/entrypoint.sh"]
