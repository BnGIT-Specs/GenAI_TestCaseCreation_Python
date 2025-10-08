# Use Python 3.13 slim base image
FROM python:3.13-slim

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PORT=8080

# Expose the port Cloud Run expects
EXPOSE 8080

# Set working directory
WORKDIR /app

# Install system dependencies (optional if needed)
RUN apt-get update && apt-get install -y gcc

# Copy requirements first for Docker cache efficiency
COPY requirements.txt .

# Install Python dependencies
RUN pip install --upgrade pip && pip install --no-cache-dir -r requirements.txt

# Copy application files
COPY main.py .
COPY generate_test_cases.py .
COPY testcase_utils.py .
COPY env.yaml .
COPY AI_Output ./AI_Output

# Use non-root user (recommended for Cloud Run)
RUN adduser --disabled-password --gecos "" appuser && chown -R appuser /app
USER appuser

# Start the Flask app using Gunicorn
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--timeout", "90", "main:app"]
