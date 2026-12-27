FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m twiggy && mkdir /state && chown twiggy /state
COPY main.py commerce.py genie.py ./
COPY web web
COPY data data
ENV DB=/state/twiggy.db
USER twiggy
EXPOSE 8000
CMD ["sh","-c","exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
