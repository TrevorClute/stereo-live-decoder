FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY service.py imdb_service.py optics.py ./
RUN useradd --create-home --uid 10001 decoder
USER decoder
ENV HOST=0.0.0.0 PORT=8090 MEDIA_ROOT=/media
EXPOSE 8090
CMD ["python","-u","service.py"]
