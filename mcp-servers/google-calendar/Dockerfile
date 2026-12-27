FROM python:3.11-slim

WORKDIR /app

# Install poetry
RUN pip install --no-cache-dir poetry==2.1.1

# Copy repository config
COPY pyproject.toml poetry.lock README.md ./

# Copy the unibot_mcp_servers sources so poetry can install it as a package
COPY src ./src

# Install dependencies
RUN poetry config virtualenvs.create false \
    && poetry install --without dev --no-interaction --no-ansi

# Copy application code
COPY mcp-servers/google-calendar/main.py mcp-servers/google-calendar/booking.py mcp-servers/google-calendar/manage.py ./

# Expose port (default 8080 for Cloud Run)
ENV PORT=8080
EXPOSE 8080

# Command to run the server
# Serves streamable-http (stateless) at /mcp on $PORT
CMD ["python", "main.py"]
