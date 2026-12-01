FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data CONFIG_DIR=/config PORT=8080
RUN pip install --no-cache-dir flask==3.* requests==2.* waitress==3.*
WORKDIR /app
COPY app.py .
VOLUME ["/data", "/config"]
EXPOSE 8080
CMD ["python", "app.py"]
