FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --shell /usr/sbin/nologin appuser

COPY --chown=appuser:appuser server.py auth.py helpers.py media.py transfers.py attachment_store.py attachments.py schema.py tl_feed.py config.py client_manager.py http_server.py monitor_reader.py ./

USER appuser
ENV MCP_TRANSPORT=streamable-http PYTHONUNBUFFERED=1
EXPOSE 8000

CMD ["python", "server.py"]
