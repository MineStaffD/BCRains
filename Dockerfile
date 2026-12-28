FROM mcr.microsoft.com/playwright/python:v1.48.0-jammy

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN playwright install chromium firefox webkit

COPY main.py stealth.py ./

EXPOSE 10000

CMD ["xvfb-run", "-a", "-s", "-screen 0 1280x720x24", "python", "main.py"]