FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# --threads: waitress defaults to 4, and a coupon decode (up to 60s waiting on Gemini) or an
# ATG fetch ties one up — at kickoff the whole group opening the app at once queued requests.
CMD ["sh", "-c", "waitress-serve --host=0.0.0.0 --port=${PORT:-5000} --threads=12 app:app"]
