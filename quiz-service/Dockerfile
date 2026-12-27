FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir flask flask-cors gunicorn
COPY app.py .
EXPOSE 5003
CMD ["gunicorn", "--worker-class", "gthread", "--workers", "1", "--threads", "8", "--timeout", "30", "--bind", "0.0.0.0:5003", "--access-logfile", "-", "--error-logfile", "-", "app:app"]