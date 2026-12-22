FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY main.py .
COPY audit/ ./audit/
COPY infra/postgres_audit_schema.sql ./infra/postgres_audit_schema.sql
COPY infra/postgres_control_plane_schema.sql ./infra/postgres_control_plane_schema.sql
COPY scripts/migrate_rhns_audit.py ./scripts/migrate_rhns_audit.py
COPY scripts/migrate_rhns_control_plane.py ./scripts/migrate_rhns_control_plane.py
COPY governance/ ./governance/
COPY api/ ./api/
COPY search/ ./search/
COPY symbolic/ ./symbolic/
COPY reasoning/ ./reasoning/
COPY security/ ./security/
COPY engine/ ./engine/
COPY memory/ ./memory/
RUN useradd --uid 10001 --create-home rhns
USER 10001
EXPOSE 8090
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8090"]
