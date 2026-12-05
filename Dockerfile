FROM nousresearch/hermes-agent:latest

USER root

RUN mkdir -p /opt/data /opt/hermes-hf/skills

COPY start-cloud.sh /opt/hermes-hf/start-cloud.sh
COPY health_server.py /opt/hermes-hf/health_server.py
COPY SOUL.md /opt/hermes-hf/SOUL.md
COPY skills /opt/hermes-hf/skills

RUN chmod +x /opt/hermes-hf/start-cloud.sh && \
    chmod +x /opt/hermes-hf/skills/sathi-desk-buddy/scripts/sathi_ctl.py

ENV HOME=/opt/data
ENV HERMES_HOME=/opt/data
ENV API_SERVER_HOST=127.0.0.1

ENTRYPOINT ["/opt/hermes-hf/start-cloud.sh"]
