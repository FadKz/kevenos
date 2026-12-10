FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928
LABEL org.opencontainers.image.title="kevenos" org.opencontainers.image.version="1.2.0"
WORKDIR /app
COPY agent-requirements.txt ./
RUN python -m pip install --no-cache-dir --upgrade pip==26.3 \
    && python -m pip install --no-cache-dir -r agent-requirements.txt
COPY database.py event_operations.py event_transition.py admin_agenda.py database_guard.py event_roles.py event_push.py event_quiz.py audience_questions.py quiz-bank.json agent_api.py agent_mcp.py agent_client.py event_commands.py event_schedule.py event_assistant.py rehearsal_reconcile.py server.py participant_companion.py participant_workspace.py registration_desk.py final_event.py event_config.py event_access.py auth_store.py public_origin.py passkeys.py account_links.py admin_setup.py oidc.py event_profiles.py event_mail.py event_workspace.py event-guide.json usage-guides.json content.json ./
COPY static ./static
COPY docs ./docs
RUN addgroup --system app && adduser --system --ingroup app app \
    && mkdir -p /data && chown app:app /data
ENV KEVENOS_DATA=/data KEVENOS_PORT=8080 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/api/health',timeout=2)" || exit 1
USER app
ENTRYPOINT ["python", "database_guard.py"]
