FROM python:3.11-slim

# pg_dump tiene que ser de la misma versión (o más nueva) que la base de Railway (Postgres 18); el de Debian es más
# viejo y fallaba con «server version mismatch», así que se instala el cliente 18 del repositorio oficial de PostgreSQL
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates     && install -d /usr/share/postgresql-common/pgdg     && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc     && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt $(. /etc/os-release && echo $VERSION_CODENAME)-pgdg main" > /etc/apt/sources.list.d/pgdg.list     && apt-get update && apt-get install -y --no-install-recommends postgresql-client-18     && rm -rf /var/lib/apt/lists/*

# Establecer directorio de trabajo
WORKDIR /app

# Copiar e instalar dependencias de Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copiar el codigo fuente
COPY . .

# Iniciar la aplicacion usando el script de python seguro
CMD ["python", "start.py"]
