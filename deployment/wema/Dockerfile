ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG REVISION
LABEL org.opencontainers.image.source="https://github.com/OdionAI/sales-girl-voice-agent" \
      org.opencontainers.image.revision="${REVISION}"
COPY agent/dynamic_tools.py /app/agent/dynamic_tools.py
COPY agent/wema_passkey_bridge.py /app/agent/wema_passkey_bridge.py
COPY agent/wema_caller_context.py /app/agent/wema_caller_context.py
COPY agent/wema_greeting.py /app/agent/wema_greeting.py
COPY latency_lab/passkey.py /app/latency_lab/passkey.py
